"""Prompt assembly: builds the final prompt string for a case's state and stage."""

import dataclasses
import functools
import logging
from typing import Any, Dict, List, Optional, Sequence

from faultmaven.core.investigation.kb_prompt import PromptSection
from faultmaven.core.investigation.kb_question import KbLookup, lookup_entries_only
from faultmaven.core.investigation.lifecycle_metrics import (
    prompt_allocation_turns_total,
    prompt_overflow_actions_total,
    prompt_section_squeezed_total,
    prompt_uncut_tokens,
)
from faultmaven.core.investigation.narration.notices import (
    RESOLVE_DECLINED_RULE,
    resolve_declined_actions,
)
from faultmaven.core.investigation.narration.prompt_state import (
    PROGRESS_OMITTED,
    FocusSelection,
    FocusZone,
    HoldKind,
    ProblemHold,
    ResolveDeclined,
    focus_selection,
)
from faultmaven.core.investigation.prompts.context_builder.allocation import (
    SectionAllocation,
    turn_band,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    build_investigation_context,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    _SECTION_DROPPED_MARKER,
)
from faultmaven.core.investigation.prompts.context_builder.entity_highlights import (
    EntityHighlightGroup,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import (
    Case,
    CaseState,
    InvestigationStage,
    PromptAllocation,
    PromptSectionCut,
)

from .blocks import (
    _DIAGNOSTIC_REASONING_BLOCK,
    _OBSERVATION_TIME_BLOCK,
    _RUNBOOK_PROCEDURES,
    AGENT_META_INSTRUCTIONS,
    evidence_grounding_block,
    knowledge_query_instructions,
    offer_set_aside_line,
    tool_results_note,
    unseen_text_rule,
)
from .diagnosis import (
    _CHAIN_EMISSION_BLOCK,
    _HYPOTHESIS_EVIDENCE_ORDERING_BLOCK,
    rca_diagnosis_block,
    zone_1_procedure,
)
from .fallback import _FallbackCaps, get_fallback_prompt_for_case
from .inquiry import (
    INQUIRY_TEMPLATE,
    inquiry_knowledge_help,
    inquiry_reading_uploaded_files,
    inquiry_task_steps,
)
from .investigation import (
    INVESTIGATION_BASE,
    SAVE_BEFORE_ANSWERING,
    next_data_point_fetch,
)
from .terminal import (
    NO_TERMINAL_AFFORDANCES,
    TERMINAL_TEMPLATE,
    TerminalAffordances,
    terminal_runbook_rule,
    terminal_summary_rule,
)
from .tool_text import (
    EVIDENCE_SEARCH_TOOLS,
    NO_TOOLS,
    GivenTools,
    present,
    tools_line,
)
from .treatment import mitigation_instructions, treatment_instructions

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class PromptReport:
    """What a turn's prompt builds sent (#2811 S2c-3b, #3411).

    ``fallback_reason`` is why the minimal fallback prompt replaced the last
    build's assembled one: ``starvation`` or ``overflow`` (the budget
    backstop here), ``context_length`` (the provider retry in
    ``generation``), ``none`` when it did not. The fallback carries no
    outcome rule, so its turn is not counted. ``allocation`` is the last
    build's record, the prompt answered from; ``squeezed`` holds each section
    any build squeezed, by cause, ``budget`` dominating."""

    fallback_reason: str = "none"
    allocation: Optional[PromptAllocation] = None
    squeezed: Dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def fallback(self) -> bool:
        return self.fallback_reason != "none"

    def add_build(self, build: "_PromptBuild") -> None:
        self.fallback_reason = build.fallback_reason
        if build.record is None:
            return
        self.allocation = build.record
        for section, cut in build.record.sections.items():
            if self.squeezed.get(section) != "budget":
                self.squeezed[section] = cut.cause

    def turn_record(self) -> Optional[PromptAllocation]:
        """The turn's record: the last build's, with the turn's fallback
        reason and its worst cut over every build."""
        if self.allocation is None:
            return None
        causes = set(self.squeezed.values())
        worst = next((c for c in ("budget", "cap") if c in causes), "none")
        return self.allocation.model_copy(
            update={"fallback_reason": self.fallback_reason, "squeezed": worst}
        )

    def observe(self, case: Case) -> Optional[PromptAllocation]:
        """Count the turn's allocation (#3411) and log it once, at INFO;
        returns the record the turn history keeps."""
        allocation = self.turn_record()
        if allocation is None:
            return None
        band = turn_band(case.current_turn)
        prompt_allocation_turns_total.labels(
            turn_band=band, squeezed=allocation.squeezed
        ).inc()
        for section, cause in self.squeezed.items():
            prompt_section_squeezed_total.labels(section=section, cause=cause).inc()
        prompt_uncut_tokens.labels(turn_band=band).observe(allocation.uncut_tokens)
        logger.info(
            "prompt_allocation",
            extra={
                "case_id": case.case_id,
                "turn": case.current_turn,
                **allocation.model_dump(mode="json"),
            },
        )
        return allocation


@dataclasses.dataclass
class _PromptBuild:
    """One ``get_prompt_for_case`` call: each section ctx it built, with what
    that build cut, and the record of the one it returned. Held beside the
    ctx, never in it: the backstop counts every ctx value."""

    by_ctx: Dict[int, tuple] = dataclasses.field(default_factory=dict)
    fallback_reason: str = "none"
    record: Optional[PromptAllocation] = None
    #: The caller's list, which every build refills (``get_prompt_for_case``).
    kb_rendered: Optional[List[Dict[str, Any]]] = None

    def track(self, ctx: dict, allocation: SectionAllocation) -> dict:
        self.by_ctx[id(ctx)] = (ctx, allocation)
        return ctx

    def finish(
        self,
        ctx: dict,
        resolved,
        total: int,
        reason: str,
        give_way: Dict[str, int],
        count,
    ) -> None:
        """Record ``ctx``, the build the prompt was assembled from:
        ``give_way`` holds the natural size of each reserved block the
        backstop cut, by key; ``ctx`` holds what it cut it to."""
        self.fallback_reason = reason
        allocation = self.by_ctx[id(ctx)][1]
        for key, natural in give_way.items():
            size = count(ctx.get(key) or "")
            allocation.offer(key, natural=natural, allotted=size, rendered=size)
        self.record = PromptAllocation(
            target_tokens=resolved.prompt_target,
            hard_ceiling_tokens=resolved.prompt_budget,
            used_tokens=total,
            uncut_tokens=total + allocation.budget_shortfall(),
            sections={
                key: PromptSectionCut(
                    natural=cut.natural, allotted=cut.allotted, cause=cut.cause
                )
                for key, cut in allocation.cuts.items()
            },
            journal_entries=allocation.journal_entries,
            journal_omitted=dict(allocation.journal_omitted),
        )


# =============================================================================
# DEGRADED MODE INSTRUCTIONS
# =============================================================================


# =============================================================================
# BUILDER FUNCTIONS
# =============================================================================


def _false_alarm_declined_line(turn: int) -> str:
    """The false-alarm hold's closing rule once the user has declined the
    close. Conditional, never a flat ban (#1889): a model that obeys a ban
    never proposes, so the engine never attaches the close card, and a user
    who later says "ok, close it" on a client with no status menu has no way
    to close."""
    return (
        f"The user declined closing on this finding at turn {turn}; the case "
        "holds on their answer. Propose a close only if the user directs it; "
        "the engine then attaches the Close action to your reply. Do not "
        "propose it unprompted."
    )


#: The line the prompt carries while the user's decline of the resolution
#: stands (#1895): ``RESOLVE_DECLINED_RULE``, the same rule the step-2
#: refusal's feedback states. A NEW verification is evidence, recorded and
#: then proposed on; a request is not. Where to point the user
#: (``RESOLVE_DECLINED_ACTIONS``) follows it only while the chips it names
#: are on the reply (``_resolve_declined_emphasis``, #2472).
RESOLVE_DECLINED_LINE = (
    "**THE USER DECLINED MARKING THIS CASE RESOLVED.** It stays open on their "
    "answer. " + RESOLVE_DECLINED_RULE + " Do not narrate the case as resolved."
)


#: The line the prompt carries on the turn the user declines the resolution
#: (#2223, ruling (b)), beside ``RESOLVE_DECLINED_LINE``: the decline is
#: answered by the model, which asks what would settle it. A READY case already
#: holds both confirmation rows, so the line says so and forbids recording
#: them again this turn; a report in the user's message is requested as data
#: under the chat-data rules (``system_state_report.request``).
RESOLVE_DECLINED_THIS_TURN_LINE = (
    "**THE USER HAS JUST DECLINED MARKING THIS CASE RESOLVED.** The case record "
    "already holds the confirmation the offer rested on (the cause shown "
    "removed, the reported problem seen gone after the fix); do not record the "
    "cause or the problem as gone again this turn. Ask what they still need to "
    "see before calling it resolved, or what makes them doubt the fix, and "
    "name the one check that would settle it (for example the fix mechanism's "
    "own state, a schedule's last run, or a window with no recurrence). If "
    "their message itself reports the state of their system, follow the "
    "chat-data rules: request that output with `system_state_report.request`, "
    "not in your reply."
)


def _resolve_declined_emphasis(declined: Optional[ResolveDeclined]) -> str:
    """``RESOLVE_DECLINED_LINE`` while the user's decline of the resolution
    stands (``prompt_state.resolve_declined``, the record's
    ``resolution.declined_stands``), else "", and
    ``RESOLVE_DECLINED_THIS_TURN_LINE`` after it when that decline was given
    on the current turn (#2223). One selection decides both lines, so they
    cannot disagree. Appended to the focus block on every stage and processing
    mode, never replacing it.

    ``RESOLVE_DECLINED_ACTIONS`` (point the user at "Mark it resolved" and
    "Close without resolving") follows the line only when the projection builds
    those chips (``project_offers``, #2472): no offer open (``OfferView``), the
    record's problem not on hold. While a check the model asked for after the fix
    holds the case (the record's ``resolution.pending_check_need_id``) it
    points at "Close without resolving" only (``resolve_declined_actions``,
    #1906 D5.2). The prompt predicts the reply's chips from the case as the
    turn starts. Three same-turn events can remove them after the prompt has
    pointed at them: a revision the model proposes (the problem goes on hold),
    a disqualification that ends the resolve decline's entry (the closure
    verdict leaves SUGGEST_RESOLVE), and a false-alarm finding (the problem
    goes on hold)."""
    if declined is None:
        return ""
    line = RESOLVE_DECLINED_LINE
    if declined.actions:
        line = f"{line} {resolve_declined_actions(declined.held)}"
    if declined.this_turn:
        return f"\n{line}\n{RESOLVE_DECLINED_THIS_TURN_LINE}\n"
    return f"\n{line}\n"


def _problem_hold_emphasis(hold: Optional[ProblemHold]) -> str:
    """The focus block for a case whose problem statement itself is in
    question, or "" when none is. Rendered as ``{focus_emphasis}`` on EVERY
    stage, not only DIAGNOSIS (#1889): a false alarm found while a fix was
    accepted (TREATMENT) or a mitigation was in flight (MITIGATION) holds just
    the same, and those stages' own instructions tell the model to propose a
    transition on stabilisation, which the hold has to override.

    - REVISION_PENDING: a revised statement awaits the user's re-confirmation.
    - INVALIDATED: the evidence showed the reported symptom was never present.
      The engine offered the close; the model proposes a transition only when
      the user directs it, the rule every stage carries for a close. Once the
      user declined it, the block says so and when.

    ``hold`` is the record's (``prompt_state.problem_hold``).
    """
    if hold is None:
        return ""
    if hold.kind == HoldKind.REVISION:
        return """
**INVESTIGATION PROGRESS: Revised problem statement awaiting confirmation**
The evidence showed a different problem than the one the user confirmed, and
the revised statement is waiting for their answer (the engine shows it to them
below your reply). Answer what they asked. Cause work you send now is held and
applied when they confirm; if they correct the revision, send a better
revised_problem_statement. Do not propose a transition until they answer.
"""
    if hold.kind == HoldKind.FALSE_ALARM:
        closing = (
            "The engine has offered the user the close. Propose a transition "
            "only when the user directs it."
            if hold.declined_at is None
            else _false_alarm_declined_line(hold.declined_at)
        )
        return f"""
**INVESTIGATION PROGRESS: Reported problem not present (false alarm)**
The evidence showed the reported symptom was not present where and when it was
reported. There is nothing to diagnose or fix, and hypotheses, solutions and
mitigations are not accepted. Two things move the case:
- New evidence of a DIFFERENT problem: send it with revised_problem_statement
  (describing what is observed) for the user to confirm.
- The user disputes the finding with new information: set
  invalidation_withdrawn with withdrawal_basis, and verification starts again.
{closing}
"""
    return ""


def _verifying_rows_missing_emphasis(missing: bool) -> str:
    """One line while the problem is verified but no row is on record as having
    shown it (#1906, ruled 2026-11-03): no post-fix re-check can bind to the
    problem until one is cited. Appended to the focus block on every stage.
    ``missing`` is the record's (``prompt_state.verifying_rows_missing``)."""
    if not missing:
        return ""
    return (
        "\nNo row is on record as what showed the problem: cite the "
        "symptom_evidence rows already on record that showed it in "
        "symptom_verification_evidence_ids. Until then no re-check can confirm "
        "the problem gone.\n"
    )


def _hypothesis_cue_emphasis(cue: bool) -> str:
    """One line while the problem is verified, the cause is not identified
    (the cause zones only), no hypothesis stands and a causal_evidence row no
    hypothesis holds is on record (#3048): the evidence is asked to be claimed
    by a hypothesis and its chain this turn. ``cue`` is the selection's
    (``prompt_state.focus_selection``)."""
    if not cue:
        return ""
    return (
        "\nCausal evidence is on record but no hypothesis stands: add the "
        "hypothesis that evidence points to (hypotheses_to_add, with its root "
        "node and root_node_ref) this turn, and link the rows to it.\n"
    )


#: The relief pointer both cause zones end on (#3319): it reads no state of
#: its own; it names the record's lines and the user's reports the relief rule
#: reads.
_RELIEF_FOCUS = """
Relief does not wait for the cause: when the problem is hurting users now,
read from SEVERITY CRITICAL or HIGH with TEMPORAL_STATE ongoing in
<problem_context> (recorded when it was confirmed) and from what the user has
reported since, apply URGENCY RECOGNITION's relief rule, its exceptions
included (a mitigation awaiting the user's answer, accepted or in place, or
a decline that still stands).
"""


def _get_diagnosis_focus_emphasis(zone: FocusZone) -> str:
    """The focus emphasis of a diagnosing case's zone (Framework §8.5).

    Returns a contextual status signal rendered as ``{focus_emphasis}`` at the
    top of the prompt's per-turn tail, right after ``CACHE_BOUNDARY`` (#613),
    on DIAGNOSIS turns. Informs the agent where the investigation stands and
    what would advance it, WITHOUT overriding the user's question.

    Called only when no problem hold stands: the two holds (a revision
    awaiting re-confirmation, a false alarm) render from
    ``_problem_hold_emphasis`` on every stage, above this dispatch.

    ``zone`` is the record's (``prompt_state.focus_zone``), from the
    milestones it shows:
    - Zone 1 (VERIFY): symptom_verified not shown — a three-way verdict:
      verified, revised (inaccurate statement) or invalidated (false alarm)
    - Zone 2 (CAUSE): symptom_verified, root_cause_identified not shown — root
      cause analysis; CAUSE_STALE when the symptom's last observation is
      stale (read fresh), which names its observation window. Without it the
      zone says "Symptoms are confirmed" and nothing about WHERE to look, so
      evidence requests drift to the present — the failure mode in which an
      investigation queries the last 30 minutes for a symptom observed two
      hours earlier.
    - Zone 3 (SOLUTION): root_cause_identified, solution_proposed not shown —
      propose fix
    - Zone 3 pending (PENDING): solution_proposed — awaiting execution,
      NON-suppressive hold that yields to root-cause analysis on new
      evidence/dispute (INV-33)
    """
    if zone == FocusZone.VERIFY:
        return """
**INVESTIGATION PROGRESS: Symptom verification pending**
No symptoms have been formally confirmed. Check the data against the confirmed
problem statement and reach one of three verdicts:
- It shows the stated symptom → symptom_verified, with the symptom_evidence,
  citing its ids in symptom_verification_evidence_ids.
- It shows a real problem the statement describes INACCURATELY — a different
  symptom, component, scope or time, such that the statement would misdirect
  the investigation → verification_updates.revised_problem_statement, citing
  the symptom_evidence. Describe what is observed, never its cause. Added
  precision alone is not a revision.
- It shows the reported symptom was NEVER present where and when it was
  reported (a false alarm) → verification_updates.problem_invalidated, citing
  symptom_absence_evidence from that window.
The problem not happening right now is NOT a false alarm, and data never sent is
neither a revision nor a false alarm — ask for the data.

Cause work waits for it: hypotheses, causal chains and root-cause conclusions
are not accepted until the symptom is verified. When the data that verifies it
also shows the cause, verify and form the hypotheses in the same response.

Data showing the problem at an earlier time DOES verify it — a problem is worth
investigating while it EXISTS (evidence still collectible, root cause
unidentified, solution unknown), whether or not it is firing right now. Do not
withhold symptom_verified because the evidence is not from this minute.

What the observation time governs is WHERE the investigation looks. State it
explicitly when you verify: the first occurrence through the last observed is
the window later symptom requests target, and requests must name
absolute timestamps rather than relative ones, which silently drift to
the present. Changes are looked for further back, to the last known good.
"""
    elif zone == FocusZone.CAUSE_STALE:
        return """
**INVESTIGATION PROGRESS: Root cause analysis — anchor to the symptom's window**
The symptom was observed some time ago (see the observation time on
symptom_verified below). That period, not the present, is where symptom
evidence is sought; changes are looked for further back, to the last known good.

This does NOT mean the problem is stale or not worth pursuing — a problem is
worth investigating while it EXISTS: evidence still collectible, root cause
unidentified, solution unknown. Whether it happens to be firing right now
changes how you work it, not whether you do.

It does mean three things about evidence:
  1. Scope every symptom request to the symptom's window using ABSOLUTE timestamps.
     Relative windows silently drift to the present — asking for `--since=30m`
     about a symptom seen two hours ago inspects a period the problem was never
     claimed to be in.
  2. A clean present reading is still not counter-evidence. It looks at a
     different window and says nothing about what happened in the symptom's.
     Do not treat it as refuting the symptom, and do not retract on it.
  3. A present reading that shows the same failure, in data the user submitted,
     is a new symptom observation: file it as symptom_evidence, quoting in its
     extract the lines that carry their own timestamps (with none, file it all
     the same and say it is undated). The earlier span and the look-back for
     changes stand.
A present reading is never a precondition for cause work.

Retract symptom_verified only if the symptom CLAIM itself turns out to be
wrong — misread data, the wrong system, an artefact — not because the problem
is not occurring at this moment.
""" + _RELIEF_FOCUS
    elif zone == FocusZone.CAUSE:
        return """
**INVESTIGATION PROGRESS: Root cause analysis**
Symptoms are confirmed. When evaluating evidence, focus on hypotheses
explaining the root cause. Two independent causal observations grounding a
hypothesis's chain root, with no cited row showing a mechanism that produces
its state again (root_is_terminal false: the ROOT-CAUSE TEST's why-stopping
verdict, citing its causal_evidence in terminal_basis_evidence_ids), are what
let the engine mark the cause identified.

If new data shows the symptom claim itself was wrong — misread data, the wrong
system, an artefact — do not absorb it as noise. Say so, record it, and set
symptom_verified=False with a justification; if the data shows what the
problem actually is, send the revised_problem_statement for the user to
confirm, or problem_invalidated if it was never present. (The problem merely
not occurring right now is NOT that: an existing problem is investigable
whether or not it is currently firing.)
""" + _RELIEF_FOCUS
    elif zone == FocusZone.SOLUTION:
        return """
**INVESTIGATION PROGRESS: Solution needed**
Root cause is identified. A concrete, executable fix with specific commands
advances the investigation to Treatment.
"""
    else:
        return """
**INVESTIGATION PROGRESS: Solution proposal issued — awaiting execution**
A fix has been proposed and is awaiting execution. If the user reports executing
it, set solution_accepted=True with accepted_action_ref naming its ACTION_ID
(<pending_action>), and infer the transition to TREATMENT.
This hold is NOT a freeze. If the user's reply instead brings new evidence,
questions the fix, or points at a different cause, resume root-cause analysis on
that signal — investigate it rather than repeating the standby. A pending
proposal never forecloses a live diagnostic thread.
"""


_FOCUS = "focus emphasis"


def _focus_lines(
    selection: FocusSelection,
    given: GivenTools,
    *,
    procedure: bool = False,
    carried: bool = False,
) -> str:
    """The focus emphasis's text for ``selection``: the hold, else the zone,
    then, with ``procedure``, the verification procedure naming only the tools
    ``given``; the resolve decline; the hypothesis cue; the verifying rows
    missing."""
    focus = _problem_hold_emphasis(selection.hold)
    if selection.zone is not None:
        focus = _get_diagnosis_focus_emphasis(selection.zone)
    if procedure:
        focus += zone_1_procedure(given, carried)
    focus += _resolve_declined_emphasis(selection.resolve_declined)
    focus += _hypothesis_cue_emphasis(selection.hypothesis_cue)
    return focus + _verifying_rows_missing_emphasis(selection.verifying_rows_missing)


def _focus_emphasis(
    fold: NarrationFold,
    current_turn: int,
    *,
    steered: bool,
    zoned: bool,
    given: GivenTools,
    carried: bool = False,
) -> str:
    """The focus emphasis, selected from the prompt assembly's record and its
    fresh inputs (``prompt_state.focus_selection``, #2811 S2b-1c-i). If the
    record or a fresh input the selection asks for cannot be read, the whole
    emphasis is the one declared line ``PROGRESS_OMITTED``, in place of the
    hold, the zone, the resolve decline, the hypothesis cue and the
    verifying-rows lines; the failure is logged and counted once per assembly (``NarrationFold``), and
    the prompt is built.

    A zoned (DIAGNOSIS) turn carries the verification procedure while the
    record does not show the symptom verified (#3405): in Zone 1 and under
    a problem hold, whose way out is a verified or re-verified symptom. It
    left the cached prefix, where it read on every DIAGNOSIS turn; when the
    record cannot be read it follows ``PROGRESS_OMITTED``, the symptom's
    state unknown. Only the selection is guarded: a fault in the text
    raises, as on ``main``."""
    outcome = None
    try:
        outcome = fold.outcome(_FOCUS)
        selection = (
            None
            if outcome is None
            else focus_selection(
                outcome, fold.fresh(), current_turn, steered=steered, zoned=zoned
            )
        )
    except Exception:  # noqa: BLE001 — only the emphasis is lost (#2811)
        fold.fail(_FOCUS)
        selection = None
    procedure = zoned and (
        outcome is None or "symptom_verified" not in outcome.milestones_shown
    )
    if selection is None:
        return f"\n{PROGRESS_OMITTED}\n" + (
            zone_1_procedure(given, carried) if procedure else ""
        )
    return _focus_lines(selection, given, procedure=procedure)


def _select_diagnosis_block(
    case: Case, given: GivenTools, carried: bool = False, runbooks: bool = True
) -> str:
    """The RCA diagnosis block for a diagnosing turn, naming only the tools
    ``given``; ``carried`` and ``runbooks`` as in ``evidence_grounding_block``.

    Diagnosis has no path fork (redesign R5): hypothesis formulation and
    evidence-needs run as a single opportunistic flow. Stage guidance is
    selected from the indicators the case outcome record shows
    (``symptom_verified`` / ``root_cause_identified`` / ``solution_proposed``,
    ``prompt_state.focus_zone``) and rendered by
    ``_get_diagnosis_focus_emphasis`` — not by a prospective path choice.
    ``rca_diagnosis_block`` carries the hypothesis-evidence ordering mandate
    (``_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK``), then the chain-emission block
    teaches lazy backward expansion (the engine ingests the emitted chain).

    The focus emphasis is NOT part of this block (#613). It moves with the
    progress milestones and, in Zone 2, with the wall clock (symptom
    currency), while this block is the last part of the prompt's cached
    prefix. It renders as ``{focus_emphasis}`` at the top of the per-turn
    tail instead (``get_prompt_for_case``).
    """
    return rca_diagnosis_block(given, carried, runbooks) + _CHAIN_EMISSION_BLOCK


def _page_capture_hint(source: "str | None") -> str:
    """Resolve the {page_capture_hint} placeholder from the case's origin.

    The "Analyze current page" capture exists only in the browser extension
    (``source == "copilot"``); pointing a Slack/API-originated user at it
    directs them to a feature their client doesn't have. The prompt cannot
    decide this — no client marker reaches the LLM — so the engine resolves
    it here from the server-stamped ``Case.source``. Unknown/None fails safe
    to copy/paste: never direct a user at an affordance they may not have.

    ``source`` is stamped at case creation, so a copilot-created case later
    continued from another client still reads "copilot" — accepted: the
    pointer is a convenience and the copy/paste path is universal.
    """
    if source == "copilot":
        return (
            "When the data is visible on a page the user is viewing, you may "
            'instead point them to the "Analyze current page" capture, which '
            "submits the page's content for analysis."
        )
    return (
        "When the data is visible on a page the user is viewing, ask them to "
        "copy/paste the relevant page content into the chat."
    )


def get_prompt_for_case(
    case: Case,
    user_message: str,
    kb_results: Sequence[PromptSection] = (),
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    use_state_summary: Optional[bool] = None,
    processing_mode: Optional[str] = None,
    entity_highlight_groups: Optional[Sequence[EntityHighlightGroup]] = None,
    given_tools: GivenTools = NO_TOOLS,
    target_tokens: Optional[int] = None,
    kb_rendered: Optional[List[Dict[str, Any]]] = None,
    terminal_affordances: TerminalAffordances = NO_TERMINAL_AFFORDANCES,
    kb_lookup: Optional[KbLookup] = None,
    prompt_report: Optional[PromptReport] = None,
    gathered_results: Sequence[str] = (),
    observation_tokens: int = 0,
    files_room: int = 0,
    runbooks: bool = True,
) -> str:
    """Build the final prompt based on case state and stage.

    ``kb_rendered``, when given, is refilled with the KB entries the returned
    prompt actually carries: the ``kb_results`` sections that survived the
    section budget — none when the template has no ``{kb_results}`` slot
    (terminal) — then the entries of ``kb_lookup``'s block, which
    every template renders; and nothing at all when the minimal fallback
    replaced the assembled prompt. The engine passes it so a turn's
    ``sources`` name only what the model was shown.

    ``kb_lookup`` is this turn's knowledge-base question lookup (§5.6 of
    ``orchestration-capabilities.md``); ``None`` on a turn that asked none.

    Args:
        case: Current case
        user_message: User's message this turn
        kb_results: The runbook sections this prompt carries (``kb_prompt.py``)
        provider_name: LLM provider name for dynamic budget calculation (Gap #6)
        model_name: LLM model name for fine-grained budget calculation (Gap #6)
        use_state_summary: Optional flag to use compact state summary (Gap #8)
                          (auto-enabled for conversations >15 turns)
        processing_mode: Processing mode (triage/directed_analysis) for structural
                        index role tagging in evidence context
        entity_highlight_groups: Phase 4c registry highlight ROWS. Milestone
            engine fetches via ``fetch_entity_highlights`` when the feature
            flag is on; ``None`` / ``[]`` degrades to an empty section in the
            INVESTIGATING template. Rows, not a formatted block: the values
            come out of file content, so the block is fenced, and the fence
            must be able to re-render on a token collision — which it cannot
            do around an awaited query (#1228).
        given_tools: The tool names this turn gives the model (#1939): the
            names of ``build_da_tool_schemas()`` on a tool-loop turn,
            ``NO_TOOLS`` on a tool-less one. Every tool the prompt names is in
            it, and it gates the directed-analysis evidence index+stub elision
            (the extract is dropped only when ``search_file`` is given). The
            default names no tool: a caller that does not say what the turn
            offers gets a prompt that points at nothing.
        target_tokens: Optional HARD cap on the assembled prompt, in the
            provider's estimated tokens. It lowers both the fill target and the
            overflow ceiling the backstop enforces, so the result fits it or is
            the minimal fallback prompt. The tool loop uses it to re-assemble a
            base that fits what is left of its per-call budget after the system
            instruction and the ``tools=`` payload (#614). ``None`` (every other
            caller) leaves the resolved budget unchanged.
        terminal_affordances: What a terminal Q&A turn offers below its reply
            (#1955), built from the suggestion list the engine attaches to it.
            The default offers nothing, so the prompt points at no suggestion.
        prompt_report: When given, updated by every build, as ``kb_rendered``
            is refilled: why the minimal fallback replaced the assembled
            prompt, and what the allocation cut (#3411). The last build is the
            prompt the model answered from.
        gathered_results: The text of each result the tool loop's finding
            tools returned before tool calling failed: the non-tool
            fallback's rebuild carries them (#3253). The minimal fallback
            prompt does not.
        observation_tokens: The most that ``gathered_results`` may take beside
            the prompt's target, as the tool loop's messages do (#3625): the
            target rises by what they need of it, never past the model's
            window, and that room is theirs. 0: they share the target.
        files_room: The most the evidence section, and so the prompt, may grow
            by, never past the model's window (#3726): the tokens of the reply
            schema's text, where the send leaves it out. At 0, a step that can
            search no file gives it what the target leaves empty (#3737).
        runbooks: False when the case has no runbook to search
            (``why_no_search``). The prompt then gives no instruction about
            runbooks or the knowledge base; the description of FaultMaven
            itself still names both.

    Returns:
        Formatted prompt for the LLM

    Whole-prompt token accounting (GAP-2 / GAP-3): this is the single place
    where the dynamic sections and the fixed template text combine into the
    final string, so it owns the whole-prompt budget. After assembling, it
    measures the real assembled token count (GAP-4) against the model's hard
    context ceiling (GAP-1 registry). On overflow it re-assembles once at a
    tighter section budget (so the fixed template overhead is finally
    accounted for); if it is *still* over, it falls back to the minimal safe
    prompt (``get_fallback_prompt_for_case``). Every overflow event is logged.
    """

    # One narration fold per assembly (#2811 S2b-1a, S2b-1b-ii, S2b-1c-i): the
    # ctx below is built up to three times, and the fallback the backstop may
    # return instead renders several candidates; every block of all of
    # them folds and reads the needs pool once.
    narration_fold = NarrationFold(case)
    build = _PromptBuild(kb_rendered=kb_rendered)
    # The last build's fence token, which the build that grows it tries again. It
    # goes with this call.
    fence_token: List[str] = []

    def _build_ctx(section_budget: Optional[int], **cap) -> dict:
        """Build the section ctx dict sized to *section_budget*; ``cap`` holds
        the lowered caps the backstop set (``_GIVE_WAY``, the message's)."""
        allocation = SectionAllocation()
        if not cap.get("files_room"):
            fence_token.clear()
        ctx = build_investigation_context(
            case,
            user_message,
            kb_results,
            max_tokens=section_budget,
            provider_name=provider_name,
            model_name=model_name,
            use_state_summary=use_state_summary,
            processing_mode=processing_mode,
            entity_highlight_groups=entity_highlight_groups,
            given_tools=given_tools,
            kb_rendered=kb_rendered,
            kb_lookup=kb_lookup,
            narration_fold=narration_fold,
            gathered_results=gathered_results,
            allocation=allocation,
            fence_token=fence_token,
            **cap,
        )
        return build.track(ctx, allocation)

    rendered: Dict[str, str] = {}

    def _render(ctx: dict) -> str:
        prompt = _render_template(ctx)
        rendered["prompt"] = prompt
        return prompt

    def _render_template(ctx: dict) -> str:
        """Format the full prompt from a prebuilt section ctx dict."""
        # Engine-resolved (not LLM-decidable): which page-capture guidance the
        # follow-up suggestions block renders. See _page_capture_hint.
        ctx["page_capture_hint"] = _page_capture_hint(getattr(case, "source", None))
        # What this turn's tools are, stated once at the top of every template
        # (#1939). Sorted, so one set renders one byte string (#613 prefix).
        ctx["tools_this_turn"] = tools_line(given_tools)
        # Whether this turn's tools ran and their results are a source here.
        carried = "<tool_results" in ctx.get("tool_results", "")
        ctx["tool_results_rule"] = tool_results_note(given_tools, carried)
        # Both templates that render a cut, elided or omitted item (#2401).
        ctx["unseen_text"] = unseen_text_rule(given_tools, carried)

        ctx["knowledge_matches"] = ", knowledge base matches" if runbooks else ""

        # What the gate decided about the message the model is about to read
        # (#3651), in every state an offer can be open in and every mode.
        ctx["offer_set_aside"] = offer_set_aside_line(case)

        # #1328: a question about the assistant itself. Rendered as a block
        # in INQUIRY (which has no stage slot) and as the stage instructions
        # in INVESTIGATING; empty everywhere else so the slot costs nothing.
        is_agent_meta = processing_mode == "agent_meta"
        ctx["agent_meta_instructions"] = (
            AGENT_META_INSTRUCTIONS + "\n\n" if is_agent_meta else ""
        )

        if case.state == CaseState.INQUIRY:
            return INQUIRY_TEMPLATE.format(
                knowledge_help=inquiry_knowledge_help(
                    given_tools,
                    carried,
                    builtin=case.runbook_use == "all",
                    runbooks=runbooks,
                ),
                **inquiry_task_steps(given_tools, carried, runbooks),
                reading_uploaded_files=inquiry_reading_uploaded_files(
                    given_tools, carried
                ),
                **ctx,
            )

        elif case.state == CaseState.INVESTIGATING:
            stage = case.current_stage or InvestigationStage.DIAGNOSIS

            # knowledge_query and agent_meta dispatch to their own
            # instructions, bypassing stage logic. This prevents EVIDENCE
            # GROUNDING and DIAGNOSTIC REASONING REQUIREMENTS from forcing the
            # LLM to cite case evidence for general knowledge questions, or
            # for questions about FaultMaven itself (#1328).
            # The focus emphasis renders in the per-turn tail, not in the stage
            # instructions: it moves with the milestones and the wall clock,
            # and the stage instructions close the cached prefix (#613). A
            # problem hold renders on every stage (#1889); the zone emphasis
            # only on DIAGNOSIS; a standing resolve decline is appended on
            # every stage (#1895) and every processing mode (#2223). A
            # knowledge_query or agent_meta turn carries nothing else. Its
            # lines are selected from the case outcome record
            # (``_focus_emphasis``, #2811 S2b-1c-i).
            steered = processing_mode != "knowledge_query" and not is_agent_meta
            if processing_mode == "knowledge_query":
                adaptive_instr = knowledge_query_instructions(
                    given_tools, carried, runbooks
                )
            elif is_agent_meta:
                adaptive_instr = AGENT_META_INSTRUCTIONS
            # Dispatch to stage instructions (derived display stage)
            elif stage == InvestigationStage.DIAGNOSIS:
                adaptive_instr = _select_diagnosis_block(
                    case, given_tools, carried, runbooks
                )
            elif stage == InvestigationStage.MITIGATION:
                adaptive_instr = mitigation_instructions(given_tools, carried, runbooks)
            elif stage == InvestigationStage.TREATMENT:
                adaptive_instr = treatment_instructions(given_tools, carried)
            else:
                adaptive_instr = rca_diagnosis_block(given_tools, carried, runbooks)
            # The cause rules DIAGNOSIS always carries, last, so the text
            # before them stays cached when cause work starts or ends (#3711).
            if (
                steered
                and stage
                in (InvestigationStage.MITIGATION, InvestigationStage.TREATMENT)
                and narration_fold.cause_work_live()
            ):
                adaptive_instr += (
                    "\n" + _HYPOTHESIS_EVIDENCE_ORDERING_BLOCK + _CHAIN_EMISSION_BLOCK
                )
            focus_emphasis = _focus_emphasis(
                narration_fold,
                case.current_turn,
                steered=steered,
                zoned=steered and stage == InvestigationStage.DIAGNOSIS,
                given=given_tools,
                carried=carried,
            )

            # Add stage to context for schema reference
            ctx["stage"] = stage.value if stage else "diagnosis"

            # knowledge_query exempts from evidence grounding AND diagnostic
            # reasoning (knowledge_query_instructions waives both — a
            # general-knowledge answer doesn't ground in case evidence or use
            # the Observation/Analysis/Conclusion structure).
            # agent_meta is waived the same way (#1328): the grounding block is
            # what made "what model are you" a request for deployment manifests.
            waive_grounding = processing_mode == "knowledge_query" or is_agent_meta
            # Waiving grounding used to take the TIME ATTRIBUTES definition
            # with it, while the rule that CONSUMES fresh_this_turn ("User
            # implies new data … ask for it, as LISTED FILES says, unless …")
            # sits unconditionally in INVESTIGATION_BASE. Both modes still
            # render <evidence_collected> with the attribute on it, so the
            # model was handed the rule and no statement of which turn the
            # attribute names — the one reading that has to be stated, since
            # what a re-cited file carries is ABSENCE (#512). Keep the
            # definition on those turns and nothing else from the block: a
            # general-knowledge answer still must not go hunting case evidence,
            # which is what the waiver is for.
            evidence_grounding = (
                _OBSERVATION_TIME_BLOCK
                if waive_grounding
                else evidence_grounding_block(
                    given_tools,
                    carried,
                    runbooks=runbooks,
                )
            )
            diagnostic_reasoning = (
                "" if waive_grounding else _DIAGNOSTIC_REASONING_BLOCK
            )
            if not runbooks:
                diagnostic_reasoning = diagnostic_reasoning.replace(
                    _RUNBOOK_PROCEDURES, ""
                )

            # Only the answer after a gathering step passes its results' own
            # room (#3625). A turn that records nothing about the case is not
            # told to.
            save = observation_tokens > 0 and not waive_grounding

            # The base points at the section only where the stage holds it.
            compliance_rule = (
                " per the COMPLIANCE DETECTION\n  rule"
                if "**COMPLIANCE DETECTION" in adaptive_instr
                else ""
            )

            return INVESTIGATION_BASE.format(
                compliance_rule=compliance_rule,
                save_before_answering=SAVE_BEFORE_ANSWERING if save else "",
                fetch_next_data_point=next_data_point_fetch(given_tools, carried),
                adaptive_instructions=adaptive_instr,
                focus_emphasis=focus_emphasis,
                evidence_grounding=evidence_grounding,
                diagnostic_reasoning=diagnostic_reasoning,
                **ctx,
            )

        else:  # TERMINAL (RESOLVED/CLOSED)
            # "resolution" for RESOLVED, "closure" for CLOSED — the noun used
            # in the canonical summary type names (RESOLUTION_SUMMARY /
            # CLOSURE_SUMMARY). Lets the redirect message read naturally
            # ("the resolution summary") regardless of which terminal state.
            summary_kind = (
                "resolution" if case.state == CaseState.RESOLVED else "closure"
            )
            if kb_rendered is not None:
                kb_rendered[:] = lookup_entries_only(kb_rendered)
            return TERMINAL_TEMPLATE.format(
                state_lower=case.state.value,
                summary_kind=summary_kind,
                summary_request_rule=terminal_summary_rule(
                    summary_kind, terminal_affordances
                ),
                runbook_request_rule=terminal_runbook_rule(terminal_affordances),
                **ctx,
            )

    prompt = _budgeted_prompt(
        case,
        user_message,
        _build_ctx,
        _render,
        provider_name,
        model_name,
        given_tools,
        target_tokens=target_tokens,
        kb_lookup=kb_lookup,
        narration_fold=narration_fold,
        build=build,
        gathered_results=gathered_results,
        observation_tokens=observation_tokens,
        files_room=files_room,
    )
    # The overflow/starvation backstop returned the minimal fallback in place
    # of the assembled prompt.
    fell_back = build.fallback_reason != "none"
    if prompt_report is not None:
        prompt_report.add_build(build)
    if kb_rendered is not None and fell_back:
        # It carries no runbook section, only the lookup's verdict, which
        # names its candidates by title.
        kb_rendered[:] = lookup_entries_only(kb_rendered)
    return prompt


def _budgeted_prompt(
    case: Case,
    user_message: str,
    build_ctx,
    render,
    provider_name: Optional[str],
    model_name: Optional[str],
    given_tools: GivenTools,
    target_tokens: Optional[int] = None,
    kb_lookup: Optional[KbLookup] = None,
    narration_fold: Optional[NarrationFold] = None,
    build: Optional["_PromptBuild"] = None,
    gathered_results: Sequence[str] = (),
    observation_tokens: int = 0,
    files_room: int = 0,
) -> str:
    """Whole-prompt token-budget accountant + overflow/starvation backstop.

    See docs/architecture/investigation-engine/prompt-token-budget-allocation.md.

    Every prompt is assembled through the priority-greedy allocator: reserve the
    bounded fixed parts, fill the variable sections by strict priority up to their
    caps, compact each to fit, then measure the real assembled total against the
    model's hard ceiling (overflow → tighter re-assembly → minimal fallback).
    """
    from faultmaven.config.settings import get_settings
    from faultmaven.utils.model_context import resolve_model_budget
    from faultmaven.utils.token_estimation import estimate_tokens

    def _count(text: str) -> int:
        return estimate_tokens(
            text, provider=provider_name or "local", model=model_name
        )

    try:
        pb = get_settings().prompt_budget
        margin, min_viable = pb.overhead_margin_tokens, pb.min_viable_tokens
    except Exception:
        margin, min_viable = 256, 1500

    # Single assembly path: resolve the budget (unknown provider/model trusts the
    # configured target with no hard ceiling) and assemble through the allocator.
    resolved = resolve_model_budget(provider_name, model_name)
    if target_tokens is not None:
        # A caller-imposed hard cap (#614): lower the fill target AND the
        # ceiling, so the overflow backstop enforces it — re-assemble tighter,
        # then the minimal fallback. Never raises either value.
        cap = max(1, int(target_tokens))
        resolved = dataclasses.replace(
            resolved,
            prompt_target=min(resolved.prompt_target, cap),
            prompt_budget=(
                cap
                if resolved.prompt_budget is None
                else min(resolved.prompt_budget, cap)
            ),
        )
    if gathered_results and observation_tokens > 0:
        # The results' own room (#3625), reserved for them as their floor.
        room = min(
            observation_tokens,
            _count("\n\n".join(gathered_results)) + _GATHERED_WRAP_TOKENS,
        )
        if resolved.prompt_budget is not None:
            room = min(room, max(0, resolved.prompt_budget - resolved.prompt_target))
        resolved = dataclasses.replace(
            resolved, prompt_target=resolved.prompt_target + room
        )
        build_ctx = functools.partial(build_ctx, tool_results_room=room)
        # It is no room for the case, so it does not put off the fallback.
        min_viable += room
    return _assemble_allocated(
        case,
        build_ctx,
        render,
        resolved,
        margin,
        min_viable,
        _count,
        user_message,
        provider_name,
        model_name,
        given_tools,
        kb_lookup=kb_lookup,
        narration_fold=narration_fold,
        build=build,
        files_room=files_room,
    )


#: What the gathered results' preamble, fence and numbering cost beyond their text.
_GATHERED_WRAP_TOKENS = 160

#: What the message's own fence and cut marker cost beyond its text, so the
#: cap that closes the deficit closes it once the message is re-rendered.
_MESSAGE_GIVE_WAY_SLACK = 64

_RESERVE_KEYS = (
    "identity",
    "core_context",
    "milestones",
    "inquiry_state",
    "pending_action",
    "system_feedback",
    "exclusions",
    "fix_verification",
    "hypotheses",
    "evidence_needs",
    "working_conclusion",
    "standing_facts",
    "user_message",
    "kb_lookup",
)
#: The reserved blocks that give way before the case does, first to last,
#: each re-rendered within a lowered cap or to its marker: the working
#: conclusion restates the leading hypothesis the graph shows (#3405), the
#: needs block carries ids (#3395).
_GIVE_WAY = (
    ("working_conclusion", "working_conclusion_cap"),
    ("evidence_needs", "evidence_needs_cap"),
)


def _assemble_allocated(
    case,
    build_ctx,
    render,
    resolved,
    margin,
    min_viable,
    count,
    user_message,
    provider_name,
    model_name,
    given_tools,
    kb_lookup: Optional[KbLookup] = None,
    narration_fold: Optional[NarrationFold] = None,
    build: Optional[_PromptBuild] = None,
    files_room: int = 0,
) -> str:
    """Allocator assembly: template-aware section budget + backstop (§4/§6/§7).

    A fallback either arm returns is rendered for ``given_tools``, the set the
    assembled prompt was built for: it replaces that prompt on the same call.
    It reads the assembly's record (``narration_fold``), so one assembly
    folds once, and a fold failure is counted once, whichever prompt it
    returns. ``build``, when given, records the build the returned prompt was
    assembled from (on a fallback, the one it replaced) and why it fell back
    (#3411).
    """
    give_way: Dict[str, int] = {}

    def finish(ctx: dict, total: int, reason: str) -> None:
        if build is not None:
            build.finish(ctx, resolved, total, reason, give_way, count)

    target = resolved.prompt_target
    ceiling = resolved.prompt_budget  # None when window unknown
    # What a fallback from either arm below must fit: the hard ceiling when the
    # window is known, the operator's target otherwise. Without it the fallback
    # would shrink to the smallest ceiling there is on every model (#1688).
    fallback_budget = (ceiling if ceiling is not None else target) - margin

    def _measure(ctx: dict) -> tuple[int, int]:
        """The total section tokens and the reserve subset, in one pass (avoids
        tokenizing every section twice). A dropped give-way block's marker is
        charged to the margin, as the allocator's markers are (INV-4)."""
        section_sum = reserve_tokens = 0
        for k, v in ctx.items():
            if v and not (k in dict(_GIVE_WAY) and v == _SECTION_DROPPED_MARKER):
                section_sum += count(v)
                reserve_tokens += count(v) if k in _RESERVE_KEYS else 0
        return section_sum, reserve_tokens

    # First cut: size sections to the full target, then measure the fixed
    # template overhead so we can re-size so template + sections ≈ target (§6).
    ctx = build_ctx(target)
    section_sum, reserve_tokens = _measure(ctx)
    prompt = render(ctx)
    total = count(prompt)
    template_overhead = max(0, total - section_sum)

    # Starvation (§7 trigger #2): check the room left for VARIABLE content AFTER
    # both the fixed template AND the (non-trimmable) reserve. A fat reserve
    # (e.g. a near-cap pasted user_message) can leave near-zero for variable
    # sections even when target − template alone looks fine; the minimal
    # FALLBACK_* (smaller skeleton) is then the better use of the budget.
    #
    # The floors pass A will grant (evidence, then continuity) are deliberately
    # NOT subtracted here (#610): room for sections below the conversation is a
    # documented non-goal — they degrade by priority and carry INV-4's marker —
    # while evidence and continuity content is guaranteed on every main-template
    # prompt as long as min_viable exceeds the evidence floor. See
    # prompt-token-budget-allocation.md §7.
    variable_room = target - template_overhead - reserve_tokens - margin
    for key, cap_kwarg in _GIVE_WAY:
        size = count(ctx.get(key) or "")
        if variable_room >= min_viable or not size:
            continue
        # Each gives way before the case does (#3395, #3405): re-rendered
        # within what leaves min_viable, or to its marker when that is not
        # enough, for every build of this assembly, so it never moves the
        # fallback boundary.
        give_way.setdefault(key, size)
        build_ctx = functools.partial(
            build_ctx, **{cap_kwarg: max(0, variable_room + size - min_viable)}
        )
        ctx = build_ctx(target)
        section_sum, reserve_tokens = _measure(ctx)
        prompt = render(ctx)
        total = count(prompt)
        variable_room = target - template_overhead - reserve_tokens - margin
    # Then a long message, cut in place, when the cut still quotes what the
    # fallback would (its first 500 characters): the fallback drops the case
    # and cuts the message anyway. Judged on the cut itself, whose characters
    # per token vary with the text.
    message = count(ctx.get("user_message") or "")
    keep = message - (min_viable - variable_room) - _MESSAGE_GIVE_WAY_SLACK
    cut_build = functools.partial(build_ctx, user_message_cap=keep)
    cut = cut_build(target) if variable_room < min_viable and keep > 0 else None
    if cut and user_message[: _FallbackCaps().user_message] in cut["user_message"]:
        build_ctx, ctx = cut_build, cut
        give_way["user_message"] = message
        section_sum, reserve_tokens = _measure(ctx)
        prompt = render(ctx)
        total = count(prompt)
        variable_room = target - template_overhead - reserve_tokens - margin
        prompt_overflow_actions_total.labels(action="message_gave_way").inc()
        logger.warning(
            "prompt_message_gave_way",
            extra={"case_id": case.case_id, "user_message_cap": keep},
        )
    if variable_room < min_viable:
        fb = get_fallback_prompt_for_case(
            case,
            user_message,
            given_tools=given_tools,
            max_tokens=fallback_budget,
            kb_lookup=kb_lookup,
            narration_fold=narration_fold,
        )
        logger.warning(
            "prompt_starvation_fallback",
            extra={
                "case_id": case.case_id,
                "provider": provider_name,
                "model": model_name,
                "template_overhead": template_overhead,
                "reserve_tokens": reserve_tokens,
                "variable_room": variable_room,
                "min_viable": min_viable,
                "fallback_tokens": count(fb),
                "action": "minimal_fallback_prompt",
            },
        )
        finish(ctx, total, "starvation")
        return fb

    # Re-size sections so the WHOLE prompt fits the target (template reserved) —
    # but skip the re-assembly when the first cut already fits the target (small
    # cases): the sections didn't use their full allotment, so re-sizing them is
    # a wasted second assembly + tokenization. What they left is the files' below.
    limit = target
    section_budget = target - template_overhead - margin
    if total > target and section_budget < target:
        limit = section_budget
        ctx = build_ctx(section_budget)
        prompt = render(ctx)
        total = count(prompt)

    # Overflow (§7 trigger #1): exceed the model's HARD ceiling (when known).
    if ceiling is not None and total > ceiling:
        retry_budget = ceiling - template_overhead - margin
        if retry_budget >= min_viable:
            # Only re-assemble if there's viable room; otherwise go straight to
            # the fallback rather than build a prompt that can't fit anyway.
            limit = retry_budget
            ctx = build_ctx(retry_budget)
            prompt = render(ctx)
            total = count(prompt)
        if total > ceiling:
            fb = get_fallback_prompt_for_case(
                case,
                user_message,
                given_tools=given_tools,
                max_tokens=fallback_budget,
                kb_lookup=kb_lookup,
                narration_fold=narration_fold,
            )
            logger.warning(
                "prompt_overflow_fallback",
                extra={
                    "case_id": case.case_id,
                    "provider": provider_name,
                    "model": model_name,
                    "tokens": total,
                    "hard_ceiling": ceiling,
                    "fallback_tokens": count(fb),
                    "action": "minimal_fallback_prompt",
                },
            )
            finish(ctx, total, "overflow")
            return fb
        prompt_overflow_actions_total.labels(action="trimmed").inc()
        logger.warning(
            "prompt_overflow_trimmed",
            extra={
                "case_id": case.case_id,
                "provider": provider_name,
                "model": model_name,
                "tokens": total,
                "hard_ceiling": ceiling,
                "action": "reassembled_at_tighter_budget",
            },
        )

    # The files' room: the same build, with more in the evidence block only. The
    # caller's (#3726), or else, where no tool can search a file, what the target
    # leaves empty (#3737).
    room, most = files_room, ceiling
    searches = present(given_tools, *EVIDENCE_SEARCH_TOOLS)
    no_fill = files_room or searches or case.is_terminal
    if not no_fill and (case.evidence or case.uploaded_files):
        room, most = target - margin - total, target
    if ceiling is not None:
        room = min(room, ceiling - margin - total)
    if room > 0:
        kb_rendered = build.kb_rendered if build is not None else None
        kb_before = list(kb_rendered or ())
        grown = build_ctx(limit, files_room=room)
        grown_prompt = render(grown)
        grown_total = count(grown_prompt)
        # A fence token of its own (``render_fenced`` refused the one before) can cost
        # more than the margin. Then the prompt before it is sent, and recorded.
        if most is None or grown_total <= most:
            ctx, prompt, total = grown, grown_prompt, grown_total
            raised = min(target + files_room, ceiling or target + files_room)
            resolved = dataclasses.replace(resolved, prompt_target=raised)
        elif kb_rendered is not None:
            kb_rendered[:] = kb_before

    logger.debug(
        "prompt_budget_ok",
        extra={
            "case_id": case.case_id,
            "provider": provider_name,
            "model": model_name,
            "assembled_tokens": total,
            "prompt_target": resolved.prompt_target,
            "hard_ceiling": ceiling,
            "template_overhead": template_overhead,
        },
    )
    finish(ctx, total, "none")
    return prompt
