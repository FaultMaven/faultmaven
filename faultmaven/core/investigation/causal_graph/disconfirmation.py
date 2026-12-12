from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import uuid4

from faultmaven.core.investigation.cause_assurance import (
    ENGINE_EVIDENCE_AUTHOR,
    FIX_FAILED,
    FIX_SUCCEEDED,
    SUBJECT_PROBLEM,
    FixWindow,
    _dated_fixes,
    _is_remediation,
    _with_deepened_from,
    carried_fix_windows,
    counterfactual_link_decisive,
    fix_application_turn,
    latest_decided_fix_window,
    stance_declared_confident,
    subject_index,
)
from faultmaven.core.investigation.cause_assurance import (
    ENGINE_RCC_AUTHOR as _ENGINE_RCC_AUTHOR,
)
from faultmaven.core.investigation.cause_assurance import (
    evidence_category_map as _evidence_category_map,
)
from faultmaven.core.investigation.hypothesis_manager import HypothesisManager
from faultmaven.core.investigation.lifecycle_metrics import (
    llm_rcc_retracted_disconfirmed_total,
    m6_demotion_refused_total,
    m6_record_disconfirmation_total,
)
from faultmaven.modules.case.contracts import (
    CausalNode,
    CauseState,
    Demotion,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
    HypothesisState,
    InvestigationActionType,
    NodeEvidenceLink,
    NodeState,
    RootCauseConclusion,
)

from .projection import standing_hypotheses
from .queries import _state, chain_evidence_links, is_chain_root_validated
from .rcc import (
    _hypothesis_disconfirmed,
    _representative_cause_hypothesis,
    cause_evidence_tally,
)

if TYPE_CHECKING:
    from faultmaven.modules.case.contracts import Case, Hypothesis

logger = logging.getLogger(__name__)

_DISCONFIRMATION_REASON = (
    "counterfactual disconfirmation: the cause was addressed or confirmed "
    "correct yet the problem persisted"
)


def _node_has_counterfactual_refute(
    node: CausalNode, cat_by_id: dict[str, EvidenceCategory | None]
) -> bool:
    """Does the node carry a DECISIVE REFUTES link backed by
    ``CAUSAL_ABSENCE_EVIDENCE`` — a counterfactual disconfirmation (the §7.2
    strongest grade)? Same confidence bar as the tally
    (``counterfactual_link_decisive``): a self-hedged counterfactual neither
    triggers the M6 node-side demotion here nor — via the idempotence check in
    ``_attach_engine_refutation`` — suppresses the engine from attaching its
    own decisive refutation when M6 does fire."""
    return any(
        link.stance == EvidenceStance.REFUTES
        and cat_by_id.get(link.evidence_id) == EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
        and counterfactual_link_decisive(link)
        for link in node.evidence_links
    )


@dataclass(frozen=True)
class _M6Trigger:
    """A fired M6 trigger: the disconfirmed hypothesis, the refutation reason,
    the disconfirmation ``kind``, and — for ``"record"`` — the failed fix
    window that established it."""

    hyp: Hypothesis
    reason: str
    kind: str
    window: FixWindow | None = None


def _disconfirmed_cause_trigger(case: Case, *, node_side: bool) -> _M6Trigger | None:
    """Shared M6 trigger for both demote paths. Returns the trigger (see
    ``_M6Trigger``) when a grounded (``cause_state=IDENTIFIED``) case's representative
    cause is disconfirmed, else None. Disconfirmation is the hypothesis being
    REFUTED or refuted by the evidence on it and its chain
    (``cause_refuted_by_evidence``); and — only when ``node_side``
    (the chain-mode case the prompt mandates) — its ROOT node carrying a
    counterfactual (CAUSAL_ABSENCE) refutation, or the case record
    establishing a failed fix of it, even when the flat hypothesis was
    untouched.

    ``node_side`` is FALSE for the flat path so its behavior is exactly as
    before: a persisted root (reloaded regardless of the flag, e.g. after the
    flag is flipped off) with a counterfactual refute must NOT demote a healthy
    flat hypothesis — node-derived disconfirmation is a chain-mode concept.

    **``kind`` distinguishes the materially different claims that share this
    trigger (#987):**

    - ``"evidence"`` — the hypothesis is REFUTED, or confident refuting rows on
      it and its chain outnumber the supporting ones (``cause_evidence_tally``;
      engine rows excluded). This asserts nothing about any fix; it is grounded
      in the rows themselves and needs no external precondition.
    - ``"counterfactual"`` — the FAILED-FIX claim: the root carries a
      counterfactual (CAUSAL_ABSENCE) refutation, i.e. "the cause was addressed
      yet the problem persisted". That claim is about events outside the graph,
      so it is the one M6 must ESTABLISH rather than infer.

    - ``"record"`` — the same FAILED-FIX claim, read from the case record
      rather than from a link (#1927): the latest fix window FAILED
      (``cause_assurance.carried_fix_windows``), for a fix of this cause
      (``failed_fix_of``). The ingest gate leaves the engine as the
      only author of a node-side counterfactual refute, so ``"counterfactual"``
      is the LATCH of a disconfirmation M6 already recorded; without this arm
      a fix that removed the cause but not the problem demoted nothing unless
      the model refuted the cause itself.

    Conflating them is what made the first #987 fix over-broad: gating the whole
    trigger on fix-application evidence silently blocked ordinary evidence-based
    disconfirmation, leaving a net-refuted cause standing as IDENTIFIED with its
    conclusion intact. When BOTH hold, ``"evidence"`` wins — it is the live,
    unconditional path, and it lets the engine record what it can actually
    substantiate instead of the stronger failed-fix story."""
    p = case.progress
    if p.cause_state != CauseState.IDENTIFIED:
        return None
    hyp = _representative_cause_hypothesis(case)
    if hyp is None:
        return None
    root = case.causal_nodes.get(hyp.root_node_id) if hyp.root_node_id else None
    reason = (hyp.refutation_reason or _DISCONFIRMATION_REASON)[:200]
    if _hypothesis_disconfirmed(case, hyp):
        return _M6Trigger(hyp, reason, "evidence")
    if not node_side or root is None:
        return None
    if _node_has_counterfactual_refute(root, _evidence_category_map(case)):
        return _M6Trigger(hyp, reason, "counterfactual")
    window = failed_fix_of(case, hyp)
    if window is not None:
        return _M6Trigger(hyp, reason, "record", window)
    return None


def any_chain_root_inconclusive(case: Case) -> bool:
    """Does some STANDING hypothesis's chain ROOT node read INCONCLUSIVE — i.e.
    a cause we have gathered bearing-but-indecisive evidence on (neither validated
    nor refuted)? Such a root is a live CANDIDATE, not nothing. Used by the
    cause_state soft floor: a once-grounded root that loses validation to an
    evidence tie (INCONCLUSIVE, NOT counterfactually REFUTED) holds the case at
    CANDIDATES rather than flapping down to UNKNOWN (finding-5 / NO-COLLAPSE). A
    truly REFUTED root is excluded here, so a real M6 disconfirmation still drops
    the case fully. (Also captures a never-yet-grounded root that has bearing-but-
    indecisive evidence — that too is a live candidate, so CANDIDATES over UNKNOWN
    is the honest read.)"""
    return any(
        h.root_node_id
        and _state(h.root_node_id, case.causal_nodes) == NodeState.INCONCLUSIVE
        for h in standing_hypotheses(case)
    )


def _node_has_engine_counterfactual_refute(node: CausalNode, case: Case) -> bool:
    """Does the node already carry the ENGINE's own M6 refutation — a REFUTES
    link backed by an engine-authored ``CAUSAL_ABSENCE_EVIDENCE`` row?"""
    engine_absence_ids = {
        e.evidence_id
        for e in case.evidence
        if getattr(e, "category", None) == EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
        and getattr(e, "collected_by", None) == ENGINE_EVIDENCE_AUTHOR
    }
    return any(
        link.stance == EvidenceStance.REFUTES and link.evidence_id in engine_absence_ids
        for link in node.evidence_links
    )


def failed_fix_of(case: Case, hyp: Hypothesis) -> FixWindow | None:
    """The latest fix window when it records a failed fix of this identified
    cause, else None — M6's ``"record"`` trigger (#1927), and the one disproof
    a refutation may stand on without a linked row (#1911): the treatment
    prompt records no evidence row for a failed fix.

    All of: the hypothesis is still standing and its root VALIDATED, not as a
    rung (the cause the case identifies, not the representative proxy's
    guess, #2060); the latest fix
    window with a verdict FAILED by persistence (``FixWindow.disconfirms_cause``:
    the cause observed removed after the fix, then the problem observed
    persisting, with no problem-gone row in between — a newer fix still waiting
    on its first observation does not erase that); the fix ran at/after the
    hypothesis existed (a fix can only have addressed a cause that existed when
    it ran); and the fix was a fix OF this cause — one of the window's cause
    rows names a row supporting this root's cause, or confirms the window through
    its cited basis (#1906 D1, #2557, ``SubjectIndex.addresses``; the rows'
    wording decides nothing). The
    window's outcome is shared with
    the readiness gate, which also stops reading a RELAPSED fix as a
    resolution; M6 does not demote on one, because the problem seen gone after
    the cause went is the counterfactual holding (#2039). The attribution is
    M6's own, because a failed fix of another candidate disconfirms that
    candidate, not this one. The persistence row is bound too: it names a row that showed the problem,
    so a probe's own failure is not "the problem is back" (#2039). A pair
    carried from the record attributes only through its own cause row while
    that row is in the window (``FixWindow.carried_pair_rows``, #3046 S3a-2).
    Otherwise the pair is this cause's own (#2586): read over the window's
    rows that address it (``FixWindow.pair_through``), or, failing that, over
    the fresh window's (an interception cuts the carried span), so a re-check
    of another root never fails it, and an old pair never hides a later
    failure of it. The window returned carries the pair that attributed, and
    its cause row (``pair_cause_row_id``)."""
    root = case.causal_nodes.get(hyp.root_node_id) if hyp.root_node_id else None
    if (
        root is None
        or hyp.state.is_terminal
        or not is_chain_root_validated(hyp, case.causal_nodes)
    ):
        return None
    window = latest_decided_fix_window(case)
    if window is None or (window.m6_pair is None and window.fresh_pair is None):
        return None
    if (getattr(hyp, "generated_at_turn", 0) or 0) > _registration_turn(case, window):
        return None
    subjects = subject_index(case)

    def of_this_cause(rows, read: FixWindow) -> bool:
        return any(
            subjects.addresses(row, {root.node_id}, windows=True)
            or (
                row in read.confirmed_cause_rows
                and subjects.addresses(row, {root.node_id}, window=read)
            )
            for row in rows
        )

    if of_this_cause(window.carried_pair_rows(), window):
        return window
    for read in [window] if window.fresh is None else [window, window.fresh]:
        mine = [row for row in read.cause_rows if of_this_cause((row,), read)]
        pair = read.pair_through(subjects.observed(row) for row in mine)
        if pair is not None:
            at = [r for r in mine if subjects.observed(r) == pair[0]]
            row = next(
                (r for r in at if r.evidence_id == read.pair_cause_row_id), at[0]
            )
            return replace(
                read,
                disconfirmation=pair,
                pair_carried=False,
                pair_cause_row_id=row.evidence_id,
            )
    return None


def record_demotion(case: Case, hyp: Hypothesis, window: FixWindow) -> None:
    """Record on the outcome record that ``hyp`` fell to the failed fix
    ``failed_fix_of`` attributed to it (#2586): the attempt, the pair's cause
    row and the problem-bound row seen present at its persistence turn. Once
    per hypothesis and attempt, and final. From M6, the model's refutation
    and the user's, each standing on the failed fix. With no record, nothing
    is recorded."""
    outcome = case.progress.outcome
    if outcome is None:
        logger.info(
            "Case %s: the demotion of %s is not recorded: no outcome record",
            case.case_id,
            hyp.hypothesis_id,
        )
        return
    # The attempt that targeted this cause or one deepened into it; an
    # unkinded one targets none, so the turn's first stands for it.
    tried = [
        a
        for a in _dated_fixes(case)
        if _is_remediation(a) and a.accepted_in_turn == window.fix_turn
    ]
    lineage = _with_deepened_from(case, {hyp.root_node_id})
    action_id = next(
        (a.action_id for a in tried if lineage & set(a.target_ids or ())),
        next((a.action_id for a in tried if a.fix_kind is None), None),
    )
    if any(
        (d.hypothesis_id, d.action_id) == (hyp.hypothesis_id, action_id)
        for d in outcome.demotions
    ):
        return
    subjects = subject_index(case)
    problem_turn = window.m6_pair[1]
    demotion = Demotion(
        hypothesis_id=hyp.hypothesis_id,
        action_id=action_id,
        root_id=hyp.root_node_id or "",
        fix_turn=window.fix_turn,
        cause_row_id=window.pair_cause_row_id,
        problem_row_id=next(
            (
                e.evidence_id
                for e in subjects.rows.values()
                if e.category == EvidenceCategory.SYMPTOM_EVIDENCE
                and subjects.observed(e) == problem_turn
                and subjects.subject(e, windows=True) == SUBJECT_PROBLEM
            ),
            None,
        ),
        turn=case.current_turn,
    )
    case.progress.outcome = outcome.model_copy(
        update={"demotions": [*outcome.demotions, demotion]}
    )


def _registration_turn(case: Case, window: FixWindow) -> int:
    """The turn the window's fix registered in: its ``registered_in_turn`` when
    the fix is dated to the user's earlier report (#2427), else its execution
    turn. A cause re-asserted on a new hypothesis in the registration turn, as
    the failed-fix notice asks, is still one that fix addressed."""
    return max(
        (
            getattr(a, "registered_in_turn", None) or window.fix_turn
            for a in getattr(case, "proposed_actions", None) or []
            if getattr(a, "state", None) == "accepted"
            and getattr(a, "accepted_in_turn", None) == window.fix_turn
        ),
        default=window.fix_turn,
    )


def refuting_evidence_on_record(case: Case, hyp: Hypothesis) -> list[str]:
    """The evidence rows on record that refute ``hyp``, in link order (#1911).

    A row counts when it exists on the case and is linked with stance REFUTES,
    at a declared confidence that is not a self-hedge
    (``stance_declared_confident``), to the hypothesis itself or to a node of
    its chain (its root, or a rung on its path to the problem: refuting any
    rung breaks the chain, methodology S1). Never the PROBLEM node D, which
    ends every path: a REFUTES link there would back the refutation of every
    chained hypothesis at once. Every row is submitted data or the engine's
    own failed-fix row (#1930), so a ground found here is data, never an
    argument."""
    on_record = {e.evidence_id for e in case.evidence}
    found: list[str] = []
    for link in chain_evidence_links(case, hyp):
        if (
            link.stance == EvidenceStance.REFUTES
            and link.evidence_id in on_record
            and stance_declared_confident(link)
            and link.evidence_id not in found
        ):
            found.append(link.evidence_id)
    return found


def _evidence_disconfirmation_provenance(case: Case, hyp: Hypothesis) -> str:
    """Provenance for an EVIDENCE-based M6 demotion (#987).

    The honest record when the cause fell to its own evidence rather than to a
    failed fix: what the engine derived, and the tally it derived it from — the
    one M6's evidence arm reads (``cause_evidence_tally``). It deliberately
    makes NO claim about a fix having been applied — that is the
    counterfactual arm's claim, and asserting it here unestablished is exactly
    the fabrication this campaign removed.
    """
    refuting, supporting = cause_evidence_tally(case, hyp)
    if getattr(hyp, "state", None) == HypothesisState.REFUTED:
        detail = (
            f"the hypothesis was refuted "
            f"({hyp.refutation_reason or 'no reason recorded'})"
        )
    else:
        detail = (
            f"the evidence on it and its chain net-refutes it "
            f"({refuting} confident refuting vs {supporting} supporting)"
        )
    return f"the identified cause no longer stands — {detail}"[:400]


def _has_undatable_solution_acceptance(case: Case) -> bool:
    """An accepted SOLUTION carrying NO ``accepted_in_turn`` — a fix the case
    records as executed but cannot date (#987).

    Only reachable on acceptances stamped before ``accepted_in_turn`` existed,
    so this is a TRANSITION signal that drains as in-flight cases close, not a
    steady-state one. It exists purely so the refusal metric can separate "a
    fix ran, we just can't date it" from "nothing was ever tried" — the former
    is a real (bounded) suppression of legitimate failed-fix demotions and
    should be visible as such.
    """
    return any(
        getattr(a, "state", None) == "accepted"
        and getattr(
            getattr(a, "action_type", None), "value", getattr(a, "action_type", None)
        )
        == InvestigationActionType.SOLUTION.value
        and getattr(a, "accepted_in_turn", None) is None
        for a in (getattr(case, "proposed_actions", None) or [])
    )


def m6_disconfirmation_basis(
    case: Case, *, count: bool = True
) -> tuple[int, str] | None:
    """M6's ESTABLISHED preconditions, or ``None`` (metered by refusal reason).

    Returns ``(fix_turn, provenance)`` when the latest fix window with a
    verdict is FAILED (``cause_assurance.carried_fix_windows``): a RECORDED fix
    application, the cause observed removed after it, and the problem then observed persisting with
    no problem-gone row in between. Otherwise the refusal is metered:
    ``no_fix_applied`` / ``undatable_acceptance`` (no dated fix),
    ``resolution_confirmed`` (the window SUCCEEDED), ``no_cause_removal`` (no
    cause re-check after the fix — "I ran it, still failing" may be an
    implementation error, which disconfirms nothing), ``no_persistence``,
    ``relapse`` (the problem seen gone after the fix, then seen again: the
    counterfactual held, and the return disproves nothing about the cause),
    ``no_own_cause_removal`` (FAILED with neither a relief nor a pair: the
    problem seen again before the fix's own cause was seen removed, #2586),
    ``pair_row_left`` (no relief, and a carried pair whose cause row has left
    the window).

    The window is the ONE answer to "did the latest fix work?" (#1927): the
    readiness gate's legs exclude what a failed window holds, so M6 demotes
    exactly when the gate stops reading the fix as a resolution. A cause row
    is half of the disconfirmation, never a contradiction of it: since #1906
    it records only the cause observed removed, and the cause gone with the
    problem still present IS the counterfactual.

    Why this gate exists (#987): M6 previously fired on the mere presence of a
    counterfactual refute and then MINTED a row asserting "the cause was
    addressed or confirmed correct, yet the problem persisted" — a fact it had
    never checked. In the incident it was false: the fix had SUCCEEDED, the LLM
    had mis-linked its own success-confirmation row as a REFUTES, and M6
    laundered that into a fabricated observation which refuted the true root at
    belief 0 and retracted a correct conclusion.

    The rule, stated once: **constructive transitions may be derived from
    confirmation plus evidence with recorded provenance; DESTRUCTIVE
    transitions require established preconditions.** M6 is destructive, so it
    establishes. The category gate at ingest closes the specific #987 route;
    this closes the mechanism, which stays reachable from any future path that
    can put a refutation on a cause.

    **SCOPE — the counterfactual (failed-fix) arm ONLY.** This is a precondition
    for the CLAIM "a fix was applied and the problem persisted", which is about
    events outside the graph. It is NOT a precondition for demotion in general:
    an EVIDENCE-based disconfirmation (the hypothesis REFUTED, or refuted by
    the evidence on its chain) is grounded in the graph and demotes
    unconditionally — see
    ``_disconfirmed_cause_trigger``'s ``kind``. Gating both on fix-application
    evidence was the over-broad first cut of this fix, and it left a net-refuted
    cause standing as IDENTIFIED with its conclusion intact.

    Refusing the counterfactual arm does NOT leave a disproven cause standing:
    the hypothesis keeps whatever state the model gave it, a REFUTED hypothesis
    stops being STANDING (so ``any_chain_root_validated`` no longer grounds
    ``cause_state``), and ``retract_disconfirmed_rcc`` still clears a conclusion
    naming it. What is withheld is only the DURABLE engine refutation.
    """
    window = latest_decided_fix_window(case)
    refusal = _fix_failure_refusal(case, window)
    if refusal is not None:
        if count:  # once per turn: the final recompute passes False (#2636)
            m6_demotion_refused_total.labels(reason=refusal).inc()
        return None
    return window.fix_turn, _failed_fix_provenance(window)


def _fix_failure_refusal(case: Case, decided: FixWindow | None) -> str | None:
    """Why the case does not establish a failed fix, or None when it does: the
    latest window with a verdict (``latest_decided_fix_window``) FAILED by
    persistence. A newer window still waiting on its first observation does
    not erase it. A relapse — the problem seen gone after the fix, then seen
    again — establishes no disconfirmation (``FixWindow.disconfirms_cause``),
    nor does a failure with no pair (``no_own_cause_removal``), or with a
    carried pair whose cause row has left the window (``pair_row_left``,
    #2586).
    A relapsed window 0 on a case with an undatable acceptance keeps that
    label, so the transition series stays visible (#2501). A case whose
    every dated fix was an interception is ``interception``: none opens a
    window, so nothing disconfirms the cause (#2036 D2.3); one with an
    undatable acceptance keeps that label."""
    if decided is not None and decided.state == FIX_FAILED:
        if decided.disconfirms_cause:
            return None
        if decided.fix_turn is None and _has_undatable_solution_acceptance(case):
            return "undatable_acceptance"
        if decided.relief_turn is not None:
            return "relapse"
        return "pair_row_left" if decided.disconfirmation else "no_own_cause_removal"
    latest = carried_fix_windows(case)[-1]
    if (
        latest.fix_turn is None
        and fix_application_turn(case) is not None
        and not _has_undatable_solution_acceptance(case)
    ):
        return "interception"
    if latest.fix_turn is None:
        # Two different worlds, separately labeled: nothing was ever tried, vs
        # a fix WAS executed but carries no execution turn — an acceptance
        # stamped before ``accepted_in_turn`` existed. Both refuse (an undatable
        # precondition establishes nothing about "after the fix"), but only the
        # second is a TRANSITION artifact that drains as in-flight cases close.
        # Folding them into one series would teach operators to read a real
        # suppression window as the benign "nothing was tried" baseline.
        return (
            "undatable_acceptance"
            if _has_undatable_solution_acceptance(case)
            else "no_fix_applied"
        )
    if latest.state == FIX_SUCCEEDED:
        return "resolution_confirmed"
    if not latest.cause_rows:
        return "no_cause_removal"
    return "no_persistence"


def _failed_fix_provenance(window: FixWindow) -> str:
    """The engine row's provenance for a fix window that disconfirms the cause:
    the pair of observations it read (``FixWindow.m6_pair``)."""
    cause_turn, persistence_turn = window.m6_pair
    return (
        f"a fix recorded as EXECUTED at turn {window.fix_turn} did not hold — "
        f"the cause was observed removed at turn {cause_turn}, and symptom "
        f"evidence at turn {persistence_turn} observes the problem still "
        f"present after that, with the problem not observed gone in between"
    )


def _attach_engine_refutation(
    case: Case, node_id: str, reason: str, provenance: str
) -> None:
    """Attach a DURABLE engine-authored REFUTES link (+ backing row) to
    ``node_id`` — the Option-(c) mechanism that makes M6 evidence-driven.
    Without a persisted refuting fact, ``derive_node_states`` would re-validate
    the root next turn from the stale supporting evidence and resurrect the
    disconfirmed cause (the turn-28 bug).

    Idempotent on the ENGINE's own refutation specifically: skips only when
    the node already carries an ENGINE-authored CAUSAL_ABSENCE refute. An
    LLM-recorded decisive refute on the node deliberately does NOT suppress
    the mint — the engine row is the durable failed-fix MARKER the
    disconfirmation window keys on (``cause_assurance``: authorship-keyed so
    pruning cannot collapse it), so "M6 mints exactly one engine row per
    disconfirmation" must hold even when the model already recorded the
    failure itself (reviewed: suppressing it left the window at -1 and let a
    stale premature 'stable' row re-qualify as the resolution confirmation).

    The row records an ENGINE INFERENCE WITH PROVENANCE, never an observation
    (#987). It is engine-authored (``collected_by=ENGINE_EVIDENCE_AUTHOR`` —
    the marker every reader already keys on, and the reason
    ``cause_elimination_rows`` excludes it from ever reading as a
    confirmation), and its text now states what the engine DERIVED and the
    case records it derived it FROM — supplied by ``m6_disconfirmation_basis``,
    which is the only caller and which fires only on ESTABLISHED preconditions.
    It previously asserted a first-person observation ("the cause was addressed
    ... yet the problem persisted") that no one had checked; that sentence was
    false in the #987 incident and is what made a fabrication durable.

    Residual, stated: the row still lives in the evidence table under
    ``CAUSAL_ABSENCE_EVIDENCE`` because the whole disconfirmation-window
    machinery (``_engine_absence_row_ids``, ``latest_disconfirmation_turn``,
    ``_disconfirmation_row_ids``) is keyed on that category × engine
    authorship. Its authorship already excludes it from every observation
    reader; giving engine inferences their own category is a larger,
    separately-reviewable change.
    """
    node = case.causal_nodes.get(node_id)
    if node is None or _node_has_engine_counterfactual_refute(node, case):
        return
    ev_id = f"ev_{uuid4().hex[:12]}"
    case.evidence.append(
        Evidence(
            evidence_id=ev_id,
            summary=f"Engine inference (M6), not an observation: {provenance}."[:500],
            primary_purpose="engine inference: failed-treatment disconfirmation",
            category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
            # An engine-derived fact: nothing was submitted, so there is no file.
            # ENGINE_INFERENCE is the one source type the evidence_source_invariant
            # CHECK admits without one; collected_by marks the author.
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            collected_by=ENGINE_EVIDENCE_AUTHOR,
            collected_at_turn=case.current_turn,
            collected_at=datetime.now(timezone.utc),
        )
    )
    node.evidence_links.append(
        NodeEvidenceLink(
            evidence_id=ev_id,
            stance=EvidenceStance.REFUTES,
            reasoning=reason,
            linked_at_turn=case.current_turn,
        )
    )


def demote_disconfirmed_cause_via_evidence(case: Case, *, count: bool = True) -> bool:
    """M6 (Option c): on counterfactual disconfirmation of the grounded cause,
    refute the flat hypothesis AND attach a DURABLE engine refutation to its
    root, then retract the conclusion. Rather than imperatively flipping
    ``node_state``, the root's refutation is recorded as EVIDENCE so the
    subsequent
    ``derive_node_states`` — this turn and every later turn — keeps the root
    REFUTED instead of re-validating it from the now-stale supporting evidence.

    Shares the M6 trigger with the flat path (``_disconfirmed_cause_trigger``),
    which ALSO fires when the disconfirmation lands on the root NODE rather than
    the flat hypothesis — so the conclusion is retracted even when only the node
    was refuted, closing the truth-split where ``cause_state`` drops but a stale
    ``RootCauseConclusion`` lingers. Returns True if it acted.

    Each disconfirmation KIND records only what the engine can substantiate
    (#987):

    - ``evidence`` — the hypothesis is REFUTED, or refuted by the evidence on
      it and its chain (``cause_refuted_by_evidence``). Fires unconditionally (it was always evidence-grounded) and records an
      evidence-based inference. Gating THIS on fix-application evidence was the
      over-broad first cut of the #987 fix: it left a net-refuted cause standing
      as IDENTIFIED with its conclusion intact.
    - ``counterfactual`` / ``record`` — the FAILED-FIX claim, about events
      outside the graph, reached through the root's engine marker (the latch)
      or read straight off the case record (#1927). Fires only on
      preconditions the case record ESTABLISHES (``m6_disconfirmation_basis``);
      otherwise the demotion is refused and metered. The engine must never
      assert a failed fix it did not establish — that assertion, minted as a
      durable row, is what made #987 permanent.

    A ``record`` demotion is recorded on the outcome record
    (``record_demotion``); an ``evidence`` one, which wins when both hold, is
    not, and a cause demoted before #2586 has its engine row and no entry.
    Either way the hypothesis's own state still governs downstream, so a
    genuinely disproven cause stops grounding ``cause_state`` regardless. The
    failed fix's rows stop standing as a resolution by derivation
    (``cause_assurance.carried_fix_windows``), not by a mark M6 writes.
    """
    p = case.progress
    # Chain path: a counterfactual refute on the root NODE also disconfirms the
    # cause. After #987 the only producer of such a link is the engine itself
    # (the category gate at ingest refuses model-authored links on absence
    # rows), so that arm is what keeps a prior M6 LATCHED across turns; the
    # fresh failed-fix entry point is the case record (``kind == "record"``).
    trigger = _disconfirmed_cause_trigger(case, node_side=True)
    if trigger is None:
        return False
    hyp, reason, kind = trigger.hyp, trigger.reason, trigger.kind

    if kind == "evidence":
        provenance = _evidence_disconfirmation_provenance(case, hyp)
    elif kind == "record":
        provenance = _failed_fix_provenance(trigger.window)
        m6_record_disconfirmation_total.inc()
    else:
        basis = m6_disconfirmation_basis(case, count=count)
        if basis is None:
            return False
        provenance = basis[1]

    if hyp.state != HypothesisState.REFUTED:
        HypothesisManager().refute_hypothesis(hyp, case.current_turn, [], reason)
    if hyp.root_node_id:
        _attach_engine_refutation(case, hyp.root_node_id, reason, provenance)
    if kind == "record":
        record_demotion(case, hyp, trigger.window)
    # Retract the conclusion so the disposition layer cannot keep treating the
    # cause as known; the cause_state itself is re-derived from the (now refuted)
    # root by the caller's derive + recompute.
    #
    # §7.6 / INV-34 refresh: for a LINKED conclusion the trigger's ``hyp`` IS the
    # conclusion's named cause — ``link_llm_rcc_to_cause`` runs earlier this
    # recompute, so ``_representative_cause_hypothesis`` resolves to the hypothesis
    # the LLM's conclusion names; a conclusion re-grounded onto a DIFFERENT
    # still-standing cause points the trigger there and this demotion never fires
    # on it (the refresh is delivered by the link). An UNLINKABLE conclusion
    # (ambiguous/paraphrased text, no vhid) leaves the trigger on a hypothesis of
    # the identified root (#2042), never on one refuted before that root was
    # identified. RESIDUAL, accepted: when the identified cause itself is
    # disconfirmed, an unlinked conclusion is cleared even if it named a
    # different cause — the NO-INCORRECT-first behavior (never leave a possibly
    # disproven conclusion standing on a guess; inferring a different-cause link
    # lexically would only trade this for the wrong-link collapse the link bar
    # guards against).
    rcc = case.root_cause_conclusion
    # Count only a genuine "named cause was disconfirmed" retraction: the cleared
    # conclusion was LINKED to the very hypothesis this demotion disconfirmed. A
    # collateral proxy-path wipe of an unlinkable conclusion is not that event, so
    # it must not inflate the failed-fix signal (lifecycle-metrics § INV-34).
    if (
        rcc is not None
        and getattr(rcc, "determined_by", None) != _ENGINE_RCC_AUTHOR
        and getattr(rcc, "validated_hypothesis_id", None) == hyp.hypothesis_id
    ):
        llm_rcc_retracted_disconfirmed_total.inc()
    case.root_cause_conclusion = None
    p.root_cause_likelihood = 0.0
    return True
