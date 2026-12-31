"""Assembles the investigation prompt from its sections within a token budget."""

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from faultmaven.core.investigation.cause_assurance import reported_turn
from faultmaven.core.investigation.kb_push import (
    KB_PROMPT_MAX_ENTRIES,
    kb_entries_rendered,
    prompt_kb_entries,
)
from faultmaven.core.investigation.kb_question import (
    KbLookup,
    render_kb_lookup_block,
    take_over_pushed,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    awaits_answer,
    held_relief_names,
    is_relief_offer,
    registers_by_name,
)
from faultmaven.core.investigation.narration.notices import registration_lead
from faultmaven.core.investigation.narration.prompt_state import (
    MILESTONES_OMITTED,
    MilestoneStatus,
    milestone_status,
)
from faultmaven.core.investigation.problem_status import (
    pending_revision,
    problem_on_hold,
)
from faultmaven.core.investigation.prompts.fence import (
    PromptFence,
    render_fenced,
    reseal,
    split_fenced,
    terminate_dangling,
)
from faultmaven.core.investigation.prompts.templates.tool_text import (
    NO_TOOLS,
    GivenTools,
)
from faultmaven.modules.case.contracts import (
    NOTICE_CUT_MARKER,
    STANDING_JOURNAL_TYPES,
    Case,
    CaseState,
    InvestigationActionType,
    InvestigationStage,
    ProblemStatus,
    is_workaround_downgrade,
    unregistered_reported_changes,
)

from .allocation import SectionAllocation
from .budget import (
    _SECTION_DROPPED_MARKER,
    _SILENT_DROP_MAX_TOKENS,
    EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM,
    KB_MAX_SOLUTION_CHARS,
    STATE_SUMMARY_TURN_THRESHOLD,
    TokenBudget,
    get_token_budget_for_provider,
)
from .causal_graph_block import (
    CAUSAL_GRAPH_MAX_TOKENS,
    _one_line,
    exclusion_record,
    exclusions_reminder,
    fit_lines,
    render_causal_graph,
)
from .entity_highlights import EntityHighlightGroup, _render_entity_highlights
from .evidence import (
    _build_evidence_context,
    _render_problem_context,
)
from .evidence_needs import EVIDENCE_NEEDS_MAX_TOKENS, _build_evidence_needs_block
from .fix_verification_block import (
    build_fix_verification_block,
    cap_fix_verification_block,
)
from .history import _build_compact_history, _build_graduated_history
from .narration_fold import NarrationFold
from .text_shaping import sanitize_user_input

logger = logging.getLogger(__name__)


#: The ``<user_changes>`` block (INV-49, #3039) lists at most this many
#: changes, newest kept, and each description at most this many characters.
USER_CHANGES_MAX = 8
#: What the block names itself as to the narration fold.
_USER_CHANGES = "user changes"
_PENDING_ACTION = "pending action"
USER_CHANGE_DESCRIPTION_CHARS = 300

#: How the model reads a change the user reported making (INV-49). The
#: simulator's wording, extended by the design ruling on #3039.
USER_CHANGES_RULE = (
    "A change the user reports making is a fact of the case, dated to the turn "
    "they reported it: do not ask who made it or whether it was made. It is not "
    "evidence of its effect: what the system shows afterwards still needs a "
    "reading. A state that differs from what that change would produce is "
    "still a question. Data the user labels as read before the change "
    "describes the system before it."
)

#: The standing line that names the registration path once the record holds a
#: cause a fix registers on (INV-49: the engine never promotes a recorded
#: change), after what may be said of that cause (``registration_lead``, #3668):
#: by its ACTION_ID (``registers_by_name``, #3039 R2), else, for a recorded
#: SOLUTION a ref cannot register, the re-proposal.
USER_CHANGES_REGISTER_LINE = (
    "If a change recorded above as not a "
    "fix is the fix of that cause, register it: set solution_accepted with "
    "accepted_action_ref naming its ACTION_ID, and leave accepted_fix_report_quote "
    "unset: its report is on record at its turn."
)
USER_CHANGES_REPROPOSE_LINE = (
    "If a SOLUTION recorded above as not a "
    "fix is the fix of that cause, register it: re-propose it, with its "
    "description unchanged, as a SolutionToAdd and set solution_accepted with "
    "accepted_action_ref new_index_N naming it."
)


def _record_invalidated(fold: NarrationFold, block: str) -> bool:
    """The record's problem is a false alarm, where ``refuse_on_invalidated``
    strips every acceptance (#3388); False with no record."""
    outcome = fold.outcome(block)
    return outcome is not None and outcome.problem.status == ProblemStatus.INVALIDATED


def _record_registers_a_fix(fold: NarrationFold, block: str) -> bool:
    """The outcome record holds a cause a fix registers on, a likely one
    included (M5's gate, not what may be said of the cause:
    ``registration_lead`` says that); False with no record."""
    outcome = fold.outcome(block)
    return outcome is not None and outcome.cause.identification_leg is not None


#: What the ``<withdrawn_fixes>`` block names itself as to the narration
#: fold, and at most how many fixes it lists, the newest (#3382).
_WITHDRAWN_FIXES = "withdrawn fixes"
WITHDRAWN_FIXES_MAX = 3


def _cut_description(action: Any) -> str:
    """An action's description on one line, cut at
    ``USER_CHANGE_DESCRIPTION_CHARS``."""
    text = " ".join((action.description or "").split())
    if len(text) > USER_CHANGE_DESCRIPTION_CHARS:
        text = text[: USER_CHANGE_DESCRIPTION_CHARS - 3] + "..."
    return text


def withdrawn_fixes_block(case: Case, fold: NarrationFold) -> str:
    """``<withdrawn_fixes>`` (#3382): every fix a ref registers by name
    (``registers_by_name``) not reported carried out on itself, so its
    ACTION_ID is in the prompt; a withdrawn or masked one is shown nowhere
    else. The newest ``WITHDRAWN_FIXES_MAX``, by id, turn, cut description
    and when it was withdrawn or downgraded; a route sentence only while the
    problem is on no hold (``problem_on_hold``: a pending revision registers
    nothing by name, a false alarm strips the report)."""
    fixes = [
        a
        for a in case.proposed_actions or []
        if a.reported_done_in_turn is None and registers_by_name(case, a)
    ]
    if not fixes:
        return ""
    shown = fixes[-WITHDRAWN_FIXES_MAX:]
    lines = ["<withdrawn_fixes>"]
    if len(fixes) > len(shown):
        lines.append(f"[... {len(fixes) - len(shown)} earlier omitted ...]")
    for a in shown:
        when = (
            f"withdrawn at turn {a.superseded_in_turn}"
            if a.action_type == InvestigationActionType.SOLUTION
            else "downgraded when proposed"
        )
        lines.append(
            f"- {a.action_id} (proposed turn {a.proposed_in_turn}): "
            f"{_cut_description(a)} — {when}: its root cause was not "
            "established then"
        )
    if not problem_on_hold(case):
        lines.append(
            f"{registration_lead(fold.outcome(_WITHDRAWN_FIXES))}: naming one's "
            "ACTION_ID in "
            "accepted_action_ref, with solution_accepted, when the user reports "
            "carrying it out registers it as the fix."
            if _record_registers_a_fix(fold, _WITHDRAWN_FIXES)
            else "Naming one's ACTION_ID in accepted_action_ref, with "
            "solution_accepted, when the user reports carrying it out records "
            "the report (<user_changes>); it registers no fix until the root "
            "cause is established."
        )
    lines.append("</withdrawn_fixes>")
    return "\n".join(lines)


def _if_carried_out(case: Case, action: Any, fold: NarrationFold) -> str:
    """The ``<pending_action>`` cue for a downgraded action (INV-49): how a
    report of carrying it out is put on record. A downgraded workaround is
    reported through ``mitigation_accepted``; a downgraded fix by naming it,
    which registers it once the record holds a cause M5 licenses (#3039 R2)
    and records it, registering nothing, until then. No cue on a false alarm:
    ``refuse_on_invalidated`` strips both answers (#3388)."""
    if _record_invalidated(fold, _PENDING_ACTION):
        return ""
    if is_workaround_downgrade(action):
        return (
            "IF_CARRIED_OUT: set mitigation_accepted when the user reports "
            "carrying this out: the report is recorded as carried out "
            "(<user_changes>); it registers no mitigation\n"
        )
    if registers_by_name(case, action) and _record_registers_a_fix(
        fold, _PENDING_ACTION
    ):
        lead = registration_lead(fold.outcome(_PENDING_ACTION))
        return (
            f"IF_CARRIED_OUT: {lead[0].lower()}{lead[1:]}: when the user "
            "reports carrying this out, set solution_accepted, with "
            f"accepted_action_ref: {action.action_id}, which registers it as "
            "the fix\n"
        )
    return (
        "IF_CARRIED_OUT: set solution_accepted, with "
        f"accepted_action_ref: {action.action_id}, when the user reports "
        "carrying this out: the report is recorded as carried out "
        "(<user_changes>); it registers no fix\n"
    )


def relief_declined_line(case: Case) -> str:
    """RELIEF DECLINED, from the record (#3332), while a decline is on it, no
    relief offer awaits an answer, the mitigation is not accepted and no offer
    was answered unavailable after it (that answered a re-offer the user did
    not decline: the later answer governs, #3425); else "". Names the offer
    declined at that turn, when one was, by its bounded
    description, and by its turn when that is not after the decline's: a
    replay mints at the confirmation turn (#3336)."""
    turn = case.progress.relief_declined_in_turn
    record = case.progress.mitigation
    offers = [a for a in case.proposed_actions or [] if is_relief_offer(a)]
    if (
        turn is None
        or (record is not None and record.accepted)
        or any(awaits_answer(a) for a in offers)
        or any((a.unavailable_in_turn or 0) > turn for a in offers)
    ):
        return ""
    line = f"RELIEF DECLINED: the user declined relief at turn {turn}"
    offer = next((a for a in reversed(offers) if a.declined_in_turn == turn), None)
    if offer is not None:
        text = " ".join(offer.description.split())[:200]
        at = (
            f" at turn {offer.proposed_in_turn}"
            if offer.proposed_in_turn <= turn
            else ""
        )
        line += f", the relief offered{at}: {text}"
    return line


#: The relief answer's cue (#3425), under a displayed relief offer only: the
#: one place the instruction renders, so turns with no relief offer pending
#: carry none of it. RELIEF UNAVAILABLE carries its durable half.
_IF_UNAVAILABLE = (
    "IF_UNAVAILABLE: when the user says they cannot carry this relief out, or "
    "cannot tell whether it is possible, set relief to unavailable. That is not "
    "a decline, and not yet having done it is not unavailable. The offer then "
    "no longer awaits an answer, and a different relief the user can act on "
    "may be offered in the same response.\n"
)


def relief_unavailable_line(case: Case) -> str:
    """RELIEF UNAVAILABLE, from the record (#3425): each relief offer the user
    said they cannot carry out, by its bounded description and turn, so it is
    not offered again; "" when there is none or the mitigation is accepted.
    It says a different relief may still be offered only when no decline is
    on the record after the newest of them: a later decline governs."""
    record = case.progress.mitigation
    offers = [
        a
        for a in case.proposed_actions or []
        if is_relief_offer(a) and a.unavailable_in_turn is not None
    ]
    if not offers or (record is not None and record.accepted):
        return ""
    named = "; ".join(
        f"said at turn {a.unavailable_in_turn}: "
        f"{' '.join(a.description.split())[:200]}"
        for a in offers
    )
    declined = case.progress.relief_declined_in_turn
    newest = max(a.unavailable_in_turn for a in offers)
    may = (
        ""
        if declined is not None and declined > newest
        else "; a different relief the user can act on may still be offered"
    )
    return (
        "RELIEF UNAVAILABLE: the user cannot carry out this relief, so do not "
        f"offer it again{may}: {named}"
    )


def held_relief_line(case: Case) -> str:
    """The relief answers the open revision's bundles hold, in bundle order,
    as held and not on the record (#3336); else ""."""
    revision = pending_revision(case)
    held = [
        f"turn {bundle.turn}: {', '.join(names)}"
        for bundle in (revision.staged if revision is not None else ())
        if (names := held_relief_names(bundle.updates.get("milestones")))
    ]
    if not held:
        return ""
    return (
        f"HELD WITH THE REVISION: {'; '.join(held)}. Not on the record. They are "
        "decided in this order when the user answers the revised statement. Do "
        "not send them again."
    )


def user_changes_block(case: Case, fold: NarrationFold) -> str:
    """``<user_changes>``: every change the user reported carrying out, by
    the turn they reported it (INV-49, #3039).

    A registered fix or mitigation (``accepted``, at the user's earlier
    report of it, ``reported_turn``, else ``accepted_in_turn``) and a change
    recorded but not registered (``reported_done_in_turn``) alike. A
    recorded change whose fix registered later is listed once, as
    registered, at its report turn (#3039 R2). Read from the field, never
    the state: a recorded DIAGNOSTIC may since have been superseded
    (``_retire_shadowed_diagnostic_asks``).
    Informational: no gate reads it. Empty when the user reported none.
    Whether the cause is identified is the outcome record's
    (``fold.outcome``); with no record, the register line is left out."""
    registered = [
        a
        for a in case.proposed_actions or []
        if a.state == "accepted" and a.accepted_in_turn is not None
    ]
    recorded = unregistered_reported_changes(case)
    rows = sorted(
        [(reported_turn(case, a) or a.accepted_in_turn, a, True) for a in registered]
        + [(a.reported_done_in_turn, a, False) for a in recorded],
        key=lambda row: row[0],
    )
    if not rows:
        return ""
    omitted = max(0, len(rows) - USER_CHANGES_MAX)
    lines = [
        "<user_changes>",
        "Actions the user reported carrying out (engine record):",
    ]
    if omitted:
        lines.append(f"[... {omitted} earlier actions omitted ...]")
    for turn, action, is_registered in rows[omitted:]:
        text = _cut_description(action)
        if is_registered:
            status = (
                "registered as the mitigation"
                if action.action_type == InvestigationActionType.MITIGATION
                else "registered as the fix"
            )
            if turn != action.accepted_in_turn:
                status += f" at turn {action.accepted_in_turn}"
        elif is_workaround_downgrade(action):
            status = (
                "recorded as carried out; not registered as the mitigation (no "
                "symptom evidence was on record for it)"
            )
        else:
            status = (
                "recorded as carried out; not registered as a fix (its root "
                "cause was not established when it was reported)"
            )
        lines.append(f"- [T{turn}] {action.action_id}: {text} — {status}")
    lines.append(USER_CHANGES_RULE)
    by_name = [
        registers_by_name(case, action)
        for _turn, action, is_registered in rows[omitted:]
        if not is_registered and not is_workaround_downgrade(action)
    ]
    if (
        by_name
        and not _record_invalidated(fold, _USER_CHANGES)
        and _record_registers_a_fix(fold, _USER_CHANGES)
    ):
        lead = registration_lead(fold.outcome(_USER_CHANGES))
        if any(by_name):
            lines.append(f"{lead}. {USER_CHANGES_REGISTER_LINE}")
        if not all(by_name):
            lines.append(f"{lead}. {USER_CHANGES_REPROPOSE_LINE}")
    lines.append("</user_changes>")
    return "\n".join(lines)


# =============================================================================
# Priority-greedy budget allocator (the token-budget allocation model).
# See docs/architecture/investigation-engine/prompt-token-budget-allocation.md
# =============================================================================
def _cap_text_tokens(
    text: str,
    max_tokens: int,
    provider_name: Optional[str],
    model_name: Optional[str],
) -> str:
    """Bound a reserved item to ``max_tokens`` (truncate with a marker)."""
    if not text:
        return text
    tb = TokenBudget(max_tokens, provider_name=provider_name, model_name=model_name)
    return tb.use(text)


#: Fallbacks when settings are unavailable. Named once each, because the caps
#: are read at two altitudes: ``build_investigation_context`` applies them
#: before the fence, and ``_allocate_sections`` counts the result.
_USER_MESSAGE_CAP_FALLBACK = 4000
_SYSTEM_FEEDBACK_CAP_FALLBACK = 1500


def _prompt_budget_cap(field: str, fallback: int) -> int:
    """``prompt_budget.<field>``, or ``fallback`` when settings are unavailable."""
    try:
        from faultmaven.config.settings import get_settings

        return getattr(get_settings().prompt_budget, field)
    except Exception:
        return fallback


def _user_message_cap() -> int:
    return _prompt_budget_cap("user_message_max_tokens", _USER_MESSAGE_CAP_FALLBACK)


def _system_feedback_cap() -> int:
    return _prompt_budget_cap(
        "system_feedback_max_tokens", _SYSTEM_FEEDBACK_CAP_FALLBACK
    )


def _shrink_fenced_tail(fenced: str, alloc: int, budget: "TokenBudget") -> str:
    """Shrink a fenced block to ``alloc`` tokens, keeping its BODY's tail.

    The conversation section is the one variable section whose value is at its
    END — the latest turn — so it is sized with ``keep="tail"``. Cutting the
    RENDERED element that way removes its opening delimiter, and below the ~40
    characters of the CLOSING delimiter it removes that too, at which point
    neither is intact and ``reseal`` can only drop the section (#1256 review).
    That drop is the worst possible outcome here: it violates
    ``_truncate_to``'s INV-4 ("never silently dropped") and it takes the most
    recent turn with it, under exactly the budget pressure where continuity
    matters most.

    So the delimiters are reserved FIRST and the remaining allotment buys body.
    Both are then present by construction rather than by repair, and the
    content gets the room the delimiters were otherwise consuming.

    ``terminate_dangling`` is re-applied because the surviving tail is a
    different string from the body the fence terminated. Cutting the HEAD can
    only remove a ``<``, never add one, so this is only ever a no-op or a
    correction — never a new hole.
    """
    parts = split_fenced(fenced)
    if parts is None:  # not a fenced element — size it as an ordinary section
        return budget._truncate_to(fenced, alloc, keep="tail")
    opening, body, closing = parts
    room = alloc - budget.count(opening) - budget.count(closing)
    if room <= _SILENT_DROP_MAX_TOKENS:
        # No room for even a token of body. Emit the same non-silent marker
        # ``_truncate_to`` would, rather than a pair of empty delimiters or
        # nothing at all: it carries no caller bytes and no fenced delimiter,
        # so there is nothing to forge with and nothing to absorb.
        return _SECTION_DROPPED_MARKER
    kept = budget._truncate_to(body, room, keep="tail")
    if not kept:
        return _SECTION_DROPPED_MARKER
    return f"{opening}\n{terminate_dangling(kept)}\n{closing}"


#: The narrative types kept first when the journal is cut; the rest
#: (milestones) after them. Standing entries lead (#3413).
_HIGH_SIGNAL = frozenset({"decision", "finding", "ruled_out"})


def journal_keep_order(journal: list) -> list:
    """Newest first within rank: standing entries, the high-signal narrative
    types, the rest."""
    newest_first = sorted(journal, key=lambda e: -e.turn)
    return sorted(
        newest_first,
        key=lambda e: (
            0
            if e.entry_type in STANDING_JOURNAL_TYPES
            else 1 if e.entry_type in _HIGH_SIGNAL else 2
        ),
    )


def _journal_line(e) -> str:
    return f"[T{e.turn}] {e.entry_type.upper()}: {e.content}\n"


def _render_entries(tag: str, entries: list, omitted: int = 0) -> str:
    if not entries:
        return ""
    lines = "".join(_journal_line(e) for e in sorted(entries, key=lambda e: e.turn))
    elided = f"[... {omitted} entries omitted ...]\n" if omitted else ""
    return f"<{tag}>\n{elided}{lines}</{tag}>"


def _render_journal(entries: list, omitted: int = 0) -> str:
    return _render_entries("investigation_journal", entries, omitted)


#: A dropped journal keeps its element, so it cannot read as an absent (empty)
#: one, which the change question's rule treats differently (#3322).
_JOURNAL_DROPPED = (
    f"<investigation_journal>\n{_SECTION_DROPPED_MARKER}\n</investigation_journal>"
)


def _cut_entries(tag: str, entries: list, alloc: int, budget: "TokenBudget") -> str:
    """``entries``, in keep order, up to the first that does not fit; "" if
    none does."""
    kept = _kept_entries(tag, entries, alloc, budget)
    return _render_entries(tag, kept, len(entries) - len(kept))


def _kept_entries(tag: str, entries: list, alloc: int, budget: "TokenBudget") -> list:
    """The entries ``_cut_entries`` renders."""
    room = alloc - budget.count(_render_entries(tag, entries[:1], len(entries)))
    room += budget.count(_journal_line(entries[0]))
    kept: list = []
    for entry in journal_keep_order(entries):
        room -= budget.count(_journal_line(entry))
        if room < 0:
            break
        kept.append(entry)
    # Line counts are near-additive; the whole is what must fit.
    while (
        kept
        and budget.count(_render_entries(tag, kept, len(entries) - len(kept))) > alloc
    ):
        kept.pop()
    return kept


def _journal_cap() -> int:
    return _prompt_budget_cap("journal_max_tokens", 1500)


def narrative_journal(journal: list) -> list:
    """The entries that are not standing: the journal's narrative part."""
    return [e for e in journal if e.entry_type not in STANDING_JOURNAL_TYPES]


def standing_facts_block(
    journal: list,
    cap: int,
    budget: "TokenBudget",
    allocation: Optional[SectionAllocation] = None,
) -> str:
    """The journal's standing entries (``STANDING_JOURNAL_TYPES``) as
    ``<standing_facts>``, a reserved section (#3413).

    A standing entry is the only record of a refusal, a check that cannot run
    here, or what the user said of their constraints and answers, so it is cut
    by its own bound alone, never by another section: the journal cap, whose
    remainder is the narrative journal's. Past the cap, whole entries newest
    first, with the journal's omission marker; when not one fits, the marker
    alone, so a cut section never reads as an absent one. ``allocation``,
    when given, records the entries and the cut (#3411).
    """
    standing = [e for e in journal if e.entry_type in STANDING_JOURNAL_TYPES]
    whole = _render_entries("standing_facts", standing)
    natural = budget.count(whole) if whole else 0
    if allocation is not None:
        allocation.journal_entries += len(standing)
    if natural <= cap:
        return whole
    kept = _kept_entries("standing_facts", standing, cap, budget)
    rendered = _render_entries("standing_facts", kept, len(standing) - len(kept)) or (
        f"<standing_facts>\n[... {len(standing)} entries omitted ...]\n"
        "</standing_facts>"
    )
    if allocation is not None:
        shown = {id(e) for e in kept}
        allocation.omit(e for e in standing if id(e) not in shown)
        size = budget.count(rendered)
        allocation.offer(
            "standing_facts", natural=natural, allotted=cap, rendered=size, own_cap=cap
        )
    return rendered


_JOURNAL_OPEN = "<investigation_journal>\n"
_JOURNAL_CLOSE = "</investigation_journal>"


def _journal_tail(text: str, alloc: int, budget: "TokenBudget") -> str:
    """The newest end of a rendered journal no whole entry of which fits,
    inside its element: the delimiters are reserved first, so the fragment
    never loses its opening tag; ``_JOURNAL_DROPPED`` when no body fits."""
    body = text[len(_JOURNAL_OPEN) : -len(_JOURNAL_CLOSE)]
    room = alloc - budget.count(_JOURNAL_OPEN) - budget.count(_JOURNAL_CLOSE)
    kept = (
        budget._truncate_to(body, room, keep="tail")
        if room > _SILENT_DROP_MAX_TOKENS
        else ""
    )
    if not kept:
        return _JOURNAL_DROPPED
    return f"{_JOURNAL_OPEN}{kept.rstrip(chr(10))}\n{_JOURNAL_CLOSE}"


def _evidence_fraction() -> float:
    """The evidence section's share of the section budget."""
    try:
        from faultmaven.config.settings import get_settings

        return get_settings().investigation_context.evidence_budget_fraction
    except Exception:
        return 0.6


def _reserved_texts(
    *,
    identity: str,
    core_context: str,
    milestones_str: str,
    inquiry_state_str: str,
    pending_action_str: str,
    feedback_str: str,
    exclusions_str: str,
    fix_verification_str: str,
    hypothesis_str: str,
    evidence_needs_str: str,
    conclusion_str: str,
    standing_str: str,
    user_message_block: str,
    kb_lookup_str: str,
    budget: "TokenBudget",
) -> Dict[str, str]:
    """The reserved sections, by section key, in the order
    ``_allocate_sections`` reserves them; the evidence allotment is sized from
    the same texts (#3252 review).

    ``user_message_block`` arrives already capped AND already fenced (the cap
    runs before the fence in ``build_investigation_context``, or it would cut
    the rendered element), and ``feedback_str`` arrives bounded to its cap by
    whole notices (``system_feedback_block``, #2499), so both are only counted.
    ``exclusions`` is its own section, not appended to the feedback (#1911):
    the feedback budget drops notices from the tail and would drop the reminder
    first, and a notice ending mid-tag would absorb it; bounded at
    MAX_NAMED_EXCLUSIONS ids and two fixed sentences. ``fix_verification`` is
    reserved within its own fixed budget (#1906 D7), not a floor-0 variable
    section, which pressure would drop first. ``hypotheses`` (the causal
    graph, or a later stage's standing hypotheses) is the turn's id surface,
    the ids the schema lets the model write against, reserved within
    ``CAUSAL_GRAPH_MAX_TOKENS`` and capped when rendered (#3395).
    ``evidence_needs`` carries the need and re-check ids the model updates by
    id, reserved within ``EVIDENCE_NEEDS_MAX_TOKENS`` the same way.
    ``working_conclusion`` is reserved within ``WORKING_CONCLUSION_MAX_TOKENS``
    (#3405): below the conversation it was cut on late turns, and it is
    bounded small.
    ``standing_facts`` is reserved within the journal cap (#3413): a standing
    entry has no other home, so no other section may cut it.
    ``kb_lookup`` answers what the
    user asked this turn; bounded by construction (three excerpts of at most
    KB_QUESTION_EXCERPT_CHARS and a few titles).
    """
    return {
        "identity": identity,
        "core_context": core_context,
        "milestones": milestones_str,
        "inquiry_state": inquiry_state_str,
        "pending_action": pending_action_str,
        "system_feedback": feedback_str,
        "exclusions": exclusions_str,
        "fix_verification": cap_fix_verification_block(fix_verification_str, budget),
        "hypotheses": hypothesis_str,
        "evidence_needs": evidence_needs_str,
        "working_conclusion": conclusion_str,
        "standing_facts": standing_str,
        "user_message": user_message_block,
        "kb_lookup": kb_lookup_str,
    }


def _min_viable_tokens() -> int:
    """``PROMPT_MIN_VIABLE_TOKENS``: the starvation trigger's bar (§7)."""
    try:
        from faultmaven.config.settings import get_settings

        return get_settings().prompt_budget.min_viable_tokens
    except Exception:
        return 1500


def _evidence_bounds(section_budget: int, compact_tokens: int) -> Tuple[int, int]:
    """The evidence block's two bounds in tokens, the one statement of them
    that the renderer fits to and the allocator grants (#3252 review):

    - the cap: its fraction of the section budget, and no more than pass B
      can grant beside the conversation's compact floor, which pass A
      reserves before evidence's extra;
    - the head limit, for this turn's files: what leaves the conversation its
      compact render, up to ``min_viable`` less one item, the continuity the
      starvation trigger counts on (§7).

    Neither under one item (INV-1), nor over the section budget, all that
    pass A can grant."""
    item = EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM // 4
    continuity = min(compact_tokens, max(0, _min_viable_tokens() - item))
    cap = min(
        int(section_budget * _evidence_fraction()),
        section_budget - min(compact_tokens, section_budget),
    )
    return (
        min(section_budget, max(item, cap)),
        min(section_budget, max(item, section_budget - continuity)),
    )


def _allocate_sections(
    *,
    budget: "TokenBudget",
    case: Case,
    # reserved (bounded, never trimmed)
    identity: str,
    core_context: str,
    milestones_str: str,
    inquiry_state_str: str,
    pending_action_str: str,
    user_message_block: str,
    feedback_str: str,
    exclusions_str: str,
    # the turn's id surface, capped when rendered (#3395)
    hypothesis_str: str,
    evidence_needs_str: str,
    # reserved within its own cap (#3405)
    conclusion_str: str,
    # reserved within the journal cap, cut by it alone (#3413)
    standing_str: str,
    # variable sections (priority order is fixed below)
    evidence_str: str,
    graduated_history: str,
    compact_history: str,
    journal_str: str,
    kb_str: str,
    entity_highlights_str: str,
    # reserved, with a fixed budget of its own (#1906 D7)
    fix_verification_str: str = "",
    # reserved: bounded by construction (kb_question.py)
    kb_lookup_str: str = "",
    trimmed_history: str = "",  # its newest reply smart-truncated (#2101)
    # the length of evidence_str's head that holds this turn's files (#3252)
    evidence_head_chars: int = 0,
    # variable, after KB: the non-tool fallback's tool results (#3253)
    tool_results_str: str = "",
    # tokens of the budget that are theirs alone (#3625)
    tool_results_room: int = 0,
    # the tokens the evidence renderer left out for budget (#3411)
    evidence_withheld: int = 0,
    allocation: Optional[SectionAllocation] = None,
) -> Dict[str, str]:
    """Priority-greedy allocation of ``budget`` across the prompt sections.

    Reserve first (bounded), then two passes over the variable sections in
    strict priority order: pass A grants each its floor, pass B grows each up to
    its cap with the remaining budget (sequential, not proportional). Continuity
    is guaranteed by the conversation floor (its lowest fidelity, the compact
    history, always carries the latest turn); INV-1 (current-turn upload) is
    guaranteed by evidence's floor + its internal current-turn render.

    ``allocation``, when given, records each section the build squeezed and
    the journal entries it left out (#3411).
    """
    from faultmaven.config.settings import get_settings

    try:
        conversation_cap = get_settings().prompt_budget.conversation_history_max_tokens
    except Exception:
        conversation_cap = 8000
    # The narrative journal has what the standing facts leave of the cap.
    journal_cap = max(0, _journal_cap() - budget.count(standing_str))
    narrative = narrative_journal(case.investigation_journal or [])

    ctx: Dict[str, str] = {}

    # --- 1. Reserve (bounded, always present, counted first) ---
    def _reserve(text: str) -> str:
        if text:
            budget.used_tokens += budget.count(text)
        return text

    for key, text in _reserved_texts(
        identity=identity,
        core_context=core_context,
        milestones_str=milestones_str,
        inquiry_state_str=inquiry_state_str,
        pending_action_str=pending_action_str,
        feedback_str=feedback_str,
        exclusions_str=exclusions_str,
        fix_verification_str=fix_verification_str,
        hypothesis_str=hypothesis_str,
        evidence_needs_str=evidence_needs_str,
        conclusion_str=conclusion_str,
        standing_str=standing_str,
        user_message_block=user_message_block,
        kb_lookup_str=kb_lookup_str,
        budget=budget,
    ).items():
        ctx[key] = _reserve(text)

    reserve_tokens = budget.used_tokens
    section_budget = max(0, budget.limit_tokens - reserve_tokens - tool_results_room)

    # --- 2. Section sizes, measured ONCE and reused (no re-tokenization) ---
    # Conversation has three fidelities, all sized here: graduated, graduated with
    # its newest reply smart-truncated, and compact (always has the latest turn);
    # pass B picks the largest that fits and, when it must truncate, keeps the
    # TAIL (newest turns).
    graduated_tokens = budget.count(graduated_history)
    compact_tokens = budget.count(compact_history)
    trimmed_tokens = budget.count(trimmed_history) if trimmed_history else 0
    evidence_tokens = budget.count(evidence_str) if evidence_str else 0
    # Evidence, granted FIRST in pass A (priority #1). The renderer fitted the
    # block to these same bounds, in this budget's own counts, so it is not
    # cut here while the head limit holds its envelope and a marker of counts:
    # its floor is the head holding this turn's files, and when the block is
    # past the cap (this turn's files and the ids naming those left out put it
    # there), the whole block, which the renderer kept within the head limit
    # (#3252).
    evidence_cap, head_limit = _evidence_bounds(section_budget, compact_tokens)
    evidence_head = evidence_str[:evidence_head_chars]
    head_tokens = budget.count(evidence_head) if evidence_head else 0
    evidence_floor = max(
        EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM // 4, min(head_tokens, head_limit)
    )
    if evidence_tokens > evidence_cap:
        evidence_floor = max(evidence_floor, head_limit)
    evidence_floor = min(evidence_tokens, evidence_floor)

    # (key, text, size, floor, cap) in PRIORITY order. Conversation uses the
    # graduated size for sizing; its floor is the compact size (continuity).
    variable = [
        (
            "evidence",
            evidence_str,
            evidence_tokens,
            evidence_floor,
            max(evidence_cap, evidence_floor),
        ),
        (
            "conversation_history",
            graduated_history,
            graduated_tokens,
            min(compact_tokens, section_budget),
            # Bounded cap (§5.1): must not default to the whole section_budget or
            # verbose history starves the journal and KB below it. Kept at
            # least as large as the continuity floor so the compact-history floor
            # is never capped below itself.
            max(
                min(compact_tokens, section_budget),
                min(section_budget, conversation_cap),
            ),
        ),
        (
            "investigation_journal",
            journal_str,
            budget.count(journal_str),
            0,
            journal_cap,
        ),
        ("kb_results", kb_str, budget.count(kb_str), 0, section_budget),
        # What this turn's tools returned before tool calling failed (#3253):
        # after the case's own state, which the fallback's answer updates, so
        # it never displaces it. Head-cut, newest first.
        (
            "tool_results",
            tool_results_str,
            budget.count(tool_results_str),
            0,
            section_budget + tool_results_room,
        ),
        (
            "entity_highlights",
            entity_highlights_str,
            budget.count(entity_highlights_str),
            0,
            section_budget,
        ),
    ]

    def fidelity(limit: int) -> Tuple[Optional[str], int]:
        """The largest conversation fidelity within ``limit`` and its size;
        ``(None, limit)`` when even the compact one must be cut."""
        if limit >= graduated_tokens:
            return graduated_history, graduated_tokens
        if trimmed_history and limit >= trimmed_tokens:
            return trimmed_history, trimmed_tokens
        if limit >= compact_tokens:
            return compact_history, compact_tokens
        return None, limit

    # What a section's own cap lets it render, apart from the budget: a cut it
    # alone makes is not target pressure (#3411). The conversation renders a
    # fidelity, not a size, so its bound is the fidelity its cap admits.
    own_caps = {
        "conversation_history": fidelity(conversation_cap)[1],
        "investigation_journal": journal_cap,
    }
    journal_kept = narrative  # the narrative entries the journal renders

    # Pass A — pre-reserve floors (highest priority first, while budget remains)
    reserved_floor: Dict[str, int] = {}
    remaining = section_budget
    for key, _text, size, floor, _cap in variable:
        grant = min(floor, size, remaining)
        reserved_floor[key] = grant
        remaining -= grant
    # Their own room is not taken from the sections above (#3625).
    reserved_floor["tool_results"] = tool_results_room

    # Pass B — strict-priority sequential greedy fill up to each cap
    for key, text, size, _floor, cap in variable:
        want = min(size, cap)
        floor_grant = min(reserved_floor[key], size)
        take_extra = min(max(0, want - floor_grant), remaining)
        alloc = floor_grant + take_extra
        remaining -= take_extra

        if key == "conversation_history":
            # Continuity: pick the largest fidelity that fits; if even compact
            # must be cut, keep the TAIL (latest turns are at the end).
            if alloc <= 0:
                rendered = ""
            else:
                rendered = fidelity(alloc)[0]
                if rendered is None:
                    rendered = _shrink_fenced_tail(compact_history, alloc, budget)
        elif not text or alloc <= 0:
            rendered = ""
            journal_kept = [] if key == "investigation_journal" else journal_kept
        elif size <= alloc:
            rendered = text
        elif key == "investigation_journal":
            kept = _kept_entries("investigation_journal", narrative, alloc, budget)
            journal_kept = kept
            rendered = _render_entries(
                "investigation_journal", kept, len(narrative) - len(kept)
            ) or _journal_tail(text, alloc, budget)
        else:
            if key == "evidence":
                # Unreachable while the renderer fits the block to
                # ``_evidence_bounds``; the cut below is the net (#3252).
                logger.warning(
                    "Evidence block cut by the allocator: %d tokens into %d",
                    size,
                    alloc,
                )
            # The variable sections cut here (KB, tool results, entity
            # highlights) are rank-ordered best-first, so the head is kept; the
            # journal keeps its newest end above (``_journal_tail``).
            rendered = budget._truncate_to(text, alloc, keep="head")
            # A fenced section loses its CLOSING delimiter and its terminator
            # to head truncation, which reopens #1217 downstream of every
            # check that would have caught it — see :func:`reseal`. Re-closing
            # costs a few tokens over ``alloc``; the whole-prompt accountant's
            # margin absorbs that, and the recount below keeps the running
            # total honest.
            rendered = reseal(rendered, text)

        has_content = bool(
            (graduated_history or compact_history)
            if key == "conversation_history"
            else text
        )
        if has_content and not rendered:
            # INV-4, keyed on the OUTCOME (#610): a section that had content
            # and rendered as nothing carries a marker, whatever emptied it.
            # Three things can, and a threshold would have to predict all of
            # them: an allotment of 0 (pass B had nothing left);
            # ``_truncate_to`` below its floor (it cannot fit even its marker
            # at <= 2 tokens, so returns ""); and ``reseal`` refusing a head
            # cut that landed inside a fenced section's OPENING delimiter —
            # which, for a section with a preamble before its fenced element
            # (``entity_highlights``), is every allotment up to the preamble
            # plus the opening tag, dozens of tokens, not two. The sections
            # that reach these states under a small target include the
            # journal, which absent and unmarked reads as "none exists".
            #
            # The marker is ``_truncate_to``'s own bare ``[...]``, carrying no
            # caller bytes and no delimiter. Charged to the margin, not to
            # ``remaining``: a section ends up empty only when its allotment
            # could not hold its content, so there is nothing to take the
            # marker's tokens from. 1-2 tokens per section (measured; the
            # journal's element, below, 13), under 30 across all six, against
            # ``overhead_margin_tokens`` (256);
            # ``used_tokens`` below counts them, so the running total stays
            # honest. The tool results' marker is then replaced by
            # ``GATHERED_RESULTS_DROPPED`` (about 25 tokens, uncounted), which
            # the margin also absorbs.
            rendered = _SECTION_DROPPED_MARKER
        if key == "investigation_journal" and rendered == _SECTION_DROPPED_MARKER:
            rendered = _JOURNAL_DROPPED

        ctx[key] = rendered
        # Reuse the known size when the section was admitted whole (no recount).
        if rendered is text:
            used = size
        elif rendered:
            used = budget.count(rendered)
        else:
            used = 0
        budget.used_tokens += used
        if allocation is not None:
            natural = size + (evidence_withheld if key == "evidence" else 0)
            allocation.offer(
                key,
                natural=natural,
                # A fidelity below its allotment is still a cut.
                allotted=used if key == "conversation_history" else alloc,
                rendered=used,
                own_cap=own_caps.get(key),
            )
        # Reclaim any allotment the section didn't consume (e.g. conversation
        # downgraded to a smaller fidelity than its graduated-sized alloc) so it
        # flows down to lower-priority sections instead of being stranded.
        if used < alloc:
            remaining += alloc - used

    if allocation is not None:
        allocation.journal_entries += len(narrative)
        shown = {id(e) for e in journal_kept}
        allocation.omit(e for e in narrative if id(e) not in shown)

    # --- 3. No section may end part-way through a tag (#1254, #1256) ---
    #
    # Forgery and absorption are different questions and only the first is
    # about authorship. Every section below is renderer-, engine- or
    # model-authored, so none of them can FORGE a fenced delimiter — but any of
    # them can SWALLOW one. A section ending in ``<uploaded_file file_id="…``
    # with no ``>`` absorbs whatever comes next in the assembled prompt, and
    # after #1256 what comes next may be ``<conversation_history fence="…">``
    # or ``<user_message fence="…">``: the half-written tag then carries the
    # live token, which is exactly the hole #1254 closed on the fallback.
    #
    # Applied to EVERY section, not to the ones that are adjacent today: a
    # section can render empty, which promotes the one before it to adjacent.
    # ``render_fenced``'s own checks cannot cover this — they run on the fenced
    # parts, before the allocator lays the prompt out. Cost is zero except on
    # the shape that is mid-forgery, and a fenced section that survived
    # ``reseal`` ends in its closing delimiter, so this is a no-op there.
    for _key, _text in list(ctx.items()):
        guarded = terminate_dangling(_text)
        if guarded is not _text:
            ctx[_key] = guarded
            budget.used_tokens += budget.count(guarded) - budget.count(_text)

    return ctx


def _working_hypotheses(
    case: Case, standing: list, count: Callable[[str], int], *, verdict: bool
) -> str:
    """The condensed ``<working_hypotheses>`` block a later stage shows in
    place of the causal graph: the standing causes it keeps, each with its
    chain's node ids (#3395), then what the record excludes (#1911). The
    exclusions stay in every stage, because a user can question an
    alternative at any point, and the answer must come from the record rather
    than be re-derived. Empty when there is neither. ``verdict`` marks each
    cause VALIDATED (TREATMENT's one validated cause). Reserved with the
    graph, so held to the same cap by whole lines."""
    nodes = case.causal_nodes or {}
    lines = []
    for h in standing:
        chain = [
            nid
            for nid in (h.path or ([h.root_node_id] if h.root_node_id else []))
            if nid in nodes and nodes[nid].node_type.value != "problem"
        ]
        lines.append(
            f"- [{h.hypothesis_id}] {_one_line(h.statement)} "
            f"(Confidence: {h.likelihood * 100:.0f}%"
            + (", VALIDATED)" if verdict else ")")
            + (f" — chain: {', '.join(chain)}" if chain else "")
        )
    exclusions = exclusion_record(case, list_refuted=True)
    if exclusions:
        lines.append(exclusions)
    if not lines:
        return ""
    return fit_lines(
        "<working_hypotheses>\n" + "\n".join(lines) + "\n</working_hypotheses>",
        count,
        CAUSAL_GRAPH_MAX_TOKENS,
    )


def system_feedback_block(
    case: Case,
    guard: Optional[Callable[[str], str]] = None,
    *,
    max_tokens: Optional[int] = None,
    count: Optional[Callable[[str], int]] = None,
) -> str:
    """The previous turn's ``system_notices`` as a prompt block, or ``""``.

    The one reader of the channel, shared by the main prompt and the minimal
    fallback (``templates._fallback_body``), so a turn that degrades to the
    fallback still delivers the notice (#1688). It reads the LAST record only:
    a turn that built no prompt forwards the notice onto its own record
    (``milestone_engine.record_promptless_turn``), so the last record is the
    one carrying whatever no prompt has rendered yet.

    The heading names where the notice came from. Normally that is the
    previous turn. A forwarded copy belongs to an earlier one, and the
    conversation history above ends on the exchanges that carried it, so
    "previous turn" would point the model at the wrong exchange. The walk
    back finds the nearest record that wrote it, stepping over forwarded copies
    and over any record not carrying it, such as a SKIPPED placeholder that
    ``Case.reconcile_turn_sequence`` backfilled for an interrupted turn. A
    forwarded record with no single origin (one that also holds its own turn's
    notices, #3343) is headed "FROM EARLIER TURNS"
    (``error-handling-and-recovery.md``, #1688).

    The notices render whole, in record order (prepended first, then
    chronological), until the next would take the block over ``max_tokens``
    as ``count`` measures it; then one line says how many were omitted. A
    notice is cut only when no whole one fits: the first, head-cut with the
    record's marker (#2499). Without ``max_tokens`` every notice renders.

    ``guard`` wraps the notice text alone; the fallback passes its
    ``_guarded``. Wrapping the finished block instead would put a terminator
    after the block's trailing blank line, on the same line as whatever the
    template renders next.
    """
    last = case.turn_history[-1] if case.turn_history else None
    if last is None or not last.system_notices:
        return ""
    notices = list(last.system_notices)
    if not last.system_feedback_forwarded:
        origin = last
        heading = "IMPORTANT - SYSTEM FEEDBACK FROM PREVIOUS TURN:"
    else:
        origin = next(
            (
                record
                for record in reversed(case.turn_history[:-1])
                if list(record.system_notices) == notices
                and not record.system_feedback_forwarded
            ),
            None,
        )
        source = f"TURN {origin.turn_number}" if origin else "EARLIER TURNS"
        heading = (
            f"IMPORTANT - SYSTEM FEEDBACK FROM {source} (not shown to you until now):"
        )
    from_turn = f"turn {origin.turn_number}" if origin else "earlier turns"
    body = _whole_notices(notices, heading, from_turn, max_tokens, count)
    body = guard(body) if guard else body
    return f"{heading}\n{body}\n\n"


def _omitted_line(omitted: int, from_turn: str) -> str:
    plural = "s" if omitted != 1 else ""
    return f"[{omitted} more notice{plural} from {from_turn} omitted]"


def _head_cut(text: str, room: int, count: Callable[[str], int]) -> str:
    """The longest head of ``text`` that fits ``room`` with the cut marker
    appended, found by bisection on ``count``; the marker alone when nothing
    does."""
    if count(text) <= room:
        return text
    room -= count(NOTICE_CUT_MARKER)
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if count(text[:mid]) <= room:
            low = mid
        else:
            high = mid - 1
    return text[:low] + NOTICE_CUT_MARKER


def _whole_notices(
    notices: Sequence[str],
    heading: str,
    from_turn: str,
    max_tokens: Optional[int],
    count: Optional[Callable[[str], int]],
) -> str:
    """The longest head of ``notices`` that, under ``heading`` and with the
    line naming the rest, fits ``max_tokens``; every notice when there is no
    budget to fit (#2499). The heading and each notice are counted once. When
    even the first notice does not fit, it is head-cut to the room with the
    record's marker: a notice is cut only when no whole one would fit, and
    the block never omits everything."""
    if max_tokens is None or count is None:
        return "\n".join(notices)
    room = max_tokens - count(heading + "\n")
    total = len(notices)
    used, kept = 0, 0
    while kept < total:
        rest = total - kept - 1
        size = count(notices[kept] + "\n")
        line = count(_omitted_line(rest, from_turn)) if rest else 0
        if used + size + line > room:
            break
        used += size
        kept += 1
    if kept == 0:
        rest = total - 1
        line = _omitted_line(rest, from_turn) if rest else ""
        head = _head_cut(notices[0], room - count(line + "\n"), count)
        return f"{head}\n{line}" if rest else head
    body = "\n".join(notices[:kept])
    if kept < total:
        body += "\n" + _omitted_line(total - kept, from_turn)
    return body


#: The working conclusion's own budget inside the reserve (#3405). Engine
#: written from the leading hypothesis, it is at most 166 tokens on the stored
#: cases; over the cap it is re-rendered tighter, never cut.
WORKING_CONCLUSION_MAX_TOKENS = 200
#: The shapes tried in order, the statement whole: reasoning width, ids
#: shown. Then the statement is cut to what the cap leaves, in the budget's
#: own count, so the block fits any cap its frame and NOTE fit, whatever the
#: tokenizer.
_CONCLUSION_RUNGS = ((1000, None), (1000, 5), (0, 5))
#: The widest statement head the cut shape shows, in characters.
_CONCLUSION_STATEMENT_CUT = 300


def _render_working_conclusion(
    case: Case,
    fold: NarrationFold,
    count: Callable[[str], int],
    cap: int = WORKING_CONCLUSION_MAX_TOKENS,
) -> str:
    """``<working_conclusion>`` in the first shape within ``cap`` tokens, or
    ``""``; the bare dropped-section marker when no shape fits a cap the
    assembly lowered. The contest NOTE is never cut: it is what keeps the
    model from anchoring on one of several validated causes."""
    wc = case.working_conclusion
    if not wc:
        return ""
    # §7.1.2 coherence: the working conclusion is the max-likelihood pick
    # over STANDING hypotheses — on a MECE-contested case that is one of
    # several simultaneously-validated exclusive causes, and rendering it
    # unqualified beside the graph block's discrimination ask invites the
    # model to anchor on the pick instead of running the separating test.
    # The contested roots are the record's (#2811 S2b-2a), the same the
    # graph block's notes read; if it cannot be read, CONTEST_OMITTED.
    outcome = fold.outcome(_CONTEST_NOTE)
    note = ""
    if outcome is None:
        note = f"{CONTEST_OMITTED}\n"
    elif outcome.cause.contested_root_ids:
        note = (
            "NOTE: this is ONE of several simultaneously-validated "
            "mutually-exclusive candidate causes (see the causal graph) — "
            "cause identification is HELD; gather DISCRIMINATING evidence "
            "before treating this statement as the cause.\n"
        )
    ids = wc.supporting_evidence_ids

    def shape(statement: str, reasoning: int, shown: Optional[int]) -> str:
        text = f"<working_conclusion>\nSTATEMENT: {statement}\n"
        text += f"CONFIDENCE: {wc.likelihood * 100:.0f}%\n"
        if reasoning:
            text += f"REASONING: {wc.reasoning[:reasoning]}\n"
        if ids and shown == 0:
            text += f"EVIDENCE: {len(ids)} rows\n"
        elif ids:
            more = len(ids) - len(ids[:shown])
            text += f"EVIDENCE: {', '.join(ids[:shown])}"
            text += f" (+{more} more)\n" if more else "\n"
        return text + f"{note}</working_conclusion>"

    for reasoning, shown in _CONCLUSION_RUNGS:
        text = shape(wc.statement, reasoning, shown)
        if count(text) <= cap:
            return text
    # The longest statement head that fits, the ids counted.
    statement = wc.statement
    lo, hi, best = 0, min(len(statement), _CONCLUSION_STATEMENT_CUT), None
    while lo <= hi:
        mid = (lo + hi) // 2
        cut = " [...]" if mid < len(statement) else ""
        text = shape(statement[:mid] + cut, 0, 0)
        if count(text) <= cap:
            lo, best = mid + 1, text
        else:
            hi = mid - 1
    return best if best is not None else _SECTION_DROPPED_MARKER


_MILESTONE_STATUS = "milestone status"
_CONTEST_NOTE = "working conclusion's contest note"

#: The working conclusion's line, in place of its contest NOTE, when the
#: record could not be read this turn (#2811 S2b-2a).
CONTEST_OMITTED = (
    "NOTE: whether other validated causes contest this one could not be read "
    "this turn; do not treat this statement as the identified cause this turn."
)


#: Said before the gathered tool results, outside their fence (#3253).
GATHERED_RESULTS_PREAMBLE = (
    "TOOL RESULTS FROM THIS TURN: what your tools returned, newest first. No "
    "tool is available now; answer from these results and the rest of this "
    "prompt. A knowledge-base or web result is reference material, never "
    "evidence from this case."
)

#: In their place when none of them fit the prompt's budget (#3253).
GATHERED_RESULTS_DROPPED = (
    "TOOL RESULTS FROM THIS TURN: your tools returned results, but none fit "
    "this prompt."
)


def _render_gathered_results(gathered: Sequence[str], fence: PromptFence) -> str:
    """The non-tool fallback's tool results (#3253): one fenced leaf, each
    result numbered in call order and listed newest first, so a head cut drops
    the oldest (the loop's own bound keeps its newest too) and the block
    re-seals whole. No tool is named: this prompt gives none (#1939). Empty
    when nothing was gathered."""
    if not gathered:
        return ""
    body = "\n\n".join(
        f"Result {i}:\n{gathered[i - 1]}" for i in range(len(gathered), 0, -1)
    )
    return f"{GATHERED_RESULTS_PREAMBLE}\n{fence.element('tool_results', body)}"


def _milestone_lines(status: MilestoneStatus, symptom_note: str) -> str:
    """The stage-gate and progress-indicator tags for ``status``;
    ``symptom_note`` qualifies ``- symptom_verified`` with its currency.

    The stage is declared once, by the identity block (``CURRENT_STAGE:
    {enum}``). It used to be repeated here under a display name, so the
    model was told the stage was ``DIAGNOSIS`` and then, lower down, that it
    was ``Investigating`` — one tag name, two vocabularies, reading as
    self-contradiction. The identity block is a reserved section and is never
    trimmed, so dropping this loses no stage information on any path (#1075).
    """
    gates = list(status.gates)
    if status.mitigation_disposition:
        # What the mitigation carries that is not an observation (#2100): a
        # declaration only while it is effective (#3053 S3d-4).
        gates.append(f"mitigation_disposition: {status.mitigation_disposition}")
    lines = ""
    if gates:
        lines += "<stage_gate_milestones>\n"
        for gate in gates:
            lines += f"- {gate}\n"
        lines += "</stage_gate_milestones>\n"
    if not status.indicators:
        return lines + "<progress_indicators>None yet</progress_indicators>"
    lines += "<progress_indicators>\n"
    for indicator in status.indicators:
        note = symptom_note if indicator == "symptom_verified" else ""
        lines += f"- {indicator}{note}\n"
    return lines + "</progress_indicators>"


def _milestone_status_section(fold: NarrationFold) -> str:
    """The milestone status of an INVESTIGATING case, from the record's
    ``milestones_shown`` and effective disposition (#3053 S3d-4), and the
    symptom's currency note (``NarrationFold.currency_note``). If the record
    cannot be read, both tags are the one declared line
    ``MILESTONES_OMITTED``; the failure is logged and counted once per
    assembly (``NarrationFold``). The currency note is read outside that
    guard, as on ``main``: a raise there fails the build."""
    try:
        outcome = fold.outcome(_MILESTONE_STATUS)
        status = None if outcome is None else milestone_status(outcome)
    except Exception:  # noqa: BLE001 — only these lines are lost (#2811)
        fold.fail(_MILESTONE_STATUS)
        status = None
    if status is None:
        return MILESTONES_OMITTED
    note = fold.currency_note() if "symptom_verified" in status.indicators else ""
    return _milestone_lines(status, note)


def build_investigation_context(
    case: Case,
    user_message: str,
    kb_results: Optional[List[Dict[str, Any]]] = None,
    max_tokens: Optional[int] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    use_state_summary: Optional[bool] = None,
    enable_stage_specific_loading: bool = True,
    processing_mode: Optional[str] = None,
    entity_highlight_groups: Optional[Sequence["EntityHighlightGroup"]] = None,
    given_tools: GivenTools = NO_TOOLS,
    kb_rendered: Optional[List[Dict[str, Any]]] = None,
    kb_lookup: Optional[KbLookup] = None,
    narration_fold: Optional[NarrationFold] = None,
    gathered_results: Sequence[str] = (),
    tool_results_room: int = 0,
    evidence_needs_cap: int = EVIDENCE_NEEDS_MAX_TOKENS,
    working_conclusion_cap: int = WORKING_CONCLUSION_MAX_TOKENS,
    user_message_cap: Optional[int] = None,
    allocation: Optional[SectionAllocation] = None,
) -> Dict[str, str]:
    """
    Gather and format context elements within token budget.

    ``allocation``, when given, records what this build cut (#3411).

    ``evidence_needs_cap`` and ``working_conclusion_cap`` are those blocks'
    caps, and ``user_message_cap`` lowers the user message's below its
    setting; the starvation backstop lowers them so each gives way before the
    case does.

    ``gathered_results`` is the text of each result the tool loop's finding
    tools returned before tool calling failed, rendered as
    ``ctx["tool_results"]`` for the non-tool fallback (#3253); empty, as on
    every other build, it renders nothing. ``tool_results_room`` is the part of
    the budget kept for them alone; the other sections are sized without it.

    ``kb_rendered``, when given, is refilled with the KB entries whose header
    survived the section budget in the returned ``kb_results`` text — what the
    turn's ``sources`` report — followed by the entries of ``kb_lookup``'s
    block, which is reserved and so always survives. The template decides
    whether each slot is used; ``get_prompt_for_case`` drops the entries of a
    slot it does not render.

    ``kb_lookup`` is this turn's knowledge-base question lookup
    (``milestone_engine/kb_question.py``), rendered as ``ctx["kb_lookup"]``.

    ``narration_fold`` is the prompt assembly's record, needs pool and fresh
    inputs for the ``<fix_verification>`` and ``<evidence_needs>`` blocks,
    the milestone status, the exclusion rule and the state summary (#2811
    S2b-1a, S2b-1b-ii, S2b-1c-i), and the causal graph's recovery notes and
    the working conclusion's contest NOTE (S2b-2a): one per assembly, so a context built again
    at a tighter budget folds and reads each once; a fresh one per build
    without it.

    **One fence token per assembly (#1228, widened in #1256).**
    ``<problem_context>``, ``<entity_highlights>``, ``<evidence_collected>``,
    ``<conversation_history>`` and ``<user_message>`` are the prompt's
    caller-controlled blocks; all five are rendered inside a single
    :func:`~faultmaven.core.investigation.prompts.fence.render_fenced`, so one
    token governs the prompt and one declaration names it. A token per block
    was rejected: it turns the rule the model must follow from one anchor into
    an N-entry token→block binding table, and it lets content in one block
    forge another block's opening tag with a GENUINE token. See :mod:`.fence`.

    Gap #10: Stage-Specific Context Loading
    - Skip irrelevant sections based on investigation stage
    - Reference: Prompt Engineering Guide Section 11.4

    Args:
        case: Current case
        user_message: User's message this turn
        kb_results: Optional knowledge base search results
        max_tokens: Optional explicit token limit (overrides provider-based calculation)
        provider_name: LLM provider name for dynamic budget calculation
        model_name: LLM model name for fine-grained budget calculation
        use_state_summary: Optional flag to use compact state summary instead of full history
                          (auto-enabled for conversations >15 turns)
        enable_stage_specific_loading: Enable stage-specific context optimization (default: True)
        given_tools: The tool names this turn gives the model (#1939). The
            evidence and entity-highlight blocks name a tool only when it is
            in this set.

    Returns:
        Dictionary of formatted context sections
    """
    # Bound and inspect user input (Gap #9). Its BYTES are untouched — the
    # fence below is what makes them structurally inert (#1256).
    sanitized_input = sanitize_user_input(user_message)
    if sanitized_input.warnings:
        logger.warning(
            f"Input sanitization warnings for case {case.case_id}: {', '.join(sanitized_input.warnings)}"
        )
    user_message_safe = sanitized_input.content

    # Which conversation fidelity the fuller slot renders. Resolved here rather
    # than at the section-build site below because the fenced render needs it.
    if use_state_summary is None:
        use_state_summary = case.current_turn > STATE_SUMMARY_TURN_THRESHOLD

    # The user-message cap runs BEFORE the fence, never after: capping a
    # rendered element would cut its closing delimiter and its terminator.
    capped_user = _cap_text_tokens(
        user_message_safe,
        min(_user_message_cap(), user_message_cap or _user_message_cap()),
        provider_name,
        model_name,
    )

    # Determine token budget (Gap #6: Provider-Specific Limits)
    if max_tokens is None:
        if provider_name:
            max_tokens = get_token_budget_for_provider(provider_name, model_name)
            logger.debug(
                f"Using provider-specific budget: {max_tokens} tokens "
                f"(provider={provider_name}, model={model_name})"
            )
        else:
            max_tokens = 8000  # Default fallback
            logger.debug("Using default budget: 8000 tokens (no provider specified)")

    budget = TokenBudget(
        max_tokens,
        provider_name=provider_name,
        model_name=model_name,
    )

    # 1. Identity & Status (Gap #8: XML tags for better LLM attention)
    #
    # CURRENT_TIME anchors every other timestamp in this prompt. Without it the
    # model has no way to tell a live reading from a stale one — an alert
    # stamped 19:36 is just a number, and "is this still happening?" is not a
    # question it can even ask. It cannot be inferred from the conversation
    # (the model's own sense of "now" is its training cutoff), so it has to be
    # stated. Whether the model may TRUST a symptom is decided by the engine's
    # gates; this only gives it the arithmetic to reason about age at all.
    identity = f"<case_identity>\n"
    identity += f"CURRENT_TIME: {datetime.now(timezone.utc).isoformat()}\n"
    identity += f"CASE_ID: {case.case_id}\n"
    identity += f"STATE: {case.state.value.upper()}\n"
    if case.state == CaseState.INVESTIGATING and case.current_stage:
        identity += f"CURRENT_STAGE: {case.current_stage.value.upper()}\n"
    identity += "</case_identity>"

    # 3. Milestone Status (separated into stage-gate and progress indicators),
    # selected from the case outcome record (#2811 S2b-1c-i).
    if narration_fold is None:
        narration_fold = NarrationFold(case)
    milestones_str = ""
    if case.state == CaseState.INVESTIGATING:
        milestones_str = _milestone_status_section(narration_fold)

    # 4. Evidence Context (Sliding Window)
    # Three-tier system: Tier A (recent data with structural index),
    # Tier B (older data, summary only), Tier C (user text, summary only).
    # Fixes "I don't have access to file content" bug by including
    # structural indexes in the LLM context for recent evidence.
    # The evidence block is fitted in tokens, measured with the budget's own
    # counter piece by piece, to the bounds ``_evidence_bounds`` states and the
    # allocator grants: its cap, and the head limit for this turn's files,
    # from the section budget the reserved sections leave (rendered first,
    # below) beside the conversation's compact floor. What does not fit is
    # named in the block's omitted marker, never cut by the allocator (#3252).
    # --- ONE fence for the whole assembly (#1228, widened in #1256) ---
    # ``<problem_context>``, ``<entity_highlights>``, ``<evidence_collected>``,
    # ``<conversation_history>`` and ``<user_message>`` are the prompt's
    # caller-controlled blocks. They are rendered together under a single
    # ``render_fenced`` so ONE token is live per prompt: the model gets one
    # anchor to read it from, and a forgery in any of them cannot carry a
    # genuine token borrowed from another. The collision corpus is
    # correspondingly the union of every block's channels, so the token is
    # provably absent from every caller-controlled string in the prompt rather
    # than from one block's own.
    #
    # EVERY conversation fidelity is rendered here, because the allocator
    # picks between them by budget AFTER the fence has been verified; a
    # fidelity rendered outside the fence would be the one channel the corpus
    # never saw.
    #
    # The callable may run more than once (a re-mint re-renders), so it must
    # stay pure — which is why the entity rows are FETCHED by the caller and
    # only FORMATTED here.
    _fenced: Dict[str, str] = {}

    def _render_caller_controlled_blocks(fence: PromptFence) -> str:
        _fenced["core_context"] = _render_problem_context(case, fence)
        _fenced["entity_highlights"] = _render_entity_highlights(
            entity_highlight_groups, fence, given_tools
        )
        _fenced["user_message"] = (
            fence.element("user_message", capped_user) if capped_user else ""
        )
        # The query and every runbook title and excerpt are caller-controlled
        # (a personal or team runbook is user text), so the block is fenced
        # with the others.
        _fenced["kb_lookup"] = render_kb_lookup_block(kb_lookup, fence)

        # Conversation history — its fidelities, all fenced. ``floor`` is the
        # compact one, which always carries the latest turn; ``full`` is the
        # graduated transcript, or the SAME compact string once the case is
        # long enough to have switched to the state summary. Named for what
        # they hold rather than for the fidelity they usually hold: calling the
        # upper rung "graduated" while it holds compact content collapses two
        # rungs of the ladder invisibly. Built once and shared in that case, so
        # a re-mint re-renders it once rather than twice.
        _fenced["conversation_floor"] = _build_compact_history(
            case, user_message_safe, fence, narration_fold
        )
        _fenced["conversation_full"] = (
            _fenced["conversation_floor"]
            if use_state_summary
            else _build_graduated_history(case, fence)
        )
        trimmed = not use_state_summary and _build_graduated_history(case, fence, False)
        _fenced["conversation_trimmed"] = trimmed or ""
        reserve = budget.used_tokens + sum(
            budget.count(text)
            for text in _reserved_texts(
                identity=identity,
                core_context=_fenced["core_context"],
                milestones_str=milestones_str,
                inquiry_state_str=inquiry_state_str,
                pending_action_str=pending_action_str,
                feedback_str=feedback_str,
                exclusions_str=exclusions_str,
                fix_verification_str=fix_verification_str,
                hypothesis_str=hypothesis_str,
                evidence_needs_str=evidence_needs_str,
                conclusion_str=conclusion_str,
                standing_str=standing_str,
                user_message_block=_fenced["user_message"],
                kb_lookup_str=_fenced["kb_lookup"],
                budget=budget,
            ).values()
            if text
        )
        token_budget, head_limit = _evidence_bounds(
            max(0, budget.limit_tokens - reserve - tool_results_room),
            budget.count(_fenced["conversation_floor"]),
        )
        evidence_head.clear()
        evidence_withheld.clear()
        _fenced["evidence"] = _build_evidence_context(
            case,
            processing_mode=processing_mode,
            user_query=user_message_safe,
            provider_name=provider_name,
            model_name=model_name,
            token_budget=token_budget,
            given_tools=given_tools,
            fence=fence,
            current_turn_head=evidence_head,
            head_limit=head_limit,
            # Measured piece by piece, the allocator measures the whole: one
            # token a piece covers a merge across a seam.
            measure=lambda text: budget.count(text) + 1,
            withheld=evidence_withheld,
        )
        # Tool output is file and web content (#3253).
        _fenced["tool_results"] = _render_gathered_results(gathered_results, fence)
        # Checked as one corpus; the parts are what the templates interpolate.
        return "\n\n".join(part for part in _fenced.values() if part)

    evidence_head: List[int] = []
    evidence_withheld: List[int] = []

    # 5. Causal graph (hypotheses ARE chains, methodology M3).
    # Rendered by _build_causal_graph_block — see its docstring for the
    # node-identity-loop rationale (render ids back so the LLM extends rather
    # than re-emits) — within its own reserved budget, ids kept (#3395). The
    # stage-specific loading below REPLACES it with a condensed
    # <working_hypotheses> block in MITIGATION and TREATMENT. Only the
    # INVESTIGATING template shows it, so no other state reserves it.
    hypothesis_str = (
        render_causal_graph(case, narration_fold, budget.count)
        if case.state == CaseState.INVESTIGATING
        else ""
    )

    # 5a. Investigation Journal (durable long-term memory)
    # Compact, append-only record of key findings, decisions, and context.
    journal_str = _render_journal(narrative_journal(case.investigation_journal or []))
    # Reserved only where the template renders it (the investigating one).
    standing_str = (
        standing_facts_block(
            case.investigation_journal or [], _journal_cap(), budget, allocation
        )
        if case.state == CaseState.INVESTIGATING
        else ""
    )

    # 5b. Working Conclusion (durable case-level understanding), reserved
    # within its cap (#3405); only the investigating template shows it.
    conclusion_str = (
        _render_working_conclusion(
            case, narration_fold, budget.count, working_conclusion_cap
        )
        if case.state == CaseState.INVESTIGATING
        else ""
    )

    # 5c. Pending ProposedAction (Framework §4.1: LLM needs this to detect compliance)
    # Selection (INV-33): prefer the newest COMPLIANCE-BEARING pending action (a
    # SOLUTION or MITIGATION carries a MILESTONE_TO_SET and drives a stage
    # transition) over a bare DIAGNOSTIC ask. Since the zone-exit de-absolutization
    # lets the model raise a parallel diagnostic while a fix is still pending, a
    # plain newest-pending pick would let that diagnostic mask the fix's
    # solution_accepted cue and stall the TREATMENT transition on the post-fix
    # reply. A DIAGNOSTIC (no compliance gate) surfaces only when nothing
    # compliance-bearing stands pending.
    # A change the user already reported carrying out is not pending, whatever
    # its state (INV-49): it renders in <user_changes> instead.
    pending_action_str = ""
    if case.proposed_actions:
        pending = [a for a in case.proposed_actions if awaits_answer(a)]
        compliance_bearing = [
            a
            for a in pending
            if a.action_type
            in (InvestigationActionType.SOLUTION, InvestigationActionType.MITIGATION)
        ]
        action = (compliance_bearing or pending)[-1] if pending else None
        if action is not None:
            action_type_upper = action.action_type.value.upper()
            pending_action_str = "<pending_action>\n"
            pending_action_str += f"ACTION_ID: {action.action_id}\n"
            pending_action_str += f"ACTION_TYPE: {action_type_upper}\n"
            pending_action_str += f"DESCRIPTION: {action.description}\n"
            if action.commands:
                pending_action_str += "COMMANDS:\n"
                for cmd in action.commands:
                    pending_action_str += f"  - {cmd}\n"
            pending_action_str += f"PROPOSED_IN_TURN: {action.proposed_in_turn}\n"
            # Map action type → milestone so the LLM knows exactly what to set
            if action_type_upper == "MITIGATION":
                pending_action_str += (
                    "MILESTONE_TO_SET: mitigation_accepted (set True when user "
                    "submits results of executing this mitigation)\n"
                )
            elif action_type_upper == "SOLUTION":
                # Named by its id (#2105): after a first fix is registered, an
                # acceptance registers only the fix it names.
                pending_action_str += (
                    "MILESTONE_TO_SET: solution_accepted, with "
                    f"accepted_action_ref: {action.action_id} (set when user "
                    "submits results of executing this solution)\n"
                )
            # Surface engine-issued downgrade reason if present so the
            # LLM understands why its intent was rewritten and can
            # recover on this turn (e.g. by gathering the missing
            # evidence and re-proposing).
            elif action_type_upper == "DIAGNOSTIC":
                # INV-49: a report of carrying it out is recorded, not lost;
                # the cue names the path that also registers what can.
                pending_action_str += _if_carried_out(case, action, narration_fold)
            if getattr(action, "downgrade_reason", None):
                pending_action_str += f"ENGINE_NOTE: {action.downgrade_reason}\n"
            if is_relief_offer(action):
                pending_action_str += _IF_UNAVAILABLE
            pending_action_str += "</pending_action>"
    declined, held = relief_declined_line(case), held_relief_line(case)
    unavailable = relief_unavailable_line(case)
    withdrawn = withdrawn_fixes_block(case, narration_fold)
    pending_action_str = "\n".join(
        filter(None, [pending_action_str, declined, unavailable, held, withdrawn])
    )
    changes = user_changes_block(case, narration_fold)
    if changes:
        pending_action_str = (
            f"{changes}\n\n{pending_action_str}" if pending_action_str else changes
        )

    # 6. Conversation History — rendered inside the shared fence above, in two
    # modes:
    # - State Summary (>15 turns): Minimal summary + last turn only
    # - Graduated History (≤15 turns): Recent turns verbatim, older summarized
    # The state-summary mode used to be an inline second copy of
    # ``_build_compact_history``; it is now that function, so there is one
    # place the conversation channel is fenced rather than two (#1256).

    # 7. Knowledge Base Results
    # Cap individual solution text to prevent a single verbose runbook from
    # consuming the remaining token budget.
    # KB context: combine passed-in results with case-level pre-fetched context.
    #
    # ``case.kb_context`` is the PUSH channel (fm#1360) — runbooks the engine
    # handed the model unasked, via ``MilestoneEngine._prefetch_kb_context``.
    # ``KB_PREFETCH_ENABLED`` governs it, and THIS is the seam where the policy
    # has to bite: the flag's whole claim is that the block is absent from the
    # rendered prompt, and a producer-side guard alone cannot make that true for
    # a case reloaded with context already persisted on it.
    #
    # ``kb_results`` (the parameter) is deliberately NOT gated. It is a
    # caller-supplied channel, not the pre-fetch, and the flag is scoped to the
    # push. It is ``None`` at the only production call site today, so the block
    # below is the pre-fetch and nothing else — but scoping the gate to the
    # field it names keeps that true if a caller ever starts passing results.
    #
    # Read through ``prompt_kb_entries`` (which applies ``visible_kb_context``)
    # rather than off the case; what survives the section budget is reported
    # through ``kb_rendered`` below and becomes the turn's ``sources``. Three
    # copies of one predicate is how two of them ended up without the gate.
    all_kb_results = list(kb_results or [])
    all_kb_results.extend(prompt_kb_entries(case))

    kb_str = ""
    if all_kb_results:
        kb_str = (
            "<knowledge_context>\n"
            "The following runbooks matched the investigation symptoms or root cause. "
            "These are suggestions — do not force these solutions if the evidence "
            "points to a different root cause.\n\n"
        )
        for i, res in enumerate(all_kb_results[:KB_PROMPT_MAX_ENTRIES]):
            summary = res.get("summary", "")
            solution = res.get("solution", "")
            title = res.get("title", "")
            # Several chunks of ONE runbook can now be rendered, and they share
            # its title; the section is what distinguishes them. Absent on an
            # entry written by an older build, which renders as it always did.
            section = res.get("section", "")
            if section:
                title = f"{title} — {section}"
            trigger = res.get("trigger", "")
            trigger_label = f" [matched on {trigger}]" if trigger else ""
            if len(solution) > KB_MAX_SOLUTION_CHARS:
                solution = solution[:KB_MAX_SOLUTION_CHARS] + "... [truncated]"
            # Every entry gets its header: it is how the turn's ``sources``
            # learn which entries survived the section budget.
            kb_str += f"MATCH {i + 1}: {title or 'Untitled runbook'}{trigger_label}\n"
            if summary:
                kb_str += f"  {summary}\n"
            if solution:
                kb_str += f"  SOLUTION: {solution}\n"
            kb_str += "\n"
        kb_str += "</knowledge_context>"

    # 8. System Feedback (Validation errors from previous turn), then the
    # exclusions on record, in the slot read last before the user's message.
    feedback_str = system_feedback_block(
        case, max_tokens=_system_feedback_cap(), count=budget.count
    )
    exclusions_str = exclusions_reminder(case, narration_fold)

    # 9. Stage-Specific Context Loading (Gap #10: Section 11.4)
    # Once diagnosis is complete, MITIGATION and TREATMENT show the standing
    # causes in place of the whole graph, each with its chain's node ids, which
    # a fix names in ``node_ref`` (#3395). DIAGNOSIS keeps the graph on every
    # turn: the state summary a long case switches to lists hypothesis ids
    # only, so condensing the graph there took the node ids and the per-root
    # notes off the prompt.
    if enable_stage_specific_loading and case.state == CaseState.INVESTIGATING:
        stage = case.current_stage or InvestigationStage.DIAGNOSIS

        if stage == InvestigationStage.MITIGATION:
            logger.debug("Stage-specific loading: MITIGATION - condensing hypotheses")
            standing = [
                h
                for h in case.hypotheses.values()
                if h.state.value in ("active", "validated")
            ]
            hypothesis_str = _working_hypotheses(
                case, standing, budget.count, verdict=False
            )

        elif stage == InvestigationStage.TREATMENT:
            logger.debug("Stage-specific loading: TREATMENT - condensing hypotheses")
            validated = [
                h for h in case.hypotheses.values() if h.state.value == "validated"
            ]
            best = max(validated, key=lambda h: h.likelihood) if validated else None
            hypothesis_str = _working_hypotheses(
                case, [best] if best else [], budget.count, verdict=True
            )

    # 10. INQUIRY State — surfaces an unconfirmed proposed_problem_statement
    # to the LLM with ONE rule, not a fork.
    #
    # There used to be two modes. NOT_YET_CONFIRMED told the LLM "do NOT
    # re-propose it"; HANDSHAKE_DEFERRED, on the single turn after a same-turn
    # guard fire, told it the opposite — "RE-PRESENT the statement verbatim".
    # Both existed because PRESENTING the statement was the LLM's job, so the
    # prompt had to say, turn by turn, whether this was a presenting turn.
    #
    # It is the engine's job now (#1607): on every Gate-1-pending turn the
    # engine composes the standing statement into the reply alongside the
    # confirm/refine pair, so the statement is on screen whenever the user is
    # asked to confirm it — which is what INV-01 required all along and what
    # the prompt could not be relied on to deliver. With presentation
    # guaranteed, the fork collapses: the LLM never presents, and the flag
    # that selected between the two modes is gone with it.
    inquiry_state_str = ""
    if case.state == CaseState.INQUIRY and case.inquiry:
        inq = case.inquiry
        if inq.proposed_problem_statement and inq.proposed_problem_statement.strip():
            inquiry_state_str = "<inquiry_state>\n"
            inquiry_state_str += (
                f"PROPOSED_PROBLEM_STATEMENT: {inq.proposed_problem_statement}\n"
            )
            inquiry_state_str += f"CONFIRMED: {inq.problem_statement_confirmed}\n"
            if not inq.problem_statement_confirmed:
                # State fact plus one directive. Deliberately NOT present-tense
                # about the user ("the user has not confirmed") — that is false
                # on the very turn they do, and confirmation detection lives in
                # the static TWO-STEP CONFIRMATION prose plus the
                # user_confirmed_investigation schema field.
                inquiry_state_str += (
                    "ENGINE_PRESENTS_THIS: You proposed this statement on an "
                    "earlier turn (unconfirmed going into this turn). The ENGINE "
                    "appends it to your reply and offers the confirm/refine "
                    "buttons, so do NOT restate it and do NOT ask for "
                    "confirmation yourself — the user would be asked twice. "
                    "Answer the user's current message. If your understanding "
                    "of the problem has CHANGED, write the revised statement "
                    "to proposed_problem_statement; the engine will present the "
                    "new wording, and you must not set "
                    "user_confirmed_investigation on that same turn.\n"
                )
            inquiry_state_str += "</inquiry_state>"

    # Phase 4c — entity highlights block. Rows pre-fetched by the milestone
    # engine from the Phase 4 ``case_entities`` registry, formatted above
    # inside the shared fence. Empty string when the flag is off, the fetch
    # failed, or the case has no extracted entities — safe to always include
    # the key so templates can reference it unconditionally.
    # Evidence-needs Phase 4 — demand-side pool block. Empty string when
    # the pool has no visible needs for this stage (progressive
    # activation; design §10.6).
    evidence_needs_str = _build_evidence_needs_block(
        case, narration_fold, budget.count, evidence_needs_cap
    )
    # The fix, its legs and the open asks (#1906 D7): MITIGATION and TREATMENT.
    fix_verification_str = build_fix_verification_block(case, narration_fold)

    # The fenced blocks render last, once every reserved section is built: the
    # evidence block is sized from what they leave (#3252 review).
    render_fenced(_render_caller_controlled_blocks)
    core_context = _fenced["core_context"]
    evidence_str = _fenced["evidence"]
    recent_history = _fenced["conversation_full"]
    entity_highlights_str = _fenced["entity_highlights"]

    # =====================================================================
    # Budget allocation
    # =====================================================================
    # Priority-greedy allocator (the token-budget allocation model). Needs both
    # history fidelities so it can pick the one that fits; the compact one is the
    # continuity floor (always carries the latest turn). Both were rendered
    # inside the shared fence above.
    compact_history = _fenced["conversation_floor"]
    ctx = _allocate_sections(
        budget=budget,
        case=case,
        identity=identity,
        core_context=core_context,
        milestones_str=milestones_str,
        inquiry_state_str=inquiry_state_str,
        pending_action_str=pending_action_str,
        user_message_block=_fenced["user_message"],
        feedback_str=feedback_str,
        exclusions_str=exclusions_str,
        evidence_str=evidence_str,
        graduated_history=recent_history,
        compact_history=compact_history,
        trimmed_history=_fenced["conversation_trimmed"],
        journal_str=journal_str,
        conclusion_str=conclusion_str,
        standing_str=standing_str,
        kb_str=kb_str,
        hypothesis_str=hypothesis_str,
        evidence_needs_str=evidence_needs_str,
        entity_highlights_str=entity_highlights_str,
        fix_verification_str=fix_verification_str,
        kb_lookup_str=_fenced["kb_lookup"],
        evidence_head_chars=evidence_head[0] if evidence_head else 0,
        tool_results_str=_fenced["tool_results"],
        tool_results_room=tool_results_room,
        evidence_withheld=sum(evidence_withheld),
        allocation=allocation,
    )
    if ctx["tool_results"] == _SECTION_DROPPED_MARKER:
        ctx["tool_results"] = GATHERED_RESULTS_DROPPED
    if ctx["tool_results"]:  # its slot sits on the line before another block's
        ctx["tool_results"] += "\n\n"
    if kb_rendered is not None:
        kb_rendered[:] = kb_entries_rendered(
            ctx.get("kb_results", ""), all_kb_results[:KB_PROMPT_MAX_ENTRIES]
        )
        if ctx.get("kb_lookup") and kb_lookup is not None:
            found = [dict(entry) for entry in kb_lookup.entries]
            kb_rendered[:] = take_over_pushed(kb_rendered, found) + found
    return ctx
