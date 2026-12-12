import logging
import re
from datetime import (
    UTC,
    datetime,
)
from functools import cache
from typing import (
    Any,
    Literal,
    NamedTuple,
    Optional,
    Sequence,
)

from faultmaven.core.investigation.cause_assurance import mitigation_settled
from faultmaven.core.investigation.cause_identification import cause_identification_leg
from faultmaven.core.investigation.hypothesis_manager import HypothesisManager
from faultmaven.core.investigation.lifecycle_metrics import (
    pending_action_superseded_stale_total,
    solution_offer_superseded_total,
)
from faultmaven.core.investigation.narration.codes import (
    AGGREGATED,
    CONTEXT_ONLY,
    DECISIONS_KEY,
    KEYED_BY,
    NoticeCode,
    OfferCode,
    decision_key,
    decision_token,
)
from faultmaven.core.investigation.narration.notices import (
    NO_PENDING_SOLUTION_NOTICE,
    recorded_change_clause,
)
from faultmaven.core.investigation.offers import (
    awaiting_request_recheck,
    open_terminal_offer,
)
from faultmaven.core.investigation.problem_status import (
    hold_fix_on_revision,
    pending_revision,
    problem_on_hold,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    structural_index_is_searchable,
)
from faultmaven.core.investigation.terminal_transitions import open_disposition_offer
from faultmaven.core.investigation.working_conclusion_generator import (
    generate_working_conclusion,
    leading_hypothesis,
)
from faultmaven.modules.case.contracts import (
    DECLARED_STABLE,
    PROCEED_UNMITIGATED,
    ActionAttempt,
    AnswerKind,
    Case,
    CaseState,
    EvidenceCategory,
    FixCause,
    InterventionQuadrant,
    InvestigationActionType,
    MitigationRecord,
    MitigationRefusalReason,
    NodeType,
    OfferBasis,
    OfferKind,
    ProblemStatus,
    SolutionType,
    WorkingConclusion,
    action_content_key,
    fix_identity,
    is_workaround_downgrade,
    solution_content_key,
    unregistered_reported_changes,
)

logger = logging.getLogger(__name__)


def _gate_token_match(msg: str, tokens: Sequence[str]) -> Optional[tuple[str, int]]:
    """The token a typed gate answer opens with, and where its match ends.

    Word-boundary prefix match. Bare ``startswith`` also matched words that
    merely share the prefix — "note db latency spiked…" read as "no",
    "yesterday the pod restarted…" as "yes" — turning evidence-bearing
    messages into gate answers. Requiring a word boundary after the token
    keeps the intended matches ("no", "no.", "nope!", "yes, it's resolved")
    while rejecting the prefix-sharing words. When several tokens match at
    the start, the LONGEST wins, so the end reported is where the answer's
    token really ends. ``msg`` must already be stripped/lowercased.
    """
    best: Optional[tuple[str, int]] = None
    for token in tokens:
        match = re.match(rf"{re.escape(token)}\b", msg)
        if match and (best is None or match.end() > best[1]):
            best = (token, match.end())
    return best


def _matches_gate_token(msg: str, tokens: Sequence[str]) -> bool:
    """Whether ``msg`` opens with one of ``tokens`` — :func:`_gate_token_match`'s
    verdict, so the gate and anything that reads the matched token share one
    grammar."""
    return _gate_token_match(msg, tokens) is not None


#: Milestone names the ENGINE derives rather than the LLM claiming them. They
#: enter ``metadata["milestones_completed"]`` from the engine's own recompute
#: (#1284), which makes them real per-turn progress — but NOT evidence claims.
ENGINE_DERIVED_MILESTONES: frozenset[str] = frozenset({"root_cause_identified"})


def llm_claimable_milestones(milestones: "list[str]") -> "list[str]":
    """The subset of a turn's ``milestones_completed`` the LLM could have CLAIMED.

    The turn's list mixes two provenances: names the LLM emitted in
    ``MilestoneUpdates``, and names the ENGINE derived and appended itself
    (#1284). Both are real progress, but only the first kind is a claim — so
    anywhere the list is treated AS a claim (reviewed against cited evidence, or
    attributed to the evidence rows that arrived this turn), the engine's own
    derivations must be filtered out first. Order is preserved.
    """
    return [m for m in milestones if m not in ENGINE_DERIVED_MILESTONES]


CATEGORY_MILESTONE_MAP = {
    EvidenceCategory.SYMPTOM_EVIDENCE: [
        "symptom_verified",  # Confirms problem exists
    ],
    EvidenceCategory.CAUSAL_EVIDENCE: [
        # "root_cause_identified" is NOT here (#675 / INV-35): identification is
        # engine-derived from the validated causal chain (cause_state), not an
        # LLM-claimed milestone. The map's only consumer, _infer_milestones,
        # intersects category-eligible names with this turn's MilestoneUpdates —
        # and MilestoneUpdates no longer carries root_cause_identified, so the
        # entry could never be attributed (it attributed to nothing). Causal
        # evidence's contribution to identification flows through the chain
        # derivation, not this attribution map — which is where the turn's
        # ``root_cause_identified`` milestone comes from instead (#1284, written
        # at the recompute's rising edge in _recompute_assessment_state).
        "solution_proposed",  # Justifies proposed solution
    ],
    # Absence categories map to [] DELIBERATELY (not an oversight). The
    # verification gates are NOT set by evidence category: solution_verified by
    # the User-Agent Handshake, mitigation_verified derived from a bound
    # re-check the gate reads directly (#2100). The map's only consumer (_infer_milestones) does
    # *attribution* (intersect category-eligible milestones with what the LLM
    # completed this turn), and these gates are not evidence-attributed.
    # The absence rows' disposition role is read DIRECTLY by the readiness
    # checks: assess_resolution_readiness/_closure consult _resolution_confirmed()
    # to decide RESOLVED vs CLOSED. So absence evidence drives dispositions
    # through readiness, not through this map — keep these at [].
    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE: [],
    EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE: [],
    # Baseline/environmental data lives on ``uploaded_files``, not Evidence;
    # Evidence rows are only created when the agent extracts a
    # claim-relevant slice.
}


def _case_has_symptom_evidence(case: Case) -> bool:
    """Return True if the case has at least one SYMPTOM_EVIDENCE row.

    Backstop for Behavioral Rule 2 applied to MITIGATION ProposedActions:
    a mitigation must target an observed failure (recorded as
    SYMPTOM_EVIDENCE), not an unverified user claim. Used at the
    ProposedAction-creation site to gate MITIGATION → DIAGNOSTIC
    downgrades. Pure over case state; no side effects.
    """
    return any(e.category == EvidenceCategory.SYMPTOM_EVIDENCE for e in case.evidence)


def _has_readable_upload(case: Case) -> bool:
    """True when an upload renders and its raw file can be read.

    It renders when its structural index passes the context builder's own
    ``structural_index_is_searchable`` (the threshold below which no
    ``<uploaded_file>`` renders at all). It can be read when it has stored
    content (``UploadedFile.has_stored_content``, the test that marks it
    ``file_backed="true"``, #2375). Post-010, a fresh upload creates an
    ``UploadedFile`` and no Evidence row until the LLM extracts a slice, so on
    an evidence-*delivering* turn of a case with no earlier row this is the
    only material (#708).
    """
    return any(
        uf.has_stored_content and structural_index_is_searchable(uf.structural_index)
        for uf in getattr(case, "uploaded_files", None) or []
    )


def _has_searchable_material(case: Case) -> bool:
    """True when the tool loop has case material to work over (routing).

    Any Evidence row counts, whether or not its file can be read:
    ``case_evidence_search`` (given only with a case vector store) and the
    entity tools (given only under ``FAULTMAVEN_ENTITY_REGISTRY``) work over
    rows. An upload counts only through ``_has_readable_upload``: with no row,
    an upload is material only to the tools that read its stored file (#2375).
    """
    if getattr(case, "evidence", None):
        return True
    return _has_readable_upload(case)


def _has_readable_material(case: Case) -> bool:
    """True when the case holds a file a directed-analysis tool can read.

    A row counts only when its file is stored: an engine inference has no
    file, and a row whose file has nothing stored gives ``search_file`` and
    ``deep_analysis`` nothing to read (#2375). An upload counts through
    ``_has_readable_upload``. This is the forced-tool gate's material test, so
    a forced turn's case always holds a file a reading tool can open.
    """
    for ev in getattr(case, "evidence", None) or []:
        file_meta = case.find_uploaded_file(getattr(ev, "source_file_id", None))
        if file_meta is not None and file_meta.has_stored_content:
            return True
    return _has_readable_upload(case)


def _should_force_tools(
    processing_mode: Optional[str], case: Case, has_pending: bool
) -> bool:
    """Decide ``tool_choice=required`` for a generation turn.

    Force Directed-Analysis tools only when all three hold: (a) the turn is
    classified ``directed_analysis``, (b) the case holds a file a
    directed-analysis tool can read (``_has_readable_material``: a row whose
    file is stored, or a stored upload that renders, #2375), and (c) the user
    is not mid-confirmation: no resolve or close offer is open, and the gate
    did not record a bare resolve decline on this turn (#2223) — a typed
    confirm/decline has nothing to search, and forcing tools would crash the
    loop. This is the linchpin of #708: a fresh evidence-bearing upload
    reroutes to ``directed_analysis`` AND satisfies ``_has_readable_material``
    via its stored UploadedFile, so tools are forced on the delivering turn
    instead of leaving it on ``tool_choice=auto`` where the agent can reply in
    prose. Forcing requires
    a call to any offered tool, the schema tool included, so it does not by
    itself guarantee evidence before the conclusion; what it rules out is the
    prose reply that would send the loop to its schema-only iteration.
    """
    return (
        processing_mode == "directed_analysis"
        and _has_readable_material(case)
        and not has_pending
    )


def _route_toolless_turn_single_shot(
    processing_mode: Optional[str], case: Case, force_tools: bool
) -> bool:
    """Send a turn with nothing to search to the single-shot structured path.

    fm#1116: on gpt-5.x the provider must pin ``reasoning_effort: "none"``
    whenever function tools are attached, so a turn that runs the tool loop
    reasons at zero — and on a turn with NO searchable material (no evidence
    rows, no stored, indexed upload; ``_has_searchable_material``) the loop
    offers nothing to search anyway. Route exactly those turns to the
    tool-less structured call, where the call site can declare
    ``ReasoningIntent.INFERENCE`` and the provider honours it.

    Measured on the replayed case_bf484a484a77 turn 9 (the ``df -h`` turn:
    no files, no evidence, ``force_tools`` False): a linked causal row
    persisted in 8/20 reps at effort none vs 19/20 at low.

    Kept on the tool loop: forced-tool (directed-analysis) turns, turns with
    searchable material, and ``knowledge_query`` turns — the last rely on
    ``kb_qa``/``web_search``, which the single-shot path cannot call.
    ``agent_meta`` turns (#1328) need no tool and follow the material rule
    like any other non-forced turn.
    """
    if force_tools or processing_mode == "knowledge_query":
        return False
    return not _has_searchable_material(case)


def _solution_cause_validated(
    case: Case, working_conclusion: WorkingConclusion | None = None
) -> bool:
    """M5 gate predicate: is the cause established enough to register a SOLUTION?

    Delegates to the **same** "cause established" predicate the terminal /
    resolution gate uses (``terminal_transitions._cause_identified``):
    ``cause_state == IDENTIFIED`` **or** a set ``RootCauseConclusion`` **or** a
    ``working_conclusion`` at ≥ 0.6. This shared predicate is load-bearing for
    two reasons:

    1. **Consistency — no deadlock.** M5 must never be *stricter* than the gate
       that lets a case RESOLVE. The resolution gate accepts the RCC / working-
       conclusion backstop because ``cause_state`` is a SOFT, under-reporting
       signal (see ``_recompute_cause_state_from_chain``). Keying M5 on the raw
       ``cause_state == IDENTIFIED`` alone would block a permanent fix on a case
       the engine would otherwise let the user resolve — the engine refusing to
       register the very fix that resolves the case.
    2. **Same-turn correctness — judged on the final state.** At the mint
       (the solutions step) ``cause_state`` and the hold and contest flags are
       the PRIOR turn's: they are recomputed only after chain emission, at the
       end of ``_apply_investigation_updates``. The ``RootCauseConclusion`` is
       this turn's, and the working-conclusion leg reads
       ``_settled_working_conclusion`` (fm#1679). So the mint can miss a cause
       the turn establishes: a chain emitted this turn, or a verdict that ends
       a hold, which also suppresses the RCC leg. A fix the mint downgrades is
       therefore judged again, on this predicate, after the turn's recompute
       (``response_application._rejudge_m5_types``, #3039 R1): M5 grants and
       withdraws (``_withdraw_unlicensed_solution_offers``) on the cause the
       turn ends with. A ``solution_accepted`` that reads such a fix is
       decided once, on the state the apply's recompute leaves, and freezes
       that judgment (``decide_deferred_fix_acceptance``); accepting a
       pending SOLUTION reads no licence, on any turn.

    ``working_conclusion`` replaces ``case.working_conclusion`` for that leg;
    ``None`` reads the case's.

    A premature SOLUTION (cause not established by any signal) is downgraded to
    DIAGNOSTIC — flow continues; the LLM grounds the root or proposes a
    mitigation. Mitigation (WORKAROUND) is exempt.

    Scope (deferred): the methodology also exempts ``defensive_fix`` (permanent @
    intermediate), but the solution emission carries no ``InterventionQuadrant``,
    so the engine cannot distinguish it from a remediation — per-quadrant
    precision waits until the emission carries a quadrant. Pure; no side effects.
    """
    return solution_licence_leg(case, working_conclusion) is not None


def solution_licence_leg(
    case: Case, working_conclusion: WorkingConclusion | None = None
) -> Optional[str]:
    """The leg M5 licenses a SOLUTION on (``cause_identification_leg``), or
    None: the one reading ``_solution_cause_validated`` and the fix's
    recorded licence share (#2036 D2.3). M5 and the resolution gate read ONE
    predicate."""
    return cause_identification_leg(case, working_conclusion=working_conclusion)


def licence_subject(
    case: Case, leg: str | None, likelihood_overrides: dict[str, float] | None = None
) -> Any:
    """What M5 licenses a fix on under ``leg``, read when the fix is proposed
    (#2036 D2.3): the identified, else count-held, roots ("chain"); the
    conclusion's hypothesis id and the node it names, as given ("rcc"); the
    leading hypothesis's id, scored with ``likelihood_overrides`` as M5's
    working conclusion is ("working_conclusion"); else None."""
    from faultmaven.core.investigation.cause_assurance import _pool_legs

    if leg == "chain":
        identified, held, _fallen = _pool_legs(case)
        return tuple(sorted(identified or held))
    rcc = case.root_cause_conclusion
    if leg == "rcc" and rcc is not None:
        return (rcc.validated_hypothesis_id, rcc.names_root_node_id)
    if leg == "working_conclusion":
        leader = leading_hypothesis(case, likelihood_overrides)
        return getattr(leader, "hypothesis_id", None)
    return None


def licence_leg_ids(
    case: Case, leg: str | None, subject: Any
) -> tuple[list[str], bool]:
    """``(ids, in_words)``: the root(s) a licence ``subject``
    (``licence_subject``) names on the graph as it stands now (#2036 D2.3).

    - ``"chain"``: those roots still on the graph;
    - ``"rcc"``: the conclusion's standing hypothesis root
      (``conclusion_node``); else the node it names: a ROOT only when the
      cause pool holds it (#2485), an intermediate as named; none and
      ``in_words`` when it names no node. The stored type decides here, so a
      root a chain was deepened past is never licensed as a named rung: once
      its chain stops standing it is an orphan root, and a conclusion naming
      an orphan licenses no remediation of it (#2485, #2060);
    - ``"working_conclusion"``: the hypothesis's root, none when unrooted."""
    from faultmaven.core.investigation.cause_assurance import (
        _cause_pool,
        conclusion_node,
    )

    nodes = case.causal_nodes or {}
    if leg == "chain":
        return [node_id for node_id in subject or () if node_id in nodes], False
    if leg == "rcc" and subject is not None:
        hypothesis_id, named = subject
        node_id = conclusion_node(case, hypothesis_id, named)
        if node_id is not None:
            return [node_id], False
        if named not in nodes:
            return [], True
        if nodes[named].node_type != NodeType.ROOT or named in set().union(
            *_cause_pool(case)
        ):
            return [named], False
        return [], False
    if leg == "working_conclusion":
        leader = case.hypotheses.get(subject or "")
        if leader is not None and leader.root_node_id in nodes:
            return [leader.root_node_id], False
    return [], False


def fix_cause(case: Case) -> FixCause:
    """What a fix run now acts on (#2036 D2.3), recorded at the start of each
    turn (``TurnProgress.cause_at_start``); never recomputed after.

    - ``root_ids``: the identified, else count-held terminal, roots;
    - ``licence_ids``: with none, the cause M5's own leg licenses now
      (``solution_licence_leg``, at its bar, never the leader at any
      likelihood); none when no leg holds;
    - ``reference_ids``: every leg of ``_cause_pool``, plus ``licensed_roots``
      when ``root_ids`` is empty;
    - ``in_words``: the conclusion licensing it names its cause in words only;
    - ``held``: a revised statement awaits re-confirmation, so the cause work
      staged in its hold is not in this pool;
    - ``deepened_ids``: the roots a chain was deepened past (#2060)."""
    from faultmaven.core.investigation.cause_assurance import (
        _cause_pool,
        _pool_legs,
        deepened_past_root_ids,
        licensed_roots,
    )

    confirmation, window, hypotheses = _cause_pool(case)
    identified, held, _fallen = _pool_legs(case)
    reference = set(confirmation | window | hypotheses)
    on_hold = pending_revision(case) is not None
    deepened = tuple(sorted(deepened_past_root_ids(case)))
    if identified or held:
        return FixCause(
            root_ids=sorted(identified or held),
            reference_ids=sorted(reference),
            held=on_hold,
            deepened_ids=deepened,
        )
    reference |= licensed_roots(case)
    leg = solution_licence_leg(case)
    ids, in_words = licence_leg_ids(case, leg, licence_subject(case, leg))
    return FixCause(
        licence_ids=ids,
        reference_ids=sorted(reference),
        in_words=in_words,
        held=on_hold,
        deepened_ids=deepened,
    )


def _settled_working_conclusion(
    case: Case, metadata: dict[str, Any]
) -> WorkingConclusion:
    """The working conclusion this turn's likelihood updates will leave, for M5.

    M5 runs in the solutions step, before two things that move likelihoods:

    - an evidence link has already rewritten its hypothesis by formula
      (``initial + 0.15·supports − 0.20·refutes``), discarding the value the
      model set earlier, so mid-turn a hypothesis can stand above OR below
      where it was and where it will be;
    - the model's own likelihood updates are deferred past chain emission
      (``deferred_likelihood_updates``, one per hypothesis) so the B1 cap sees
      the turn's links.

    Each hypothesis with a pending update is scored at the value
    ``HypothesisManager.likelihood_after_update`` says that update will apply,
    so M5 judges the belief the turn settles on — neither a transient formula
    value (which could license a fix, and a same-turn ``solution_accepted``
    make it permanent, on a belief never held) nor last turn's conclusion.
    The one difference from the settled value: a raise that only chain
    emission's links would uncap is scored capped at the mint; the judgment
    on the turn's final state (``response_application._rejudge_m5_types``)
    reads the settled conclusion, so such a licence is granted that turn
    (#3039 R1). Nothing is written to the case.
    """
    return generate_working_conclusion(
        case=case,
        current_turn=case.current_turn,
        likelihood_overrides=_settled_likelihoods(case, metadata),
    )


def _settled_likelihoods(case: Case, metadata: dict[str, Any]) -> dict[str, float]:
    """The likelihood each hypothesis with a pending update will settle on
    (``_settled_working_conclusion``), by id."""
    overrides: dict[str, float] = {}
    for h_id, likelihood in metadata.get("deferred_likelihood_updates") or ():
        hypothesis = case.hypotheses.get(h_id)
        # The deferred step skips a hypothesis that became terminal this turn.
        if hypothesis is not None and not hypothesis.state.is_terminal:
            overrides[h_id] = HypothesisManager.likelihood_after_update(
                hypothesis, likelihood, case
            )
    return overrides


def _refresh_working_conclusion(case: Case) -> None:
    """Rebuild ``case.working_conclusion`` from the case as it stands now.

    The build used to happen only at Step 5.6, after ``_apply_investigation_updates``,
    so the recompute's license re-check read LAST turn's conclusion: a license
    resting on it survived a turn after this turn's updates or an M6 demotion
    took it away (fm#1679). ``_recompute_assessment_state`` now rebuilds it just
    before that re-check; Step 5.6 rebuilds it again because housekeeping decay
    runs after step 1's recompute, and the turn's final recompute once more
    (#2636). ``generate_working_conclusion`` is a pure function of the case, so
    building it more than once in a turn is safe.
    """
    if case.state == CaseState.INVESTIGATING:
        case.working_conclusion = generate_working_conclusion(
            case=case, current_turn=case.current_turn
        )


def _coerce_intervention_quadrant(raw: object) -> Optional[InterventionQuadrant]:
    """Honor-or-reject a solution emission's ``quadrant`` string (R9).

    The LLM may tag a ``SolutionToAdd`` with the intervention quadrant of a
    surfaced runbook candidate. Coerce the free-text value to the enum; a missing
    or unrecognized value yields ``None`` (recorded as unquadranted) rather than a
    hard parse failure — BEST_EFFORT providers must not crash the turn on a typo.
    Recorded as DATA only: M5's downgrade logic is unchanged (per-quadrant
    exemptions are a separate, soundness-sensitive decision).
    """
    if not raw:
        return None
    try:
        return InterventionQuadrant(str(raw).strip().lower())
    except ValueError:
        return None


def _determine_action_type(
    case: Case, solution_type: SolutionType
) -> InvestigationActionType:
    """
    Determine whether a proposed solution is a MITIGATION or SOLUTION action.

    Used when creating ProposedAction from SolutionToAdd. The action_type
    determines which stage-gate behavior follows:
    - MITIGATION → mitigation insert (Mitigating)
    - SOLUTION → solution_accepted → enters TREATMENT stage

    Logic:
    1. WORKAROUND solution_type → MITIGATION (explicitly temporary)
    2. Otherwise → SOLUTION

    There is no prospective path fork (redesign R5). A mitigation is an
    opportunistic insert driven by the prompt, surfaced via a WORKAROUND
    solution_type.
    """
    if solution_type == SolutionType.WORKAROUND:
        return InvestigationActionType.MITIGATION

    return InvestigationActionType.SOLUTION


# ProposedAction states that count as a LIVE offer for the solution_proposed
def _supersede_pending_solution_offers(
    case: Case, *, reason: Literal["reproposal", "license_lost"]
) -> tuple[int, int | None]:
    """Mark every PENDING SOLUTION offer superseded; return (count, newest_turn).

    ``newest_turn`` is the greatest ``proposed_in_turn`` among the offers just
    superseded (None when count is 0) — the withdrawal path needs it as the
    INV-33 shadow cutoff, and this single pass already visits exactly those
    actions and reads their turn before flipping state, so it is returned here
    rather than recomputed in a duplicate pre-pass.

    Only pending offers are touched: an ACCEPTED offer records that the user
    executed the fix — a fact supersession cannot unmake (its truth surface
    is the M6 failed-fix machinery, not offer liveness). MITIGATION and
    DIAGNOSTIC actions are out of scope (they never fed ``solution_proposed``
    and mitigations are not licensed by an established cause). ``reason`` is
    a closed vocabulary (typed here AND on the model field) because it feeds
    the ``solution_offer_superseded_total`` metric label — a free-form string
    would grow label cardinality silently.
    """
    count = 0
    newest_turn: int | None = None
    for action in case.proposed_actions:
        if (
            action.action_type == InvestigationActionType.SOLUTION
            and action.state == "pending"
        ):
            if newest_turn is None or action.proposed_in_turn > newest_turn:
                newest_turn = action.proposed_in_turn
            action.state = "superseded"
            action.superseded_reason = reason
            action.superseded_in_turn = case.current_turn
            solution_offer_superseded_total.labels(reason=reason).inc()
            count += 1
    return count, newest_turn


def standing_fix_action(case: Case, description: Optional[str]) -> Any:
    """The SOLUTION action a re-proposal with ``description`` keeps, or None:
    the pending offer bearing that fix identity, or a dated attempt that still
    stands. A remediation (or a fix accepted before #2036 D2.3) stands until
    its own window FAILED or a later remediation opened one (#2105); an
    interception never ends its standing. An interception opens no window: it
    stands while it is the latest attempt, until the problem is seen present
    after its latest relief or in that relief's turn, or after it with no
    relief (#2036 D2.3; one turn cannot order the two, #3053 S3d-6). After a
    failure the same fix applied again is a new attempt."""
    identity = fix_identity(description)
    if not identity:
        return None
    for action in reversed(case.proposed_actions):
        if (
            action.action_type != InvestigationActionType.SOLUTION
            or fix_identity(action.description) != identity
        ):
            continue
        if action.state == "pending":
            return action
        if action.state == "accepted" and fix_standing(case, action)[0] is None:
            return action
    return None


def fix_standing(case: Case, action: Any) -> tuple[Optional[str], dict[str, int]]:
    """Whether an accepted SOLUTION stands, the verdict ``standing_fix_action``
    keeps a fix by: ``(None, {})``, or why not with the turns the notice states
    (#3120): ``undated``, ``window_failed``, ``later_fix``, ``relapse`` (present
    after its latest relief), ``still_present`` (with no relief, or in its turn)."""
    from faultmaven.core.investigation.cause_assurance import (
        FIX_FAILED,
        attempt_window,
        carried_fix_windows,
        fix_application_turn,
        interception_relief,
    )

    if action.accepted_in_turn is None:
        return "undated", {}
    window = attempt_window(case, action)
    if window is not None:
        # A remediation: a later interception does not end it.
        if window.state == FIX_FAILED:
            return "window_failed", {}
        if window.fix_turn != carried_fix_windows(case)[-1].fix_turn:
            return "later_fix", {}
        return None, {}
    # An interception opens no window: the latest attempt, it stands until the
    # problem is seen present after its latest relief or in its turn, or after
    # it with none.
    if action.accepted_in_turn != fix_application_turn(case):
        return "later_fix", {}
    relief, present = interception_relief(case, action.accepted_in_turn)
    if present is None or (relief is not None and present < relief):
        return None, {}
    if relief is None or present == relief:
        return "still_present", {"present": present}
    return "relapse", {"relief": relief, "present": present}


def _newest_fix_bearer(
    case: Case, identity: str, minted: Sequence = (), *, licensed: bool = False
) -> Any:
    """The newest fix action bearing ``identity``: a SOLUTION, or a fix entry
    ``minted`` as an M5-downgraded DIAGNOSTIC by this apply or, at a replay, by
    an earlier bundle of it. The copy outranks a non-pending SOLUTION only
    while the license is down at the decision (``licensed`` False): a live
    apply decides a copy's bearer on the state its recompute leaves, after M5
    judged the copy again (#3039 R1), and a replay's bundle can mint the
    copy and its recompute restore the license before a later bundle decides
    the carried fix (#2256). Pending always wins."""
    downgraded = None
    for action in reversed(case.proposed_actions):
        if fix_identity(action.description) != identity:
            continue
        if action.action_type == InvestigationActionType.SOLUTION:
            copy_outranks = (
                downgraded is not None and action.state != "pending" and not licensed
            )
            return downgraded if copy_outranks else action
        if downgraded is None and action in minted:
            downgraded = action
    return downgraded


def _retire_downgraded_copies(case: Case, target: Any, minted: Sequence) -> int:
    """Retire the pending M5-downgraded copies of the fix ``target`` registers
    (``minted``: this apply's, or this replay's, fix entries). Left pending,
    the copy is the newest pending action the context renders as the current
    ask, and a ref to it is refused (``_fix_named_by``): a loop (#2256)."""
    identity = fix_identity(target.description)
    count = 0
    for action in minted:
        if (
            action.action_type == InvestigationActionType.DIAGNOSTIC
            and action.state == "pending"
            and fix_identity(action.description) == identity
        ):
            action.state = "superseded"
            action.superseded_reason = "stale_pending"
            action.superseded_in_turn = case.current_turn
            pending_action_superseded_stale_total.inc()
            count += 1
    return count


def _retire_shadowed_diagnostic_asks(case: Case, *, before_turn: int) -> int:
    """Retire stale DIAGNOSTIC pending asks a SOLUTION offer shadowed (INV-33).

    The ``<pending_action>`` render (context_builder: newest pending action of
    ANY type) shows one action at a time — a SOLUTION offer, while it stands,
    shadows any EARLIER ask beneath it. When that offer LEAVES pending state —
    WITHDRAWN on license loss (the cause fell, the case is back in active
    diagnosis) or ACCEPTED (the case moves to TREATMENT to verify the executed
    fix) — the render falls through to a shadowed ask and resurfaces it as the
    current compliance target, an ask the investigation already moved past.
    Retire the shadowed DIAGNOSTIC asks (pending, proposed STRICTLY BEFORE
    ``before_turn`` = the offer's turn) so compliance detection reads a clean
    slate. Asks proposed in the offer's OWN turn or AFTER are a live/reopening
    thread — the de-absolutized Zone-3 prompt (INV-33) now invites a parallel
    diagnostic when the user reopens the thread — and stand (strict ``<``, the
    same-turn create-then-withdraw edge preserves the reopened ask).

    DIAGNOSTIC-ONLY by design. A DIAGNOSTIC ask has no compliance gate (it never
    transitions to ``accepted``), so retiring one is a pure display cleanup with
    zero functional loss — the stale pre-fix evidence request is exactly what
    goes obsolete once the fix is on the table. A pending MITIGATION is NOT
    retired: a workaround is cause-INDEPENDENT symptom relief the user may still
    execute, so its liveness survives (INV-32) and its reappearance as the top
    pending ask is correct, not stale.
    """
    count = 0
    for action in case.proposed_actions:
        if (
            action.action_type == InvestigationActionType.DIAGNOSTIC
            and action.state == "pending"
            and action.proposed_in_turn < before_turn
        ):
            action.state = "superseded"
            action.superseded_reason = "stale_pending"
            action.superseded_in_turn = case.current_turn
            pending_action_superseded_stale_total.inc()
            count += 1
    return count


def _withdraw_unlicensed_solution_offers(
    case: Case, metadata: dict[str, Any] | None = None
) -> int:
    """Re-check the M5 license on standing PENDING solution offers (INV-32).

    A SOLUTION offer is admitted only while a cause is established — the M5
    creation gate, ``_solution_cause_validated``, called here VERBATIM so the
    creation gate, this liveness re-check, and the deferred-close gate can
    never diverge on what "established" means. Re-checked at recompute time,
    after this turn's demotions/retractions have settled: when the license
    has fallen (M6 failed-fix demotion, conclusion retraction, MECE hold, or
    the working-conclusion proxy dropping below its bar — e.g. stagnation
    decay), the pending offer is WITHDRAWN — superseded, out of the
    ``<pending_action>`` context block and the ``solution_proposed``
    derivation — rather than kept standing as "awaiting execution" for a
    cause the engine no longer asserts (#656 DF-3: the frame latch).

    The withdrawal is surfaced to the LLM as a code (``SOLUTION_OFFER_WITHDRAWN``,
    rendered from the cycle's record after its last decider, #2636) so the next
    turn re-grounds the cause (or proposes a WORKAROUND mitigation) instead of
    referencing a proposal the user can no longer see as pending. The notice
    is PREPENDED: the turn record truncates feedback head-first, and on messy
    turns (exactly when withdrawals happen) earlier accumulators can push a
    tail-appended notice past the cap. The notice deliberately does NOT name
    a mechanism — the license can fall to a demotion, a retraction, a MECE
    hold, or plain confidence decay on the working-conclusion proxy, and the
    engine cannot always tell which from here.

    Known timing edges (documented, accepted):

    - The ``working_conclusion`` proxy leg is rebuilt immediately before this
      re-check (``_refresh_working_conclusion`` in the recompute, after the
      cause recompute), so a license resting solely on it clears in the same
      turn when this turn's likelihood updates or an M6 demotion take the
      leading hypothesis below the bar. Housekeeping decay runs after step
      1's recompute and before the turn's final one (#2636), so a license
      lost to decay clears in the same turn, at the final recompute.
      cause_state / RCC / contest falls withdraw same-turn.
    - The reverse composition — M5's mint admits on the truth as of the
      solutions step (the PRIOR turn's cause_state and contest flag; this
      turn's RCC; the working conclusion this turn's likelihood updates will
      leave), this re-check reads the settled truth — means an offer emitted
      in the very turn that knocks its cause down is admitted then withdrawn
      SAME TURN (pinned; the engine must not end a turn presenting a fix for
      a cause it no longer asserts). The grant is symmetric: a fix the mint
      downgraded is judged again right after this re-check
      (``response_application._rejudge_m5_types``, #3039 R1). The assistant's already-delivered prose may
      still describe that fix for one turn; the next turn's context carries
      this notice and no ``<pending_action>`` block.
    - A standing LLM-authored RootCauseConclusion keeps the license through a
      MECE hold (trust boundary — the engine withholds only its OWN
      assertions; LLM-conclusion retraction is the follow-up tracked on
      #656), so the MECE trigger withdraws only licenses resting on
      cause_state / the engine mirror / the working-conclusion proxy.
    """
    if _solution_cause_validated(case):
        return 0
    count, withdrawn_cutoff = _supersede_pending_solution_offers(
        case, reason="license_lost"
    )
    if not count:
        return 0
    # INV-33: retire the DIAGNOSTIC asks the withdrawn offer shadowed, so the
    # <pending_action> render cannot resurface a stale earlier ask now that the
    # SOLUTION on top of it is gone. count>0 ⇒ withdrawn_cutoff is a real turn.
    _retire_shadowed_diagnostic_asks(case, before_turn=withdrawn_cutoff)
    logger.warning(
        f"Withdrew {count} pending SOLUTION offer(s) for case {case.case_id}: "
        f"the established-cause license fell "
        f"(cause_state={case.progress.cause_state.value}, "
        f"rcc={'set' if case.root_cause_conclusion else 'none'})",
        extra={
            "event": "solution_offer_withdrawn",
            "case_id": case.case_id,
            "turn": case.current_turn,
            "withdrawn": count,
        },
    )
    if metadata is not None:
        # The variant (the why open, or the cause fallen) is the record's
        # (#2636); ``held_open`` is the one decided, rendered only when no
        # outcome can be read. Prepend: notices are dropped whole from the
        # tail, so this goes last.
        record_decision(
            metadata,
            NoticeCode.SOLUTION_OFFER_WITHDRAWN,
            prepend=True,
            held_open=case.progress.cause_identification_held_open,
        )
    return count


def _flag_absence_inside_a_failed_fix_window(
    case: Case, metadata: dict[str, Any] | None, *, replace: bool = False
) -> bool:
    """Tell the model when it records an absence row this turn inside a fix
    window that already FAILED (#1927), as the deciders read it
    (``cause_assurance.latest_fix_window``: the record's FAILED verdicts over
    the fresh read, #3046 S3a-2).

    Such a row confirms nothing: once a fix was seen failing (the cause shown
    removed, then the problem seen again), only a NEW fix opens a window that
    can resolve the case. Without this notice the user's "it's fine now" and
    the model's absence rows would loop against the readiness gate, which no
    longer counts them. The way forward is a recorded fix: a SolutionToAdd for
    what the user changed, and ``solution_accepted`` once they say it ran. The
    M5 license that admits the SolutionToAdd survives the demoted cause through
    a root_cause_conclusion — on a NEW hypothesis when the cause is the same
    one re-applied correctly — which is the intended re-licensing path. A
    RELAPSE demotes nothing (``FixWindow.disconfirms_cause``, #2039), so the
    notice says only that and leaves the next step to the graph the model
    sees: no new hypothesis while the addressed cause stands, a re-assertion
    once it fell for another reason (a refutation on evidence, an earlier
    window's demotion). Which cause a terse cause row addressed is not
    something the engine can tell (``BearingFrame`` reads it as about no
    chain), so the notice does not assert it.

    Prepended, like the withdrawal notice: the turn record truncates feedback
    head-first. A code, rendered after the cycle's record from the window as
    read here (#2636). Returns whether the code was recorded."""
    from faultmaven.core.investigation.cause_assurance import (
        ENGINE_EVIDENCE_AUTHOR,
        FIX_FAILED,
        latest_fix_window,
    )

    if metadata is None:
        return False
    window = latest_fix_window(case)
    if window.state != FIX_FAILED:
        return False
    absence = (
        EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
        EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
    )
    if not any(
        getattr(e, "category", None) in absence
        and getattr(e, "collected_by", None) != ENGINE_EVIDENCE_AUTHOR
        and (getattr(e, "collected_at_turn", 0) or 0) == case.current_turn
        # After the failure: the rows that established it are not an attempt
        # to confirm anything.
        and case.current_turn > window.failure_turn
        for e in case.evidence or []
    ):
        return False
    record_decision(
        metadata,
        NoticeCode.ABSENCE_IN_FAILED_WINDOW,
        prepend=True,
        replace=replace,
        disconfirmed=window.disconfirms_cause,
        paired=window.disconfirmation is not None,
        relief_turn=window.relief_turn,
        failure_turn=window.failure_turn,
        fix_turn=window.fix_turn,
    )
    return True


def _flag_unbound_post_fix_rows(
    case: Case, metadata: dict[str, Any] | None, *, replace: bool = False
) -> bool:
    """The unbound re-check notice when a post-fix observation binds to
    nothing (#1906 D1.5), naming no ``rechecks`` or one that binds to
    no subject (``cause_assurance.SubjectIndex.subject``: the window pool for
    a symptom row, the confirmation pool for a causal_absence row, #2557).
    Such a row confirms and disconfirms nothing, so the model is told which
    ids WOULD bind — the list the re-verification checklist renders
    (``SubjectIndex.bindable_rows``). A causal_absence row its window binds but
    the verdict does not cite can fail the fix and confirms nothing: its own
    line (``uncited_recheck_why``), silent with no pool.

    Post-fix means after a RECORDED fix, by the data's turn: an absence row
    in the fix's window (from its execution turn, as ``FixWindow.holds``), a
    symptom_evidence row after its execution turn (as persistence reads it)
    and not cited as having shown the problem. Before any fix — a
    diagnosis-time exclusion or a mitigation's relief observes no fix — only a
    row its window binds, on a non-empty pool (#2557). Never
    inside a FAILED window, where nothing confirms and the failed-fix
    notice (``_flag_absence_inside_a_failed_fix_window``) says what to do.
    A problem observation (a symptom_absence row, or a symptom_evidence row
    not cited as having shown the problem) at or after the mitigation's
    attempt (a symptom_evidence row after its turn, as ``interception_relief``
    reads it) is post-attempt as well while the mitigation is unsettled,
    whether or not a fix is dated, and its line says "Post-mitigation" when
    only the mitigation makes it one (#2100).
    Only on a verified problem: before it, nothing can bind. Recorded while
    any such row exists, whatever turn recorded it, as a code carrying what
    the rows could name as read here; the rows are the record's, those not yet
    narrated in their unbound stretch, so a re-check held through a revision
    is told once the hold ends (#2555). Not recorded when the stored record
    marks every such row told. Returns whether the code was recorded."""
    from faultmaven.core.investigation.cause_assurance import (
        carried_fix_windows,
        fix_application_turn,
        subject_index,
        unbound_post_fix_rows,
        uncited_recheck_why,
    )

    if metadata is None or case.progress.problem_status != ProblemStatus.VERIFIED:
        return False
    fix_turn = fix_application_turn(case)
    subjects = subject_index(case)
    found = unbound_post_fix_rows(case, subjects, carried_fix_windows(case, subjects))
    # Every row already told in its stretch on the stored record: nothing to
    # say, so no pool is read (a row absent from the record is untold).
    record = case.progress.outcome
    told = {
        u.evidence_id
        for u in (record.unbound_rechecks if record is not None else [])
        if u.narrated_turn is not None
    }
    if all(u.row.evidence_id in told for u in found):
        return False
    problem, cause = subjects.bindable_rows()
    state = {e.evidence_id for e in subjects.state_basis_rows()}
    record_decision(
        metadata,
        NoticeCode.UNBOUND_RECHECKS,
        replace=replace,
        fix_dated=fix_turn is not None,
        problem_row_ids=[e.evidence_id for e in problem],
        cause_row_ids=[e.evidence_id for e in cause],
        state_row_ids=[e.evidence_id for e in cause if e.evidence_id in state],
        why=uncited_recheck_why(subjects),
        pool_roots=bool(subjects.pool_roots),
    )
    return True


def _normalise_id_ref(ref: Any) -> Any:
    """Strip whitespace and one enclosing ``[...]`` from a model-emitted id ref.

    ``None`` and non-strings pass through untouched so callers that probe the
    return value keep their contract.
    """
    if not isinstance(ref, str):
        return ref
    ref = ref.strip()
    if len(ref) >= 2 and ref[0] == "[" and ref[-1] == "]":
        ref = ref[1:-1].strip()
    return ref


def _add_system_feedback(
    metadata: dict[str, Any], message: str, *, prepend: bool = False
) -> None:
    """Accumulate a system notice for the next turn's prompt context.

    One whole notice per call, onto ``metadata["system_notices"]``: the turn
    record stores the list as it stands (``create_turn_progress``) and the
    prompt renders whole notices from its head until its budget is spent,
    cutting one only when no whole one fits: the first, head-cut with the
    record's marker (#2499). ``prepend`` puts the notice at the
    HEAD, so on a messy turn (many accumulators active) it is the last one the
    prompt would drop; ``metadata["system_notices_head"]`` counts the
    prepended notices at the head, so a merge of two accumulators
    (``merge_system_notices``) keeps them there. Default is chronological
    append.
    """
    if not message:
        return
    notices = metadata.setdefault("system_notices", [])
    if prepend:
        notices.insert(0, message)
        metadata[_NOTICES_HEAD_KEY] = metadata.get(_NOTICES_HEAD_KEY, 0) + 1
    else:
        notices.append(message)


#: Set on each decision a replayed bundle logged (``statement_revision``): a
#: ``replace`` decision never replaces one.
REPLAYED_DECISION = "replayed"


def record_decision(
    metadata: dict[str, Any],
    code: str,
    *,
    prepend: bool = False,
    replace: bool = False,
    **params: Any,
) -> None:
    """Record a decision as a code (#2636): the narration step renders it after
    the cycle's record is written. ``params`` carry identities, the model's own
    emission, what the engine did, and the facts a renderer falls back on when
    no outcome can be read; a B1b code never a verdict the record holds, a B1c
    code the facts its text states, as its decider read them (A4).

    Deduplicated by code and params (by code alone for an ``AGGREGATED``
    code, by code and one param for a ``KEYED_BY`` one, whose later
    decision's params replace the earlier's, its token keeping its place). A notice code holds its place in ``system_notices``
    with a token the narration step replaces (A10), so order and ``prepend``
    are as the text's were; a context-only code writes none.

    ``replace`` (the final recompute's flags, #2636): the live cycle's
    decision under ``code``, when there is one, takes these params in place
    of its own, keeping its token; a replayed bundle's is never replaced."""
    key = decision_key(code, params)
    log = metadata.setdefault(DECISIONS_KEY, [])
    if replace:
        live = [e for e in log if e["code"] == code and not e.get(REPLAYED_DECISION)]
        if live:
            live[-1].update(params=params, key=key)
            return
    for entry in log:
        if entry["key"] == key:
            if code in AGGREGATED or code in KEYED_BY:
                entry["params"] = params
            return
    token = None
    if isinstance(code, NoticeCode) and code not in CONTEXT_ONLY:
        token = decision_token(key)
        _add_system_feedback(metadata, token, prepend=prepend)
    log.append({"code": str(code), "params": params, "key": key, "token": token})


def merge_decisions(metadata: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Fold another accumulator's decision log into ``metadata``'s (A1), beside
    ``merge_system_notices``, which carries the tokens. ``incoming`` is the
    later writer: an ``AGGREGATED`` or ``KEYED_BY`` decision both hold takes
    its params."""
    log = metadata.setdefault(DECISIONS_KEY, [])
    known = {entry["key"]: entry for entry in log}
    for entry in incoming.get(DECISIONS_KEY) or []:
        if entry["key"] in known:
            if entry["code"] in AGGREGATED or entry["code"] in KEYED_BY:
                known[entry["key"]]["params"] = dict(entry["params"])
            continue
        copied = {**entry, "params": dict(entry["params"])}
        log.append(copied)
        known[entry["key"]] = copied


def _drop_system_notice(metadata: dict[str, Any], notice: str) -> None:
    """Remove ``notice`` from the channel, keeping the head count right."""
    notices = metadata.get("system_notices") or []
    if notice not in notices:
        return
    index = notices.index(notice)
    del notices[index]
    if index < metadata.get(_NOTICES_HEAD_KEY, 0):
        metadata[_NOTICES_HEAD_KEY] -= 1


def merge_system_notices(metadata: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Fold the notices another accumulator wrote (the response's metadata
    after the early steps', or a replayed bundle's) into ``metadata``'s, every
    writer's priority kept (#2499): prepended notices stay at the head,
    ``incoming``'s first as the later writer's, and the chronological rest
    follows ``metadata``'s. A notice already present is not repeated.
    ``incoming``'s EVIDENCE VALIDATION line is re-issued through its writer,
    which merges it with ``metadata``'s own into the one line a turn carries.
    """
    notices = list(incoming.get("system_notices") or [])
    head = incoming.get(_NOTICES_HEAD_KEY, 0)
    validation = incoming.get(_EVIDENCE_VALIDATION_KEY)
    if validation is not None and validation["line"] in notices:
        index = notices.index(validation["line"])
        del notices[index]
        head -= index < head
    own = metadata.get("system_notices") or []
    new_head = [n for n in notices[:head] if n not in own]
    new_tail = [n for n in notices[head:] if n not in own]
    metadata["system_notices"] = new_head + own + new_tail
    metadata[_NOTICES_HEAD_KEY] = metadata.get(_NOTICES_HEAD_KEY, 0) + len(new_head)
    if validation is not None:
        add_evidence_validation_feedback(
            metadata,
            not_recorded=validation["not_recorded"],
            errors=validation["errors"],
        )


#: How many notices at the head of ``metadata["system_notices"]`` were prepended.
_NOTICES_HEAD_KEY = "system_notices_head"
#: The turn's EVIDENCE VALIDATION line as it stands: what it names and says.
_EVIDENCE_VALIDATION_KEY = "evidence_validation_feedback"
#: Where the notice channel lives on a turn's metadata: the list, its head
#: count and the EVIDENCE VALIDATION line's parts. Carried together.
SYSTEM_NOTICE_KEYS = ("system_notices", _NOTICES_HEAD_KEY, _EVIDENCE_VALIDATION_KEY)
_NAMED_ERROR = re.compile(r"Milestones \[([^\]]*)\] (completed without .*)", re.S)


def justification_skipped(case: Case) -> bool:
    """No milestone justification is asked on a terminal case or while a
    terminal transition is in progress (a resolve or close offer open, or the
    solution verified). A revision awaiting the user is not one. The gate
    reads it at decision time (#2105)."""
    return case.is_terminal or (
        case.state == CaseState.INVESTIGATING
        and bool(open_terminal_offer(case) or case.progress.solution_verified)
    )


def add_evidence_validation_feedback(
    metadata: dict[str, Any], *, not_recorded: Sequence[str], errors: Sequence[str]
) -> None:
    """Which claimed milestones were not recorded, and why: ONE prepended line
    per turn under one ``EVIDENCE VALIDATION:`` prefix. Its two writers, the
    reasoning-first strip and the gate refusing an unjustified fix
    registration (#2105), merge into it."""
    previous = metadata.get(_EVIDENCE_VALIDATION_KEY)
    names = set(not_recorded)
    said: list[str] = list(errors)
    if previous is not None:
        names |= set(previous["not_recorded"])
        said = previous["errors"] + said
        _drop_system_notice(metadata, previous["line"])
    # One message per kind: "Milestones [a] <text>" + [b] -> "Milestones [a, b] <text>".
    merged: dict[str, list[str]] = {}
    for error in said:
        named = _NAMED_ERROR.fullmatch(error)
        text = named.group(2) if named else error
        merged.setdefault(text, [])
        for name in re.findall(r"'(\w+)'", named.group(1)) if named else ():
            if name not in merged[text]:
                merged[text].append(name)
    head = f"Milestones {sorted(names)} were NOT recorded this turn. " if names else ""
    line = f"EVIDENCE VALIDATION: {head}" + " ".join(
        f"Milestones {named} {text}" if named else text
        for text, named in merged.items()
    )
    metadata[_EVIDENCE_VALIDATION_KEY] = {
        "not_recorded": sorted(names),
        "errors": said,
        "line": line,
    }
    _add_system_feedback(metadata, line, prepend=True)


# Gate signal → the ProposedAction type it may register against (INV-32
# type-matched compliance). ONE table consumed by the acceptance targeting in
# ``_apply_stage_gate_side_effects`` — the mapping previously lived in three
# hand-written sites, and a gate added to one but not another recreates the
# any-type misattribution this table exists to prevent. A SOLUTION acceptance
# registers the action ``decide_fix_acceptance`` decided, never a search for
# one; a MITIGATION acceptance the most recent pending MITIGATION.
# ``mitigation_verified`` is deliberately absent: verification accepts no
# action (its action left pending at the accept step).
_GATE_ACTION_TYPE: dict[str, InvestigationActionType] = {
    "solution_accepted": InvestigationActionType.SOLUTION,
    "mitigation_accepted": InvestigationActionType.MITIGATION,
}


# ---------------------------------------------------------------------------
# Fix acceptance, decided once, in the gate (#2105). ``solution_accepted`` was a
# latch: a second fix the user ran never registered, so RESOLVED was out of
# reach after a failed fix. The acceptance now names the fix
# (``accepted_action_ref``); ONE function resolves it to a fix identity and
# applies one state rule to the newest SOLUTION bearing it. A revision hold
# carries the identity, never a ref, and the replay applies the same rule.
# ---------------------------------------------------------------------------

#: Set by ``process_response_structured`` before the apply: why the response
#: could not justify a ``solution_accepted``, or None. Absent (the replay, a
#: direct call), nothing is checked.
FIX_JUSTIFICATION_KEY = "fix_acceptance_justification_error"

#: Set on a replayed bundle's metadata to the ``StagedCauseWork`` whose hold
#: turn carried a fix acceptance (``held_fix``).
CARRIED_FIX_KEY = "carried_fix_acceptance"
#: The turn the replayed revision's hold began (``PendingRevision.
#: held_since_turn``): a carried decision refuses a fix withdrawn before it.
REPLAY_HELD_SINCE_KEY = "replay_held_since_turn"
#: The SOLUTIONs this apply registered, whose kind the settle reads once
#: chain emission has run (``response_application._settle_fix_attempts``).
FIXES_ACCEPTED_KEY = "fixes_accepted_this_apply"
#: The fixes a live apply's M5 downgraded at the mint, as ``(action_id,
#: solution_id)``: judged again after the apply's recompute and the final one
#: (``response_application._rejudge_m5_types``, #3039 R1); a deferred
#: acceptance's decision pops it (``decide_deferred_fix_acceptance``).
M5_DOWNGRADED_KEY = "m5_downgraded_this_apply"
#: A live ``solution_accepted`` that reads what that judgment decides
#: (``_decision_reads_final_state``), as ``(milestones, user_message)``:
#: decided after it (``decide_deferred_fix_acceptance``).
DEFERRED_FIX_ACCEPTANCE_KEY = "deferred_fix_acceptance"
#: The SOLUTIONs this apply minted, as ``(action_id, leg, subject)``: the leg
#: M5 licensed each on (``cause_identification_leg``) and what it read there
#: (``licence_subject``), taken at the mint.
FIXES_MINTED_KEY = "fixes_minted_this_apply"
#: The M5-downgraded fixes a ref registered by name this apply
#: (``registers_by_name``, #3039 R2).
FIXES_UPGRADED_BY_NAME_KEY = "fixes_upgraded_by_name"
#: The mitigation notice whose downgraded-fix clause would name one of those
#: fixes, as ``(head, tail, written)``: the clause is written after the
#: judgment, for the fix ``_downgraded_fix`` gives then
#: (``write_deferred_fix_clause``); dropped once a deferred acceptance is
#: decided.
DEFERRED_FIX_CLAUSE_KEY = "deferred_fix_clause"


class _FixEntry(NamedTuple):
    """An entry of this response's ``solutions_to_add``. ``action``: the action
    it minted or kept (live turn), None (hold turn). ``is_fix``: not a
    WORKAROUND, on both turns (live: a SOLUTION, or a fix entry M5 downgraded)."""

    identity: str
    action: Any
    is_fix: bool


def _withdrawn_before(bearer: Any, held_since_turn: int) -> bool:
    """Withdrawn ``license_lost`` before the hold began, not by the hold
    itself: the hold changes nothing about it, so the ruled refusal stands."""
    return (
        bearer.state == "superseded"
        and bearer.superseded_reason == "license_lost"
        and (bearer.superseded_in_turn or 0) < held_since_turn
    )


def _refuse_withdrawn(
    metadata: dict[str, Any],
    action_id: str,
    licensed: bool,
    recorded: Optional[int] = None,
) -> None:
    """The ruled refusal of a fix withdrawn ``license_lost``: the withdrawn
    line once the license holds again, else the license line; ``recorded``,
    the turn the user's report was recorded at (INV-49)."""
    record_decision(
        metadata,
        NoticeCode.FIX_LICENCE_REFUSED,
        variant="withdrawn" if licensed else "licence",
        subject=action_id,
        **({} if recorded is None else {"recorded": recorded}),
    )


def _license_holds(case: Case, metadata: dict[str, Any]) -> bool:
    """The M5 license now, on the mint path's predicate."""
    return _solution_cause_validated(
        case, working_conclusion=_settled_working_conclusion(case, metadata)
    )


def _note_failed_fix(case: Case, bearer: Any, metadata: dict[str, Any]) -> None:
    """A registered fix named again but not re-sent, that identity no longer
    keeps: it may be re-applied, told why (``fix_standing``, #3120). One it
    calls standing is kept by no identity: its description is blank."""
    if standing_fix_action(case, bearer.description) is bearer:
        return
    reason, turns = fix_standing(case, bearer)
    record_decision(
        metadata,
        NoticeCode.FAILED_FIX_NOT_REREGISTERED,
        action_id=bearer.action_id,
        variant=reason or "no_identity",
        **turns,
    )


def _report_justified(case: Case, metadata: dict[str, Any]) -> bool:
    """The verdict ``_registration_justified`` reads, without its feedback."""
    return not metadata.get(FIX_JUSTIFICATION_KEY) or justification_skipped(case)


def is_relief_offer(action: Any) -> bool:
    """A MITIGATION, or a workaround 3D downgraded: what a relief decline
    rejects and the fallback holds relief on (#3332)."""
    return action.action_type == InvestigationActionType.MITIGATION or (
        is_workaround_downgrade(action)
    )


def awaits_answer(action: Any) -> bool:
    """Pending, and not a change the user already reported carrying out
    (INV-49): what ``<pending_action>`` renders and a relief decline rejects."""
    return action.state == "pending" and action.reported_done_in_turn is None


#: ``<user_changes>`` lists at most this many rows, the newest (INV-49).
USER_CHANGES_MAX = 8


def shown_pending_action(case: Case) -> Optional[Any]:
    """The one action ``<pending_action>`` shows (INV-33): the newest
    compliance-bearing pending action (a SOLUTION or MITIGATION carries a
    MILESTONE_TO_SET and drives a stage transition), else the newest pending
    one; None with none pending. A bare DIAGNOSTIC surfaces only when nothing
    compliance-bearing stands pending."""
    pending = [a for a in case.proposed_actions or [] if awaits_answer(a)]
    compliance_bearing = [
        a
        for a in pending
        if a.action_type
        in (InvestigationActionType.SOLUTION, InvestigationActionType.MITIGATION)
    ]
    return (compliance_bearing or pending)[-1] if pending else None


def shown_user_changes(case: Case) -> tuple[list, int]:
    """The rows ``<user_changes>`` shows, as ``(turn, action, registered)``
    in report order, and how many earlier rows it omits (INV-49, #3039): a
    registered fix or mitigation at the user's earlier report of it, else
    its acceptance; a change recorded but not registered at its report."""
    from faultmaven.core.investigation.cause_assurance import reported_turn

    registered = [
        a
        for a in case.proposed_actions or []
        if a.state == "accepted" and a.accepted_in_turn is not None
    ]
    rows = sorted(
        [(reported_turn(case, a) or a.accepted_in_turn, a, True) for a in registered]
        + [
            (a.reported_done_in_turn, a, False)
            for a in unregistered_reported_changes(case)
        ],
        key=lambda row: row[0],
    )
    omitted = max(0, len(rows) - USER_CHANGES_MAX)
    return rows[omitted:], omitted


#: At most this many withdrawn fixes are named, the newest (#3382); each
#: description collapsed and cut, as ``<user_changes>`` does.
WITHDRAWN_FIXES_MAX = 3
WITHDRAWN_FIX_DESCRIPTION_CHARS = 300


def carries_fix_route(action: Any) -> bool:
    """A ``<user_changes>`` row gives the model a way to register its fix: a
    SOLUTION, or a fix M5 downgraded to a DIAGNOSTIC (not a workaround), each
    carrying the block's register or re-propose line. A MITIGATION, or a
    workaround downgrade, with the same words gives none."""
    return action.action_type == InvestigationActionType.SOLUTION or (
        action.action_type == InvestigationActionType.DIAGNOSTIC
        and bool(action.downgrade_reason)
        and not is_workaround_downgrade(action)
    )


def pending_carries_fix_route(case: Case, action: Any) -> bool:
    """The ``<pending_action>`` cue gives the model a way to register the
    action's fix: a SOLUTION (``solution_accepted``), or a downgraded fix a
    ref registers by name (``registers_by_name``, the predicate the cue's
    IF_CARRIED_OUT line reads); any other cue registers no fix."""
    return action.action_type == InvestigationActionType.SOLUTION or registers_by_name(
        case, action
    )


def unshown_withdrawn_fixes(case: Case) -> list:
    """THE rule (#3382, Run A): a fix (``fix_identity``) is named while its
    newest SOLUTION bearer is superseded ``license_lost`` (its offer record:
    withdrawn before its cause was established; a SOLUTION superseded by a
    re-proposal is the model's own replacement, and names nothing), and no
    action bearing it is shown to the model this turn with a way to register
    it (the one ``<pending_action>`` shows, by ``pending_carries_fix_route``;
    the ``<user_changes>`` rows shown, by ``carries_fix_route``) nor
    registered as a fix (an accepted SOLUTION). Read from the renderers' own
    selections and route lines, never guessed from action states. Each the
    newest withdrawal's id, in withdrawal order. Callers decide whether the
    licence holds."""
    actions = case.proposed_actions or []
    rows, _omitted = shown_user_changes(case)
    shown = {
        fix_identity(a.description)
        for _turn, a, _registered in rows
        if carries_fix_route(a)
    }
    selected = shown_pending_action(case)
    if selected is not None and pending_carries_fix_route(case, selected):
        shown.add(fix_identity(selected.description))
    shown |= {
        fix_identity(a.description)
        for a in actions
        if a.state == "accepted" and a.action_type == InvestigationActionType.SOLUTION
    }
    newest: dict = {}
    for action in actions:
        if action.action_type == InvestigationActionType.SOLUTION:
            newest[fix_identity(action.description)] = action
    named = [
        action
        for identity, action in newest.items()
        if identity not in shown
        and action.state == "superseded"
        and action.superseded_reason == "license_lost"
    ]
    return sorted(named, key=lambda a: a.superseded_in_turn or 0)


def withdrawn_fix_route(actions: list) -> str:
    """The sentence naming ``actions`` (``unshown_withdrawn_fixes``, the
    newest ``WITHDRAWN_FIXES_MAX``) and how one is offered or registered
    again: a ref to it never registers it (ruled 2026-10-21), a re-proposal
    does, dated to the user's report when it was their previous message. It
    claims nothing about the cause."""
    shown = actions[-WITHDRAWN_FIXES_MAX:]

    def described(action) -> str:
        text = " ".join((action.description or "").split())
        if len(text) > WITHDRAWN_FIX_DESCRIPTION_CHARS:
            text = text[: WITHDRAWN_FIX_DESCRIPTION_CHARS - 3] + "..."
        return f"{action.action_id} (proposed turn {action.proposed_in_turn}: {text})"

    named = "; ".join(described(a) for a in shown)
    omitted = len(actions) - len(shown)
    more = f" (and {omitted} earlier)" if omitted else ""
    return (
        f"Withdrawn while the root cause was not established: {named}{more}. If "
        "one is the fix, re-propose it, with its description unchanged, as a "
        "SolutionToAdd; if the user reports carrying it out, also set "
        "solution_accepted with accepted_action_ref new_index_N naming the "
        "re-proposal, and accepted_fix_reported_in previous_message when the "
        "report was in their previous message."
    )


def _stamp_report(
    case: Case, action: Any, metadata: dict[str, Any], turn: int, carried: bool
) -> Optional[int]:
    """Stamp a refused report (``record_reported_change``) when it stands: a
    carried one was justified on its hold turn, a live one is justified now."""
    if not (carried or _report_justified(case, metadata)):
        return None
    return record_reported_change(action, turn)


def record_reported_change(action: Any, turn: int) -> Optional[int]:
    """INV-49 (#3039): stamp the turn the user reported carrying ``action``
    out, when the report does not register it. What the user did is a fact
    of the case apart from what it counts toward: the stamp registers
    nothing, and the first report wins. Returns the stamped turn."""
    if action.reported_done_in_turn is None:
        action.reported_done_in_turn = turn
    return action.reported_done_in_turn


def upgrade_downgraded_fix(
    case: Case, action: Any, metadata: dict[str, Any], leg: Any, subject: Any
) -> None:
    """M5's upgrade of a fix it downgraded, minted as at the mint: supersede
    the standing pending offers (INV-32), a pending SOLUTION, its licence
    from ``leg``, recorded as minted by this apply."""
    _supersede_pending_solution_offers(case, reason="reproposal")
    action.action_type = InvestigationActionType.SOLUTION
    action.downgrade_reason = None
    if action.state != "pending":
        action.state = "pending"
        action.superseded_reason = None
        action.superseded_in_turn = None
    action.licence_ids, action.licence_in_words = licence_leg_ids(case, leg, subject)
    metadata.setdefault(FIXES_MINTED_KEY, []).append((action.action_id, leg, subject))


def registers_by_name(case: Case, action: Any) -> bool:
    """An M5-downgraded fix DIAGNOSTIC (not the 3D workaround marker),
    pending or retired ``stale_pending``, whose fix no SOLUTION has registered
    or on offer, and no newer SOLUTION bears: a ref naming its ACTION_ID
    registers it, under its own description, on a live turn while the
    licence holds (#3039 R2). The name is the model's; the engine never
    infers it from wording (INV-49)."""
    if (
        action.action_type != InvestigationActionType.DIAGNOSTIC
        or not action.downgrade_reason
        or is_workaround_downgrade(action)
        or (action.state, action.superseded_reason)
        not in (("pending", None), ("superseded", "stale_pending"))
    ):
        return False
    identity = fix_identity(action.description)
    actions = case.proposed_actions
    at = actions.index(action)
    return not any(
        a.action_type == InvestigationActionType.SOLUTION
        and fix_identity(a.description) == identity
        and (index > at or a.state in ("pending", "accepted"))
        for index, a in enumerate(actions)
    )


def _named_fix_target(case: Case, action: Any) -> None:
    """A fix registered by name takes the ``node_id`` of the ``Solution`` row
    its mint wrote (the same content key) when that node is on the case, else
    no named target, kinded as an unnamed fix is (#3039 R2)."""
    if action.target_named or action.fix_kind is not None:
        return
    key = action_content_key(action)
    node_id = next(
        (
            sol.node_id
            for sol in case.solutions
            if solution_content_key(sol) == key and sol.node_id
        ),
        None,
    )
    if node_id in case.causal_nodes:
        action.target_ids, action.target_named = [node_id], True


def _downgraded_workaround(case: Case) -> Any:
    """The newest pending WORKAROUND 3D downgraded to DIAGNOSTIC
    (``is_workaround_downgrade``): what an unregistered
    ``mitigation_accepted`` reports carrying out (INV-49)."""
    return next(
        (
            a
            for a in reversed(case.proposed_actions)
            if a.state == "pending"
            and a.action_type == InvestigationActionType.DIAGNOSTIC
            and is_workaround_downgrade(a)
        ),
        None,
    )


def _downgraded_fix(case: Case) -> Any:
    """The newest pending fix M5 downgraded to DIAGNOSTIC (a downgrade reason
    that is not the 3D marker), unless it is already on record as carried
    out, nor one no ref registers by name (``registers_by_name``); never an
    older one behind it. ``mitigation_accepted`` never stamps
    it: the engine never infers which fix an unnamed report means (INV-49)."""
    fix = next(
        (
            a
            for a in reversed(case.proposed_actions)
            if a.state == "pending"
            and a.action_type == InvestigationActionType.DIAGNOSTIC
            and a.downgrade_reason
            and not is_workaround_downgrade(a)
        ),
        None,
    )
    if fix is None or fix.reported_done_in_turn is not None:
        return None
    return fix if registers_by_name(case, fix) else None


def _downgraded_fix_clause(fix: Any) -> str:
    """The rejected ``mitigation_accepted``'s clause naming a downgraded fix.
    A fix is reported through the fix channel, by name: stamp nothing, and
    say how (#3039 re-run). Self-contained: <pending_action> may render
    another action. One route whatever the licence: the ref registers it
    once its cause is established and records it until then (#3039 R2), so
    it reads no licence. Never written on a hold turn, which holds
    ``mitigation_accepted`` with the revision."""
    aid = fix.action_id
    return (
        f" DIAGNOSTIC {aid} is a downgraded fix. Only if the user reported "
        f"carrying out {aid}, set solution_accepted with accepted_action_ref "
        f"{aid} (accepted_fix_reported_in previous_message when they reported "
        "it in the previous message): that registers it as the fix once its "
        "root cause is established, and puts the report on record until then."
    )


def write_deferred_fix_clause(case: Case, metadata: dict[str, Any]) -> None:
    """Write the downgraded-fix clause the stage gates held back
    (``DEFERRED_FIX_CLAUSE_KEY``) on the case as it stands: for the fix
    ``_downgraded_fix`` gives now; none when it gives none (#3039 R1).
    Rewrites its own last text, so a later judgment restates it; none
    follows a decided deferred acceptance
    (``_rejudge_m5_downgrades`` drops the key)."""
    held = metadata.get(DEFERRED_FIX_CLAUSE_KEY)
    notices = metadata.get("system_notices") or []
    if held is None or held[2] not in notices:
        return
    head, tail, written = held
    fix = _downgraded_fix(case)
    clause = _downgraded_fix_clause(fix) if fix is not None else ""
    text = head + clause + tail
    notices[notices.index(written)] = text
    metadata[DEFERRED_FIX_CLAUSE_KEY] = (head, tail, text)


def _refuse_fix_ref(
    case: Case, metadata: dict[str, Any], ref: Any, what: str, recorded: str = ""
) -> None:
    """Refuse a ref; ``recorded``: the sentence saying the user's report was
    recorded anyway (``recorded_change_clause``, INV-49)."""
    logger.warning(
        f"Rejected stage-gate milestone 'solution_accepted' for case "
        f"{case.case_id}: accepted_action_ref {ref!r} names {what}"
    )
    _add_system_feedback(
        metadata,
        f"SYSTEM: 'solution_accepted' was not registered: accepted_action_ref "
        f"{ref} names {what}. It must name the SOLUTION the user carried out: "
        "its ACTION_ID, or new_index_N for one this response proposes." + recorded,
    )


def _what_is_named(action: Any) -> str:
    """How a refusal describes the action a ref names."""
    what = f"{action.action_id}, a {action.action_type.value.upper()}"
    if action.state == "rejected":
        again = (
            "; a re-proposal is downgraded again while the case has no "
            "SYMPTOM_EVIDENCE"
            if is_workaround_downgrade(action)
            else ""
        )
        return what + (
            " (declined: to take it up, re-propose it and set "
            "mitigation_accepted in the same response)"
            f"{again}"
        )
    if action.action_type == InvestigationActionType.MITIGATION:
        return what + " (set mitigation_accepted for it)"
    if action.downgrade_reason:
        return what + " (downgraded; see its ENGINE_NOTE)"
    return what


def _fix_named_by(
    case: Case,
    ref: str,
    action: Any,
    metadata: dict[str, Any],
    proposed: set,
    report_turn: Optional[int] = None,
) -> Optional[tuple[str, str]]:
    """The fix a ref naming ``action`` resolves to, type-matched (INV-32): a
    SOLUTION's own; a DIAGNOSTIC's only when a NEWER SOLUTION bears it, or a
    hold turn proposes it; a MITIGATION's never."""
    identity, what = fix_identity(action.description), _what_is_named(action)
    if action.action_type != InvestigationActionType.SOLUTION:
        bearer = _newest_fix_bearer(case, identity)
        actions = case.proposed_actions
        if action.action_type == InvestigationActionType.MITIGATION or (
            identity not in proposed
            and (bearer is None or actions.index(bearer) < actions.index(action))
        ):
            turn = (
                _stamp_report(
                    case,
                    action,
                    metadata,
                    case.current_turn if report_turn is None else report_turn,
                    carried=False,
                )
                if action.action_type == InvestigationActionType.DIAGNOSTIC
                else None
            )
            if turn is not None:
                _refuse_fix_ref(
                    case,
                    metadata,
                    ref,
                    what,
                    recorded=recorded_change_clause(action.action_id, turn),
                )
                return None
            _refuse_fix_ref(case, metadata, ref, what)
            return None
    return identity, what


def _newest_pending_solution(case: Case) -> Any:
    return next(
        (
            action
            for action in reversed(case.proposed_actions)
            if action.state == "pending"
            and action.action_type == InvestigationActionType.SOLUTION
        ),
        None,
    )


def _fix_entries(
    proposals: Sequence[Any], held: Optional[Sequence[Any]], fixes: Sequence[Any] = ()
) -> list:
    if held is not None:
        return [
            _FixEntry(
                fix_identity(item.description),
                None,
                item.solution_type != SolutionType.WORKAROUND,
            )
            for item in held
        ]
    return [
        _FixEntry(
            fix_identity(action.description),
            action,
            action.action_type == InvestigationActionType.SOLUTION
            or any(action is f for f in fixes),
        )
        for action in proposals
    ]


def _carried_fixes(case: Case) -> set:
    """The fix identities this pending revision's bundles already carry."""
    staged = pending_revision(case).staged
    return {bundle.held_fix for bundle in staged if bundle.held_fix}


def _note_unnamed_acceptance(
    case: Case, entries: list, metadata: dict[str, Any], *, holding: bool
) -> None:
    """A ``solution_accepted`` with no ref after a fix is registered: absorbed,
    since models re-emit standing booleans, with one line naming what WOULD
    register, should the user have run another fix."""
    line = None
    carried = _carried_fixes(case) if holding else set()
    for index in reversed(range(len(entries))):
        entry = entries[index]
        downgraded = entry.action is not None and entry.action.action_type != (
            InvestigationActionType.SOLUTION
        )
        if not entry.is_fix or entry.identity in carried or downgraded:
            continue
        kept = standing_fix_action(case, entry.identity) if holding else entry.action
        if kept is not None and kept.state == "accepted":
            continue  # the registered fix, restated
        line = (
            "Only if the user reported carrying out the fix this response "
            f"proposes, set accepted_action_ref to new_index_{index} with "
            "solution_accepted; otherwise leave solution_accepted unset."
        )
        break
    if line is None:
        pending = _newest_pending_solution(case)
        if pending is None:
            return
        aid = pending.action_id
        line = (
            f"SOLUTION {aid} is pending. Only if the user reported carrying out "
            f"{aid}, set accepted_action_ref to {aid} with solution_accepted; "
            "otherwise leave solution_accepted unset."
        )
    _add_system_feedback(
        metadata,
        "SYSTEM: 'solution_accepted' was not registered again: a fix is already "
        "registered, and an acceptance after it registers only the fix it "
        "names. " + line,
    )


def _new_index(ref: str, entries: Sequence[Any]) -> Optional[int]:
    """The entry a ``new_index_N`` ref names, read as ``int()`` reads it; None
    when it names none."""
    try:
        index = int(ref.removeprefix("new_index_"))
    except ValueError:
        return None
    return index if 0 <= index < len(entries) else None


def _resolve_fix_identity(
    case: Case,
    ref: Optional[str],
    entries: list,
    metadata: dict[str, Any],
    *,
    holding: bool,
    report_turn: Optional[int] = None,
    name_withdrawn: bool = False,
) -> Optional[tuple[str, str]]:
    """Step 1: the fix identity an acceptance names, and how a refusal would
    describe what its ref names; None once a notice has settled it.
    ``report_turn``: the turn a refused report is recorded at (INV-49).

    An ACTION_ID gives the named action's fix; ``new_index_N`` the Nth entry of
    this response's ``solutions_to_add``; no ref, with no fix registered yet,
    this response's last fix proposal, else the pending SOLUTION."""
    if ref is None:
        if case.progress.solution_accepted:
            _note_unnamed_acceptance(case, entries, metadata, holding=holding)
            return None
        carried = holding and [
            b.turn for b in pending_revision(case).staged if b.held_fix
        ]
        if carried:
            _add_system_feedback(
                metadata,
                "SYSTEM: 'solution_accepted' was not registered again: the fix "
                f"execution reported at turn {carried[-1]} stands, held until the "
                "user confirms the revised problem statement. Only if the user "
                "carried out another fix, name it with accepted_action_ref.",
            )
            return None
        fixes = [entry for entry in entries if entry.is_fix]
        if fixes:
            return fixes[-1].identity, "the fix this response proposes"
        pending = _newest_pending_solution(case)
        if pending is not None:
            return fix_identity(pending.description), _what_is_named(pending)
        logger.warning(
            f"Rejected stage-gate milestone 'solution_accepted' for case "
            f"{case.case_id}: no pending SOLUTION ProposedAction exists"
        )
        # A fix withdrawn before its cause was established renders nowhere
        # else, so the model may have had nothing to name (#3382).
        withdrawn = unshown_withdrawn_fixes(case) if name_withdrawn else []
        _add_system_feedback(
            metadata,
            NO_PENDING_SOLUTION_NOTICE
            + (f" {withdrawn_fix_route(withdrawn)}" if withdrawn else ""),
        )
        return None
    if ref.startswith("new_index_"):
        index = _new_index(ref, entries)
        if index is None:
            _refuse_fix_ref(case, metadata, ref, "no fix this response proposes")
            return None
        entry = entries[index]
        if entry.action is not None:
            return _fix_named_by(
                case,
                ref,
                entry.action,
                metadata,
                {entry.identity} if entry.is_fix else set(),
                report_turn,
            )
        if not entry.is_fix:
            _refuse_fix_ref(
                case, metadata, ref, "a WORKAROUND (set mitigation_accepted for it)"
            )
            return None
        return entry.identity, "the fix this response proposes"
    named = next((a for a in case.proposed_actions if a.action_id == ref), None)
    if named is None:
        # A fix withdrawn before its cause was established renders nowhere,
        # so the model may have nothing to name (#3382): name it here.
        withdrawn = unshown_withdrawn_fixes(case) if name_withdrawn else []
        _refuse_fix_ref(
            case,
            metadata,
            ref,
            "no action on this case",
            f" {withdrawn_fix_route(withdrawn)}" if withdrawn else "",
        )
        return None
    proposed = {e.identity for e in entries if e.is_fix} if holding else set()
    return _fix_named_by(case, ref, named, metadata, proposed, report_turn)


def _bearer_registers(
    case: Case,
    bearer: Any,
    metadata: dict[str, Any],
    *,
    carried: bool,
    licensed: Optional[bool] = None,
    reported_in: Optional[int] = None,
) -> bool:
    """Step 2, THE state rule (live gate and replay): whether the newest fix
    action bearing the named fix (``_newest_fix_bearer``) registers.

    A DIAGNOSTIC bearer, refused, is stamped as carried out
    (``record_reported_change``, INV-49) at ``reported_in`` (the carried
    report's turn at a replay) or this turn, when the report is justified.

    Every case the rule keeps:

    - pending registers;
    - accepted is a re-assertion, absorbed: silently while identity keeps
      the registered fix, with ``_note_failed_fix``'s "is registered …
      re-propose it" line, stating why, once identity no longer keeps it —
      live or ``carried`` alike (a carried re-run of a failed fix whose
      re-send an earlier bundle downgraded is a report, never silence, #2256);
    - superseded registers only while the M5 license holds now (the mint
      path's predicate), and on a live turn only as a ``reproposal``: one
      withdrawn ``license_lost`` stays refused (ruled 2026-10-21). A decision
      ``carried`` through a revision hold registers on the license whatever
      superseded it, since the hold withdraws every pending fix — except one
      withdrawn before the hold began, which ``_register_carried_fix`` refuses
      as the hold turn would have;
    - an M5-downgraded DIAGNOSTIC (this apply's, or an earlier bundle's at a
      replay) is the bearer only while the license is down at the decision,
      or when no SOLUTION bears the identity: the license line while it is
      down, the downgraded line once it holds (a copy cannot register at a
      replay; its ACTION_ID registers it on a live turn, #3039 R2).

    ``licensed`` is the M5 license at this decision, computed once by a
    carried decision, or by a live decision made on the state the apply's
    recompute leaves (``decide_deferred_fix_acceptance``, #3039 R1). A live
    decision made at the stage gates passes nothing: it never has a
    superseded bearer nor one of this apply's downgraded copies
    (``_decision_reads_final_state``)."""
    turn = case.current_turn if reported_in is None else reported_in
    if bearer.action_type != InvestigationActionType.SOLUTION:
        recorded = _stamp_report(case, bearer, metadata, turn, carried)
        record_decision(
            metadata,
            NoticeCode.FIX_LICENCE_REFUSED,
            variant="downgraded" if licensed else "licence",
            subject=bearer.action_id,
            **({} if recorded is None else {"recorded": recorded}),
        )
        return False
    if bearer.state == "pending":
        return True
    if bearer.state == "accepted":
        _note_failed_fix(case, bearer, metadata)
        return False
    if bearer.state == "superseded":
        if licensed is None:
            licensed = _license_holds(case, metadata)
        if licensed and (carried or bearer.superseded_reason == "reproposal"):
            return True
        _refuse_withdrawn(
            metadata,
            bearer.action_id,
            licensed,
            _stamp_report(case, bearer, metadata, turn, carried),
        )
        return False
    recorded = _stamp_report(case, bearer, metadata, turn, carried)
    _refuse_fix_ref(
        case,
        metadata,
        bearer.action_id,
        f"{bearer.action_id}, a {bearer.state} SOLUTION",
        recorded=(
            ""
            if recorded is None
            else recorded_change_clause(bearer.action_id, recorded)
        ),
    )
    return False


def _registration_justified(case: Case, metadata: dict[str, Any]) -> bool:
    """A registration, now or carried, is justified like the first fix: the
    verdict ``process_response_structured`` computed before the apply."""
    error = metadata.get(FIX_JUSTIFICATION_KEY)
    if not error or justification_skipped(case):
        return True
    logger.warning(
        f"Rejected stage-gate milestone 'solution_accepted' for case "
        f"{case.case_id}: the registration is not justified"
    )
    add_evidence_validation_feedback(
        metadata, not_recorded=["solution_accepted"], errors=[error]
    )
    return False


def _hold_settles(
    case: Case,
    identity: str,
    entries: list,
    ref: Optional[str],
    what: str,
    metadata: dict[str, Any],
) -> bool:
    """On a hold turn, settle now (absorb or refuse) what a hold cannot change;
    False means carry it."""
    if identity in _carried_fixes(case):
        return True  # carried already in this revision: once is enough
    standing = standing_fix_action(case, identity)
    if standing is not None and standing.state == "accepted":
        return True  # a re-assertion: the registered fix, kept by identity
    if any(entry.is_fix and entry.identity == identity for entry in entries):
        return False  # this response proposes it: the replay mints or keeps it
    bearer = _newest_fix_bearer(case, identity)
    if bearer is None:
        _refuse_fix_ref(case, metadata, ref, what)
        return True
    if bearer.state == "accepted":  # not re-sent: settled as on a live turn
        _note_failed_fix(case, bearer, metadata)
        return True
    if _withdrawn_before(bearer, pending_revision(case).held_since_turn):
        _refuse_withdrawn(
            metadata,
            bearer.action_id,
            _license_holds(case, metadata),
            _stamp_report(case, bearer, metadata, case.current_turn, carried=False),
        )
        return True
    return False


def _carry_fix(
    case: Case, identity: str, user_message: str, metadata: dict[str, Any]
) -> None:
    """Record the decision on this turn's staged bundle, for the replay."""
    hold_fix_on_revision(
        case,
        identity=identity,
        user_message=user_message or "",
        evidence_added=metadata.get("evidence_slots", []),
    )
    logger.info(
        "Case %s: carried a fix acceptance at turn %s", case.case_id, case.current_turn
    )
    _add_system_feedback(
        metadata,
        "solution_accepted is held until the user confirms the revised problem "
        "statement: the fix it names then registers as carried out at this "
        "turn, under the same gates as any fix (a permanent fix still needs an "
        "established cause). Do not set it again.",
    )


def decide_fix_acceptance(
    case: Case,
    m: Any,
    metadata: dict[str, Any],
    *,
    proposals: Sequence[Any] = (),
    held: Optional[Sequence[Any]] = None,
    fixes: Sequence[Any] = (),
    user_message: str = "",
    licensed: Optional[bool] = None,
) -> Any:
    """THE decision: whether this response's ``solution_accepted`` registers a
    fix, and which SOLUTION action. Returns the action to register now, or None.

    Called once per apply: at the stage gates, after the solutions step, or,
    for a live decision that reads what M5's judgment decides
    (``_decision_reads_final_state``), after that judgment on the state the
    apply's recompute leaves (``decide_deferred_fix_acceptance``), with
    ``licensed`` the M5 licence on that state (#3039 R1). ``proposals``: the
    actions this response's ``solutions_to_add`` entries minted or kept, in
    order.
    ``held``: on a hold turn, those entries, staged rather than minted.
    ``fixes``: the actions minted from fix entries (not WORKAROUNDs) by this
    apply and, at a replay, by its earlier bundles (``REPLAY_FIX_SLOTS_KEY``).

    A live ref naming an M5-downgraded fix on record (``registers_by_name``)
    while ``licensed`` registers it by name (#3039 R2): once justified, that
    DIAGNOSTIC upgraded in place (``upgrade_downgraded_fix``, INV-32), its
    stamp kept.
    Otherwise step 1 resolves a fix identity; on a live turn step 2 applies
    the state rule to its newest bearer, and a registration is justified like
    the first (``FIX_JUSTIFICATION_KEY``). A hold turn registers nothing: it
    settles what a hold cannot change and carries the rest, justified, on its
    bundle; the replay applies the same state rule (``_register_carried_fix``)."""
    ref = _normalise_id_ref(getattr(m, "accepted_action_ref", None)) or None
    declared = getattr(m, "accepted_fix_reported_in", None) == "previous_message"
    if not getattr(m, "solution_accepted", False):
        if ref:
            _add_system_feedback(
                metadata,
                f"SYSTEM: accepted_action_ref {ref} was ignored: it is read only "
                "with solution_accepted. Set both only when the user reports "
                "carrying out that fix.",
            )
        if declared:
            _ignore_fix_report(case, metadata, "unaccepted")
        return None
    entries = _fix_entries(proposals, held, fixes)
    # The turn a refused report is recorded at (INV-49): the user's previous
    # message when the model declares it (#2427), on a live turn only; a hold
    # turn carries its decision at this turn.
    report_turn = (
        max(1, case.current_turn - 1)
        if declared and held is None
        else case.current_turn
    )
    named = (
        next((a for a in case.proposed_actions if a.action_id == ref), None)
        if held is None and licensed and ref and not ref.startswith("new_index_")
        else None
    )
    if named is not None and registers_by_name(case, named):
        if not _registration_justified(case, metadata):
            return None
        leg = solution_licence_leg(case)
        upgrade_downgraded_fix(case, named, metadata, leg, licence_subject(case, leg))
        _named_fix_target(case, named)
        metadata.setdefault(FIXES_UPGRADED_BY_NAME_KEY, []).append(named.action_id)
        return named
    resolved = _resolve_fix_identity(
        case,
        ref,
        entries,
        metadata,
        holding=held is not None,
        report_turn=report_turn,
        # A refusal names a withdrawn fix only where the acceptance could
        # register its re-proposal: a live turn, on the decision's licence.
        name_withdrawn=held is None
        and (licensed if licensed is not None else _license_holds(case, metadata)),
    )
    if resolved is None:
        return None
    identity, what = resolved
    if held is not None:
        if _hold_settles(case, identity, entries, ref, what, metadata):
            return None
        if _registration_justified(case, metadata):
            _carry_fix(case, identity, user_message, metadata)
            if declared:
                _ignore_fix_report(case, metadata, "carried", turn=case.current_turn)
        return None
    bearer = _newest_fix_bearer(case, identity, fixes, licensed=bool(licensed))
    if bearer is None:
        _refuse_fix_ref(case, metadata, ref, what)
        return None
    if not _bearer_registers(
        case,
        bearer,
        metadata,
        carried=False,
        licensed=licensed,
        reported_in=report_turn,
    ):
        return None
    if not _registration_justified(case, metadata):
        return None
    return bearer


def _decision_reads_final_state(
    case: Case,
    m: Any,
    proposals: Sequence[Any],
    fixes: Sequence[Any],
    copies: set,
) -> bool:
    """Whether a live ``solution_accepted`` reads the type, the downgrade or
    the licence of a fix this apply's M5 downgraded (``copies``, their ids),
    or the licence for a superseded bearer (#3039 R1), or names an
    M5-downgraded fix on record (``registers_by_name``, R2), read without a
    write.
    Such a decision is made after M5's judgment, on the state the apply's
    recompute leaves (``decide_deferred_fix_acceptance``); any other is made
    at the stage gates. The bearer choice is where a copy's
    type decides: ``_fix_named_by`` passes a ref to an entry of this response
    whatever its type, and passes a ref to an older action only when a newer
    SOLUTION bears its fix, which a copy can be only as that fix's bearer.
    ``_note_unnamed_acceptance`` reads each entry's type. Accepting a pending
    SOLUTION reads no licence, on any turn."""
    if not getattr(m, "solution_accepted", False):
        return False
    entries = _fix_entries(proposals, None, fixes)
    ref = _normalise_id_ref(getattr(m, "accepted_action_ref", None)) or None
    named = next((a for a in case.proposed_actions if a.action_id == ref), None)
    if ref is None and case.progress.solution_accepted:
        return any(
            e.action is not None and e.action.action_id in copies for e in entries
        )
    if ref is None:
        fix_entries = [e for e in entries if e.is_fix]
        named = (
            fix_entries[-1].action if fix_entries else _newest_pending_solution(case)
        )
    elif ref.startswith("new_index_"):
        index = _new_index(ref, entries)
        if index is not None:
            named = entries[index].action
    if named is None:
        return False
    if (
        ref is not None
        and not ref.startswith("new_index_")
        and registers_by_name(case, named)
    ):
        return True  # it may register by name, on the licence (#3039 R2)
    bearer = _newest_fix_bearer(case, fix_identity(named.description), fixes)
    return bearer is not None and (
        bearer.action_id in copies or bearer.state == "superseded"
    )


def decide_deferred_fix_acceptance(
    case: Case,
    metadata: dict[str, Any],
    proposals: Sequence[Any],
    fixes: Sequence[Any],
) -> Any:
    """A live ``solution_accepted`` deferred at the stage gates, decided by
    ``decide_fix_acceptance``, with the licence on the predicate the
    withdrawal reads, and registered with the same side effects. Returns the
    action registered, or None.

    A ``solution_accepted`` that reads a fix the same response proposes, or
    that names an M5-downgraded fix on record, is decided once (INV-32), on
    the state the apply's recompute leaves: the
    last state the response's own work produces. What that decision read is
    the turn's record: the final recompute re-types no fix of a turn that
    decided one, a fix the acceptance did not name included, and the
    mitigation notice's downgraded-fix clause is not rewritten (this pops
    ``M5_DOWNGRADED_KEY``, registered or not). A registration stands when the licence later falls, and a refusal stands
    when housekeeping later raises it; the report it stamped is registered on
    a later turn (#3039 R1)."""
    deferred = metadata.pop(DEFERRED_FIX_ACCEPTANCE_KEY, None)
    if deferred is None:
        return None
    metadata.pop(M5_DOWNGRADED_KEY, None)
    m, user_message = deferred
    bearer = decide_fix_acceptance(
        case,
        m,
        metadata,
        proposals=proposals,
        fixes=fixes,
        user_message=user_message,
        licensed=_solution_cause_validated(case),
    )
    if bearer is not None:
        _apply_stage_gate_side_effects(
            case,
            {"solution_accepted"},
            user_message,
            metadata,
            solution_action=bearer,
            fix_reported_in=getattr(m, "accepted_fix_reported_in", None),
            minted=fixes,
        )
    return bearer


def _register_carried_fix(
    case: Case, carried: Any, metadata: dict[str, Any], fixes: Sequence[Any]
) -> Any:
    """At the replay: the state rule on the newest fix action bearing the
    carried fix (``carried``, the staged bundle), among SOLUTIONs and the
    replay's ``fixes``; the license line when none bears it. The license is
    read once, here: an earlier bundle's downgraded copy outranks a SOLUTION
    only while it is down at this bundle (#2256). A SOLUTION withdrawn before
    the hold began is refused as the hold turn refuses it (``_hold_settles``):
    a re-send on the hold turn carried the decision past that refusal, and
    the replay, minting the re-send under the license of ITS bundle, must not
    land it on the withdrawn action."""
    licensed = _license_holds(case, metadata)
    bearer = _newest_fix_bearer(case, carried.held_fix, fixes, licensed=licensed)
    if bearer is None:
        record_decision(
            metadata,
            NoticeCode.FIX_LICENCE_REFUSED,
            variant="licence",
            subject=f"the fix the user reported running at turn {carried.turn}",
        )
        return None
    if bearer.action_type == InvestigationActionType.SOLUTION and _withdrawn_before(
        bearer, metadata.get(REPLAY_HELD_SINCE_KEY, 0)
    ):
        _refuse_withdrawn(
            metadata,
            bearer.action_id,
            licensed,
            _stamp_report(case, bearer, metadata, carried.turn, carried=True),
        )
        return None
    registers = _bearer_registers(
        case,
        bearer,
        metadata,
        carried=True,
        licensed=licensed,
        reported_in=carried.turn,
    )
    return bearer if registers else None


def _ignore_fix_report(
    case: Case, metadata: dict[str, Any], reason: str, **turns: Any
) -> None:
    """``accepted_fix_reported_in`` previous_message was not applied (#2427):
    logged with the decider's code and turns, and one line, rendered after the
    cycle's record, so the model does not go on reading the fix as dated to
    the previous message, as for an ignored ``accepted_action_ref``.
    ``reason`` is the decider's code, ``turns`` the turns its line names."""
    logger.info(
        "Case %s: accepted_fix_reported_in=previous_message ignored at turn %s: "
        "%s %s",
        case.case_id,
        case.current_turn,
        reason,
        turns,
    )
    record_decision(metadata, NoticeCode.FIX_REPORT_IGNORED, reason=reason, **turns)


def _date_to_the_report(case: Case, target: Any, metadata: dict[str, Any]) -> None:
    """Date ``target``, a live SOLUTION registration stamped this turn, to the
    previous turn: the model declared that the user reported carrying it out
    in their previous message (``accepted_fix_reported_in``, #2427). Nothing is
    inferred from the evidence; ``registered_in_turn`` keeps this turn. Not
    when the record holds the user's report of carrying it out before the
    previous message (``reported_turn``, #3039 R2).

    Bounded so that no observation leaves the window that judged it. With no
    fix dated before, window 0 takes no bound (#2501): a relapse of it before
    the previous turn reads the same (its end is inclusive, and the rows it
    read are all before it); a mixed paste in the previous turn (the problem
    gone and present) can become its relapse once dating moves the gone rows
    into the new window, the conservative direction; and a persistence row of
    this turn is judged in the new window. With one, its window must have
    FAILED before the previous turn (a failure is final), and its
    disconfirmation must read the same with this fix dated either way.
    The fix is then kinded against the previous turn's own record
    (``TurnProgress.cause_at_start``, #2036 D2.3). Read before the settle,
    the new attempt counts as a remediation here, which only widens the
    window that judged it. Otherwise the declaration is ignored, with a
    line. The window's verdict is read as the deciders read it (carried,
    #3046 S3a-2); its pair, both times, off the fresh read: a carried pair
    reads the same either way, and the guard would never fire."""
    from faultmaven.core.investigation.cause_assurance import (
        FIX_FAILED,
        carried_fix_windows,
        fix_windows,
        reported_turn,
    )

    turn, previous = case.current_turn, case.current_turn - 1
    if previous < 1:
        _ignore_fix_report(case, metadata, "no_previous", turn=turn)
        return
    # The report on record before the previous message stays the record of
    # when it was done (#3039 R2): the stamp's one reader in a decision.
    reported = reported_turn(case, target)
    if reported is not None and reported < previous:
        _ignore_fix_report(
            case, metadata, "reported_earlier", reported=reported, turn=turn
        )
        return
    # The window before this fix, ending at this turn.
    judged = carried_fix_windows(case)[-2]
    pair = fix_windows(case)[-2].disconfirmation
    if judged.fix_turn is not None and (
        judged.state != FIX_FAILED or judged.failure_turn >= previous
    ):
        _ignore_fix_report(
            case,
            metadata,
            "window_not_failed",
            fix_turn=judged.fix_turn,
            previous=previous,
            turn=turn,
        )
        return
    target.accepted_in_turn = previous
    if judged.fix_turn is not None and fix_windows(case)[-2].disconfirmation != pair:
        target.accepted_in_turn = turn
        _ignore_fix_report(
            case,
            metadata,
            "decides_disconfirmation",
            fix_turn=judged.fix_turn,
            previous=previous,
            turn=turn,
        )
        return
    # A hold turn's record holds the pool without its staged cause work, which
    # this turn's confirmation just replayed (#2036 D2.3).
    if _previous_turn_held(case):
        target.accepted_in_turn = turn
        _ignore_fix_report(
            case, metadata, "previous_held", previous=previous, turn=turn
        )
        return
    target.registered_in_turn = turn


def _previous_turn_held(case: Case) -> bool:
    """Whether the previous turn started inside the hold of the revised
    statement confirmed this turn (a REVISION accepted now, in the offer
    record): its record says so (``FixCause.held``), so its pool lacks the
    cause work the confirmation replayed. The turn that opened the hold
    started before its own cause work was staged, so its record holds."""
    record = next(
        (t for t in case.turn_history if t.turn_number == case.current_turn - 1),
        None,
    )
    return bool(
        getattr(getattr(record, "cause_at_start", None), "held", False)
    ) and any(
        a.kind == OfferKind.REVISION
        and a.answer == AnswerKind.ACCEPTED
        and a.at_turn == case.current_turn
        for a in case.offer_record.answers
    )


def _apply_stage_gate_side_effects(
    case: Case,
    completed_gates: set[str],
    user_message: str,
    metadata: dict[str, Any],
    *,
    solution_action: Any = None,
    fix_reported_in: Optional[str] = None,
    carried: Any = None,
    minted: Sequence[Any] = (),
    declared: bool = False,
) -> None:
    """Apply side effects when stage-gate milestones are completed.

    When a stage-gate milestone registers, we:
    1. Mark the ProposedAction OF THE GATE'S TYPE as "accepted" —
       ``solution_accepted`` the SOLUTION ``decide_fix_acceptance`` decided
       (``solution_action``; none, no registration), the mitigation-accept
       signal the most recent pending MITIGATION. Type-matched targeting
       (INV-32 hardening): the old any-type pick could stamp "accepted" on a
       never-executed SOLUTION when the user reported a mitigation (or vice
       versa), and an accepted offer is a PERMANENT liveness source for the
       derived ``solution_proposed`` — a misattributed accept re-latches the
       frame the withdrawal machinery exists to dissolve.
       ``mitigation_verified`` alone accepts nothing (its action was accepted
       at the accept step).
    2. For a SOLUTION (#2105): a superseded action is restored first; the stamp
       and the attempt's message are a ``carried`` decision's hold turn's, else
       this turn's. On a live turn whose ``fix_reported_in`` declares the
       report in the previous message, the stamp alone moves to the previous
       turn, within its bound (``_date_to_the_report``, #2427); the attempt's
       message stays this turn's. And
       ``progress.solution_accepted`` plus one ``milestones_completed`` entry
       record each registration.
    3. Create an ActionAttempt audit record per accepted action. A MITIGATION
       is stamped with ``emission_turn``: a replayed one's hold turn (#2100).
    4. Handle a verified, or ``declared`` stable, mitigation's side effects
       (3B propose-close). ``_apply_stage_gate_signals`` calls this for them
       after the acceptances, whose attempt the verdict reads (#2100).

    This replaces the old compliance_detector.py logic — the LLM now
    detects compliance per Framework §4.1.
    """
    for gate, target_type in _GATE_ACTION_TYPE.items():
        if gate not in completed_gates:
            continue
        is_solution = target_type == InvestigationActionType.SOLUTION
        if is_solution:
            target = solution_action
        else:
            target = next(
                (
                    action
                    for action in reversed(case.proposed_actions)
                    if action.state == "pending" and action.action_type == target_type
                ),
                None,
            )
        if target is None:
            continue
        if target.state == "superseded":
            # Restored to pending, then accepted: the user ran the fix named.
            logger.info(
                f"Restored superseded SOLUTION {target.action_id} "
                f"({target.superseded_reason}) for case {case.case_id}: the "
                "user reported carrying it out"
            )
            target.state = "pending"
            target.superseded_reason = None
            target.superseded_in_turn = None
        target.state = "accepted"
        # #987: stamp WHEN the user executed it. `proposed_in_turn` is the OFFER
        # turn; anything reasoning about what happened *after the fix* (M6's
        # persistence precondition) must key on execution, or evidence from the
        # offering turn — recorded before the fix was ever run — reads as a
        # post-fix outcome. A decision carried through a revision hold was
        # executed at its hold turn, not at the replay.
        by_carry = is_solution and carried is not None
        if by_carry:
            target.accepted_in_turn = carried.turn
        elif is_solution:
            target.accepted_in_turn = case.current_turn
        else:
            # Local import: statement_revision imports this module.
            from .statement_revision import emission_turn

            target.accepted_in_turn = emission_turn(case, metadata)
        if is_solution and not by_carry and fix_reported_in == "previous_message":
            _date_to_the_report(case, target, metadata)
        # INV-33: a SOLUTION acceptance moves the case to TREATMENT (verify the
        # executed fix). Retire the DIAGNOSTIC asks the offer shadowed so an
        # earlier pre-fix ask cannot resurface in <pending_action> once the
        # accepted SOLUTION (now state="accepted", no longer "pending") stops
        # covering it — the symmetric twin of the withdrawal-path retirement.
        # SOLUTION-scoped, NOT mitigation: accepting a SOLUTION moves the case to
        # TREATMENT (diagnosis is done, pre-fix asks are stale), but accepting a
        # MITIGATION keeps it in active diagnosis where a shadowed DIAGNOSTIC is
        # plausibly still live — retiring it there could drop a real ask. A
        # genuinely-stale accumulation under a mitigation falls under the general
        # "DIAGNOSTIC asks carry no lifecycle" boundary INV-33 leaves standing.
        if is_solution:
            metadata.setdefault(FIXES_ACCEPTED_KEY, []).append(target.action_id)
            # A fix registered by name is proposed at this turn, as its
            # verbatim re-proposal would be (#3039 R2).
            by_name = metadata.get(FIXES_UPGRADED_BY_NAME_KEY) or ()
            _retire_shadowed_diagnostic_asks(
                case,
                before_turn=(
                    case.current_turn
                    if target.action_id in by_name
                    else target.proposed_in_turn
                ),
            )
            _retire_downgraded_copies(case, target, minted)
            # The persisted projection: True from the first registration on.
            case.progress.solution_accepted = True
            metadata.setdefault("milestones_completed", []).append("solution_accepted")
        # Create audit trail
        attempt = ActionAttempt(
            action_id=target.action_id,
            user_message=(carried.held_fix_message if by_carry else user_message)[
                :10000
            ],
            submitted_at=datetime.now(UTC),
            compliance_detected=True,
            compliance_confidence=1.0,  # LLM-detected = full confidence
        )
        case.action_attempts.append(attempt)
        logger.info(
            f"Stage-gate milestone(s) {completed_gates} set by LLM for case "
            f"{case.case_id} (action {target.action_id}, "
            f"type={target.action_type.value})"
        )

    # 3B: Mitigation-verified side effects (optional propose-close).
    #
    # Redesign R5: there is no post-mitigation path choice. After a
    # mitigation verifies, the case simply continues opportunistically.
    # The pre-mitigation evidence boundary is carried by
    # ``progress.mitigation.completed_at_turn`` (set in the apply-loop where
    # the record is materialized).
    if "mitigation_verified" in completed_gates or declared:
        # rca_infeasible advisory signal: propose closure, stating the
        # mitigation's record, rather than push RCA on a problem the LLM has
        # flagged as intractable. Reference: investigation-lifecycle-logic.md §2.4.
        rca_infeasible = case.problem_verification and getattr(
            case.problem_verification, "rca_infeasible", False
        )
        from faultmaven.core.investigation.terminal_transitions import (
            ClosureReadiness,
            closure_verdict,
            mitigation_closure_line,
        )

        # Don't clobber an in-flight disposition handshake, and never on a
        # terminal case (symmetric with _maybe_propose_deferred_close).
        #
        # Nor on a case whose cause is confirmed eliminated: closure readiness
        # reads SUGGEST_RESOLVE there, and every engine opener reads it before
        # choosing its target (#1885 review) — the deferred proposer pivots on
        # it, the LLM path pivots on it, and the confirm-time guard pivots a
        # pending close on it (INV-37). This one stands down instead of
        # pivoting: the resolve offer that case warrants is the resolution
        # backstop's (INV-43, step 4c), or the model's own RESOLVED, which
        # reads READY on the same bar. A mitigation close beside a confirmed
        # elimination would be offered on a premise the case contradicts.
        if (
            rca_infeasible
            and not metadata.get(HELD_RELIEF_AT_CLOSE_KEY)
            and case.offer_record.open is None
            and not awaiting_request_recheck(case)
            and not case.is_terminal
            and not problem_on_hold(case)
            and (verdict := closure_verdict(case)) != ClosureReadiness.SUGGEST_RESOLVE
        ):
            # The generic fallback is fine for the user-facing sentence but is
            # NOT a rationale: derive_closure_reason's guard requires a real one
            # (the label forecloses future work, so it must carry its own
            # justification). Keep them apart so the log cannot claim a reason
            # the guard will refuse.
            declared_rationale = getattr(
                case.problem_verification, "rca_infeasible_rationale", None
            )
            rationale = (
                declared_rationale
                or "root cause analysis is not feasible for this problem"
            )
            # The lead is the mitigation's record (#2100, C1), never a verdict
            # the record does not hold.
            closure_line = mitigation_closure_line(case)
            # Its decline binds nothing (the record's rules,
            # ``core/investigation/offers.py``), so the open is refused only
            # under a standing false-alarm decline, which an infeasible-RCA
            # mitigation cannot sit beside.
            record = open_disposition_offer(
                case, kind=OfferKind.CLOSE, basis=OfferBasis.RCA_INFEASIBLE
            )
            if record is not None:
                case.offer_record = record
                # Its prose is rendered after the cycle's record (#2636).
                record_decision(
                    metadata,
                    OfferCode.RCA_INFEASIBLE_CLOSE,
                    proposal_id=record.open.proposal_id,
                    rationale=rationale,
                    closure_line=closure_line,
                    verdict=verdict,
                )
                # The reason the open just derived, read rather than
                # re-derived: an rca_infeasible declaration beside a standing
                # working conclusion and a solution record derives
                # ``solution_deferred``, which no local mirror would.
                logger.info(
                    f"Proposed CLOSED transition for case {case.case_id} "
                    f"(proposal_id={record.open.proposal_id}, rca_infeasible=True; "
                    f"closure_reason derived as {record.open.closure_reason}, "
                    f"rationale_len={len(rationale)})"
                )

    metadata["compliance_detected"] = True
    metadata["progress_made"] = True


def _apply_stage_gate_signals(
    case: Case,
    m: Any,
    user_message: str,
    metadata: dict[str, Any],
    *,
    proposals: Sequence[Any] = (),
    held: Optional[Sequence[Any]] = None,
    fixes: Sequence[Any] = (),
) -> None:
    """Apply stage-gate compliance signals (Framework §4.1).

    Runs AFTER the solutions step of ``_apply_investigation_updates`` so the
    guards see ProposedActions created THIS turn: one response may carry
    SolutionToAdd + ``solution_accepted``, and evaluating these signals before the solutions step deterministically
    rejected that bundle (the guard read a pre-solutions snapshot) while
    telling the LLM to re-propose what it had just proposed.

    ``solution_accepted`` is decided once, by ``decide_fix_acceptance``, on a
    live turn and a hold turn alike (``proposals`` / ``held``, see there); on a
    replayed bundle that carried a decision (``CARRIED_FIX_KEY``) the same
    state rule registers the carried fix and nothing is decided again. A live
    decision that reads a fix this apply's M5 downgraded, or the licence for
    a superseded bearer (``_decision_reads_final_state``), is not decided
    here: it is decided once, after M5 judged the fix again, on the state the
    apply's recompute leaves (``decide_deferred_fix_acceptance``, #3039 R1). A
    re-assertion of the registered fix is absorbed silently — LLMs re-assert
    standing booleans, and rejecting the re-emission produced false "was not
    registered" feedback that invited a redundant re-proposal.

    Type-matched guards (INV-32, via ``_GATE_ACTION_TYPE``): a gate registers
    only against an action of ITS type — the old any-type check let
    ``solution_accepted`` pass against a lone pending DIAGNOSTIC and
    manufacture a permanent accepted-ladder latch, and let a mitigation
    report register against a 3C/3D-downgraded DIAGNOSTIC, defeating the
    downgrade contract (the gate prevents REGISTERING, not the action
    happening in the user's environment). Rejections surface via
    ``system_feedback``. When the mitigation ACCEPT signal is rejected,
    same-turn VERIFY is suppressed under the SAME notice — processing it
    would fire the ordering guard's "set BOTH in the same response" advice,
    directly contradicting the rejection it accompanies.

    The mitigation (#2100): the acceptances' side effects run first, so an
    accept and a verify in one response date the attempt the verdict reads;
    the verdict is derived (``_mitigation_verify_refusal``); the disposition
    is judged after it (``_register_disposition``).
    """
    p = case.progress

    def _has_pending(action_type: InvestigationActionType) -> bool:
        return any(
            a.state == "pending" and a.action_type == action_type
            for a in case.proposed_actions
        )

    # --- solution_accepted: one decision (#2105) -----------------------
    carried = metadata.get(CARRIED_FIX_KEY)
    copies = {entry[0] for entry in metadata.get(M5_DOWNGRADED_KEY) or ()}
    if carried is not None:
        solution_action = _register_carried_fix(case, carried, metadata, fixes)
    elif held is None and _decision_reads_final_state(
        case, m, proposals, fixes, copies
    ):
        metadata[DEFERRED_FIX_ACCEPTANCE_KEY] = (m, user_message)
        solution_action = None
    else:
        solution_action = decide_fix_acceptance(
            case,
            m,
            metadata,
            proposals=proposals,
            held=held,
            fixes=fixes,
            user_message=user_message,
        )

    # --- mitigation signals (redesign R2: materialize progress.mitigation;
    # the milestone NAMEs still enter milestones_completed for telemetry) ---
    stab_accepted_signal = bool(getattr(m, "mitigation_accepted", False))
    stab_verified_signal = bool(getattr(m, "mitigation_verified", False))
    disposition = getattr(m, "mitigation_disposition", None)
    # 3B fires on the turn that settles the mitigation, once (#2100).
    settled_before = mitigation_settled(case)

    if stab_accepted_signal and p.mitigation is not None and p.mitigation.accepted:
        # Already registered. Single-mitigation model (INV-24): a SECOND
        # workaround's execution cannot re-enter the gate ladder. Surface
        # that when a pending MITIGATION stands (the rendered
        # MILESTONE_TO_SET affordance is dead for it — a silent drop leaves
        # the LLM re-emitting forever); a bare re-emission with nothing
        # pending is absorbed silently.
        stab_accepted_signal = False
        if _has_pending(InvestigationActionType.MITIGATION):
            _add_system_feedback(
                metadata,
                "SYSTEM: 'mitigation_accepted' was not re-registered — the "
                "case's single mitigation record already registered "
                "acceptance (no mitigation re-entry, INV-24). Treat the "
                "executed workaround as part of the standing mitigation: "
                "record the post-mitigation re-check (rechecks) or the "
                "user's declaration (mitigation_disposition).",
            )
    elif stab_accepted_signal and not _has_pending(InvestigationActionType.MITIGATION):
        logger.warning(
            f"Rejected mitigation_accepted for case {case.case_id}: "
            f"no pending MITIGATION ProposedAction exists"
        )
        notice = (
            "SYSTEM: 'mitigation_accepted' was not registered — no "
            "MITIGATION proposal is currently pending. A mitigation "
            "registers only against a standing WORKAROUND proposal grounded "
            "in symptom evidence; file the symptom evidence and re-propose "
            "the workaround (SolutionToAdd, solution_type=WORKAROUND) "
            "before setting the milestone."
        )
        workaround = _downgraded_workaround(case)
        stamped_now = False
        if workaround is not None:
            # Local import: statement_revision imports this module.
            from .statement_revision import emission_turn

            stamped_now = workaround.reported_done_in_turn is None
            notice += recorded_change_clause(
                workaround.action_id,
                record_reported_change(workaround, emission_turn(case, metadata)),
            )
        fix = None if stamped_now else _downgraded_fix(case)
        # Which fix it names is decided after M5's judgment when a copy or a
        # deferred acceptance (a ref may register that very fix) can change it.
        deferred_clause = fix is not None and (
            fix.action_id in copies or DEFERRED_FIX_ACCEPTANCE_KEY in metadata
        )
        if fix is not None and not deferred_clause:
            notice += _downgraded_fix_clause(fix)
        head = notice
        stab_accepted_signal = False
        if (stab_verified_signal or disposition) and (
            p.mitigation is None or not p.mitigation.accepted
        ):
            # Same-turn verify presupposes the acceptance just rejected —
            # suppress it under the SAME notice rather than letting the
            # ordering guard below add contradictory retry advice.
            stab_verified_signal, disposition = False, None
            notice += (
                " The same applies to 'mitigation_verified' and "
                "'mitigation_disposition' emitted this turn — they presuppose "
                "the acceptance that was not registered."
            )
        _add_system_feedback(metadata, notice)
        if deferred_clause:
            # Its type is judged on the turn's final state (#3039 R1).
            metadata[DEFERRED_FIX_CLAUSE_KEY] = (head, notice[len(head) :], notice)

    if stab_accepted_signal:
        if p.mitigation is None:
            # proposed_at_turn = the turn the latest workaround
            # ProposedAction was proposed, else current_turn.
            proposed_turn = case.current_turn
            for action in reversed(case.proposed_actions):
                if action.action_type == InvestigationActionType.MITIGATION:
                    proposed_turn = action.proposed_in_turn
                    break
            p.mitigation = MitigationRecord(proposed_at_turn=proposed_turn)
        if not p.mitigation.accepted:
            p.mitigation.accepted = True
            metadata["milestones_completed"].append("mitigation_accepted")

    # --- side effects (Framework §4.1): mark the type-matched
    # ProposedAction accepted + ActionAttempt audit, before the verdict reads
    # the attempt they date (#2100) ------------------------------------
    accepted = {"mitigation_accepted"} & set(metadata["milestones_completed"])
    if solution_action is not None:
        accepted.add("solution_accepted")
    if accepted:
        _apply_stage_gate_side_effects(
            case,
            accepted,
            user_message,
            metadata,
            solution_action=solution_action,
            fix_reported_in=getattr(m, "accepted_fix_reported_in", None),
            carried=carried,
            minted=fixes,
        )

    # --- mitigation_verified: derived, never the model's label (#2100) --
    refusal: Optional[dict[str, Any]] = None
    settled: set[str] = set()
    if stab_verified_signal:
        # Ordering guard: verification presupposes acceptance. If accept
        # wasn't signalled (now or earlier), reject and surface via
        # system_feedback for retry, instead of crashing the turn on the
        # record validator.
        if p.mitigation is None or not p.mitigation.accepted:
            logger.warning(
                f"Rejected mitigation 'mitigation_verified' for case "
                f"{case.case_id}: prerequisite 'mitigation_accepted' is "
                f"not set (state-machine ordering)."
            )
            _add_system_feedback(
                metadata,
                "MILESTONE ORDER ERROR: You set mitigation_verified=True "
                "without first setting mitigation_accepted=True. "
                "Verification presupposes acceptance — set "
                "mitigation_accepted=True (based on the user's confirmation "
                "signals) before mitigation_verified=True. Set BOTH "
                "milestones in the same response if both happened this "
                "turn, OR set mitigation_accepted=True first and verify on "
                "a follow-up turn after the user confirms.",
            )
            metadata.setdefault("validation_repairs", []).append(
                "Rejected mitigation_verified "
                "(prerequisite mitigation_accepted not set)"
            )
        elif p.mitigation.disposition == PROCEED_UNMITIGATED:
            # The record's validator: a proceeded mitigation is never verified.
            record_decision(metadata, NoticeCode.MITIGATION_VERIFY_PROCEEDED)
        elif not p.mitigation.verified:
            refusal = _mitigation_verify_refusal(case)
            if refusal is None:
                # A staged verification is dated at its hold turn (#2537).
                # Local import: statement_revision imports this module.
                from .statement_revision import emission_turn

                p.mitigation.verified = True
                if p.mitigation.completed_at_turn is None:
                    p.mitigation.completed_at_turn = emission_turn(case, metadata)
                metadata["milestones_completed"].append("mitigation_verified")

    # --- the disposition (#2100): judged after the verdict ------------
    if disposition is not None and _register_disposition(case, disposition, metadata):
        settled.add("mitigation_disposed")
    if refusal is not None:
        # Worded from the record, after the disposition above (#2603): the way
        # to settle it only while the record carries no disposition, and no
        # re-check asked once it carries proceed_unmitigated.
        record_decision(metadata, NoticeCode.MITIGATION_VERIFY_REFUSED, **refusal)
    settled |= {"mitigation_verified"} & set(metadata["milestones_completed"])
    if settled:
        # 3B only on the turn that settles it: never a second close offer.
        _apply_stage_gate_side_effects(
            case,
            set() if settled_before else settled,
            user_message,
            metadata,
            declared=not settled_before
            and "mitigation_disposed" in settled
            and p.mitigation.disposition == DECLARED_STABLE,
        )

    if getattr(m, "relief", None) == "declined":
        _record_relief_decline(case, metadata, minted=proposals)


def _record_relief_decline(
    case: Case,
    metadata: dict[str, Any],
    *,
    minted: Sequence[Any],
) -> None:
    """The user's decline of relief, on the case's record (#3332), offered or
    not: its one writer. Every relief offer (``is_relief_offer``) that awaited
    an answer (``awaits_answer``) before this response is ``rejected``, never
    one the response minted. Not a milestone. On a revision hold it is held
    with its turn's bundle like every relief answer and applied here at the
    replay, or by ``apply_held_relief``, in bundle order (#3336); stamped
    with ``emission_turn``. Changes nothing, with one line, beside an
    acceptance in the same response that registers, or on an accepted
    mitigation."""
    # Local import: statement_revision imports this module.
    from .statement_revision import emission_turn

    p = case.progress
    accepted = p.mitigation is not None and p.mitigation.accepted
    turn = emission_turn(case, metadata)
    if "mitigation_accepted" in metadata["milestones_completed"]:
        why = "the same response accepts the mitigation (mitigation_accepted)"
    elif accepted:
        why = "the mitigation is accepted" + (
            " and settled"
            if p.mitigation.settled
            else "; to go on without it, set mitigation_disposition "
            "proceed_unmitigated"
        )
    else:
        p.relief_declined_in_turn = turn
        for action in case.proposed_actions:
            if (
                awaits_answer(action)
                and is_relief_offer(action)
                and not any(action is new for new in minted)
            ):
                action.state = "rejected"
                action.declined_in_turn = turn
        return
    _add_system_feedback(metadata, f"SYSTEM: relief declined was not recorded: {why}.")


#: The relief answers, in the order the gate decides them. While a revision is
#: open each is held in its turn's bundle, never applied on the hold turn
#: (#3336).
RELIEF_ANSWERS = (
    "mitigation_accepted",
    "mitigation_verified",
    "mitigation_disposition",
    "relief",
)

#: Set when the hold ends for a close: the REST close, or the menu close's
#: intent, whose offer opens on that turn after ``apply_held_relief``: 3B stands down.
HELD_RELIEF_AT_CLOSE_KEY = "held_relief_at_close"


def refuse_on_invalidated(case: Case, signals: Any, metadata: dict[str, Any]) -> Any:
    """``signals`` without a compliance signal on a problem found never present,
    whose verified mitigation would bar the very finding. The ref and the
    report turn go with the acceptance they qualify. A decline stands."""
    off = [n for n in ("solution_accepted", *RELIEF_ANSWERS[:3]) if getattr(signals, n)]
    if not off or case.progress.problem_status != ProblemStatus.INVALIDATED:
        return signals
    record_decision(metadata, NoticeCode.SIGNALS_ON_INVALIDATED_PROBLEM, signals=off)
    off = [*off, "accepted_action_ref", "accepted_fix_reported_in"]
    return signals.model_copy(update=dict.fromkeys(off))


def held_relief_names(milestones: Any) -> list[str]:
    """The relief answers a staged ``milestones`` dict holds, as the hold's
    notice and line name them, in ``RELIEF_ANSWERS`` order."""
    names = []
    for name in RELIEF_ANSWERS:
        value = (milestones or {}).get(name)
        if value not in (None, False):
            names.append(
                "relief declined"
                if name == "relief"
                else f"{name} {value}" if name == "mitigation_disposition" else name
            )
    return names


def _may_be_workaround(entry: Any) -> bool:
    """A staged solutions entry that is a WORKAROUND, or whose type cannot be
    read."""
    try:
        return SolutionType(entry.get("solution_type")) == SolutionType.WORKAROUND
    except (AttributeError, ValueError):
        return True


def discards_mitigation(
    milestones: Any, discarded: Sequence[Any], turn: int, metadata: dict[str, Any]
) -> bool:
    """Whether a bundle's mitigation answers are discarded, one line naming
    those ``milestones`` holds: a ``discarded`` bundle at or before it holds a
    WORKAROUND, or an entry of unreadable type, they may name. Never a decline."""
    if not any(
        _may_be_workaround(entry)
        for held in discarded
        for entry in held.updates.get("solutions_to_add") or ()
    ):
        return False
    dropped = held_relief_names({**(milestones or {}), "relief": None})
    if dropped:
        _add_system_feedback(
            metadata,
            f"SYSTEM: {', '.join(dropped)} from turn {turn} not recorded: held "
            "with a workaround that was discarded with the revision. Send it "
            "again if it still holds.",
        )
    return True


def apply_held_relief(
    case: Case,
    bundle: Any,
    metadata: dict[str, Any],
    *,
    discarded: Sequence[Any],
    closing: bool = False,
) -> None:
    """A held bundle no replay applies (#3336): its relief answers alone run
    through the gate, read from the raw bundle, at the bundle's turn, against
    the live record, with no proposals. ``discarded``: the discarded bundles up
    to and including this one (``discards_mitigation``). ``closing``: the hold
    ends for a close (``HELD_RELIEF_AT_CLOSE_KEY``). An answer the schema
    refuses is lost alone, in a repair line. The notices and decision codes
    join ``metadata``'s."""
    # Local imports: statement_revision imports this module; schemas is heavy.
    from faultmaven.core.investigation.schemas import MilestoneUpdates

    from .statement_revision import REPLAY_TURN_KEY

    raw = bundle.updates.get("milestones") or {}
    answers, lost = {}, []
    for name in RELIEF_ANSWERS:
        try:
            one = MilestoneUpdates.model_validate({name: raw.get(name)})
        except ValueError:  # pydantic's ValidationError
            lost.append(name)
            continue
        if getattr(one, name) not in (None, False):
            answers[name] = raw[name]
    if lost:
        metadata.setdefault("validation_repairs", []).append(
            f"Held {', '.join(lost)} from turn {bundle.turn} could not be read"
        )
    if discards_mitigation(answers, discarded, bundle.turn, metadata):
        answers = {"relief": answers["relief"]} if "relief" in answers else {}
    if not answers:
        return
    own: dict[str, Any] = {
        "milestones_completed": [],
        REPLAY_TURN_KEY: bundle.turn,
        HELD_RELIEF_AT_CLOSE_KEY: closing,
    }
    signals = refuse_on_invalidated(case, MilestoneUpdates.model_validate(answers), own)
    _apply_stage_gate_signals(case, signals, "", own)
    merge_system_notices(metadata, own)
    for entry in own.get(DECISIONS_KEY) or []:
        entry[REPLAYED_DECISION] = True
    merge_decisions(metadata, own)


def apply_held_relief_all(
    case: Case, pending: Any, metadata: dict[str, Any], *, closing: bool = False
) -> None:
    """``apply_held_relief`` over every bundle of a revision that ends without
    a replay, in order: each one is discarded."""
    staged = pending.staged if pending is not None else []
    for i, bundle in enumerate(staged):
        apply_held_relief(
            case, bundle, metadata, discarded=staged[: i + 1], closing=closing
        )


def _mitigation_verify_refusal(case: Case) -> Optional[dict[str, Any]]:
    """Why ``mitigation_verified`` does not register, as the params of its code,
    or None (``mitigation_refusal_reason`` decides which; the line is rendered
    after the cycle's record, ``narration.notices``). An attempt with no turn
    can never be re-checked; without a verified problem nothing binds; under a
    pending revision the statement awaits its confirmation. With no bound
    relief the line names the rows that showed the problem, which a re-check
    could name, and the attempt's turn and the turn the problem was seen
    present, read from the record (these, as read here, when no outcome can
    be)."""
    from faultmaven.core.investigation.cause_assurance import (
        mitigation_attempt_turn,
        mitigation_refusal_reason,
        mitigation_relief,
        subject_index,
    )

    @cache
    def read():
        subjects = subject_index(case)
        return subjects, mitigation_relief(case, subjects)

    reason = mitigation_refusal_reason(case, lambda: read()[1])
    if reason is None:
        return None
    rows: list[str] = []
    turn = present = None
    if reason == MitigationRefusalReason.NO_BOUND_RELIEF:
        turn = mitigation_attempt_turn(case)
        subjects, (_relief, present) = read()
        problem, _cause = subjects.bindable_rows()
        rows = [e.evidence_id for e in problem[:5]]
    return {
        "reason": reason,
        "problem_row_ids": rows,
        "attempt_turn": turn,
        "present_turn": present,
    }


def _register_disposition(case: Case, value: str, metadata: dict[str, Any]) -> bool:
    """Record the mitigation's disposition, once (#2100, D3.3/D3.4): the
    user's declaration or the stall's choice, never read as verified. Refused,
    with one line, without an accepted mitigation, against a different one
    already recorded, and ``proceed_unmitigated`` against a verified one; a
    restatement is absorbed. ``declared_stable`` also stamps
    ``completed_at_turn``: it says the symptom is relieved. On a record
    already settled (``MitigationRecord.settled``, read before the write:
    verified) it is recorded beside the verdict, silently: it settles
    nothing, so it adds no ``mitigation_disposed``. Returns whether it
    settled the mitigation."""
    from .statement_revision import emission_turn

    record = case.progress.mitigation
    refused = None
    if record is None or not record.accepted:
        refused = "not_accepted"
    elif record.disposition is not None:
        if record.disposition == value:
            return False
        refused = "carries"
    elif value == PROCEED_UNMITIGATED and record.verified:
        refused = "verified"
    if refused is not None:
        record_decision(
            metadata,
            NoticeCode.MITIGATION_DISPOSITION_REFUSED,
            value=value,
            why=refused,
            carried=record.disposition if record is not None else None,
        )
        return False
    turn = emission_turn(case, metadata)
    settles = not record.settled
    record.disposition, record.disposition_at_turn = value, turn
    # Read by the verify refusal's line when no outcome can be (#2636).
    record_decision(metadata, NoticeCode.MITIGATION_DISPOSED, value=value)
    if value == DECLARED_STABLE and record.completed_at_turn is None:
        record.completed_at_turn = turn
    if settles:
        metadata["milestones_completed"].append("mitigation_disposed")
    return settles


#: The two closes a user can decline from the engine and still want later, by
#: the side ``transitions.declined_close_reask`` names: (label, payload, body).
_DECLINED_CLOSE_CARDS = {
    "false_alarm": (
        "Close as false alarm",
        "Close this case as a false alarm.",
        "Close the case on the finding that the reported problem was not "
        "present. You confirm on the next step; closing is irreversible.",
    ),
    "deferred": (
        "Close with the solution documented",
        "Close this case with the solution documented for my team to follow up.",
        "Close the case with the root cause and the fix documented for the "
        "out-of-band change. You confirm on the next step; closing is "
        "irreversible.",
    ),
}


def declined_close_card(side: str) -> dict:
    """The one card that keeps a declined close one step away (#1889).

    A close the user declined is not asked again, by the engine or the model,
    until its premise moves. A user who later does want it still needs a
    deterministic path on every client: the status menu is that path on the
    dashboard and the extension, but Slack renders only the server's
    suggestions. So the turn that refuses a re-proposal (and the bare reply to
    the decline itself) carries this card: the same ``status_transition``
    intent the status menu sends, executed by ``_close_on_explicit_intent``,
    with the usual confirm pair after it.

    It names a STATE, not an offer: no open offer stands behind it and it
    carries no ``proposal_id`` (``offer_intent_fields`` is not called;
    the #1812 census of confirmation builders does not include it). It is
    APPENDED to the turn's follow-ups, never substituted for them: a refusal
    that replaced the model's suggestions with a single close button would be
    the re-ask in disguise.
    """
    label, payload, body = _DECLINED_CLOSE_CARDS[side]
    return {
        "label": label,
        "action_type": "DECIDE",
        "payload": payload,
        "body": body,
        "intent": {"type": "status_transition", "to_state": "closed"},
    }
