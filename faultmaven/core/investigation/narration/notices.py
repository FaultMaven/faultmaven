"""The notices and prompt lines a decider's outcome is stated in (#2636, #2615
stage R).

Composers keyed on what a decider decided, never on the case: the rule that
binds the model while a resolve decline stands and the actions it points at,
the feedback while the model's own check holds the resolution, and the
``solution_accepted`` refusals (no pending SOLUTION, the M5 licence). The
deciders derive the params; these compose.

Below them, the renderers of the decision log's notice codes (#2636 B1b): each
reads the code's params and the cycle's record (``CaseOutcome``), never the
case, after the cycle's last decider ran (``render_notice``). With no outcome
at all (``None``), a renderer falls back on the facts its decider recorded.
B1c's renderers read no record: their params carry the facts their deciders
read (decide-time, A4), so each renders the text its decider composed. Two
are the exception: the unbound re-checks (B2, #2555), their rows the
record's, their pool the decider's; and the held check (``PENDING_CHECK``,
#2811 S2b-2c), which states the record, per decision (#3053 S3d-3), and its
decider's params when the record holds no check.
"""

from typing import Callable, Optional

from faultmaven.core.investigation.cause_identification import (
    CauseClaim,
    cause_claim,
)
from faultmaven.modules.case.contracts import (
    CaseOutcome,
    CauseOutcome,
    MitigationRefusalReason,
    PendingCheckReason,
    PoolEmptyReason,
    ProblemStatus,
    cause_row_shortlist,
)

from .codes import NoticeCode

#: What binds the model while a resolve decline stands (#1895): the ONE rule the
#: step-2 refusal's feedback and the prompt line both state, whenever the
#: decline stands. The model never proposes on a request. A new solution lapses
#: the decline too (``offers.decline_stands``, ruling 3 of #2379), but it earns
#: READY only with a verification of its own, so the rule names the
#: verification alone.
RESOLVE_DECLINED_RULE = (
    "Do not propose resolved on the evidence already on record. If the user "
    "reports a NEW verification that the fix held, record it (the cause gone "
    "as causal_absence_evidence, the problem gone as symptom_absence_evidence) "
    "and propose resolved in the same turn. A request is not a verification: "
    "never record a confirmation row from a request."
)

#: Where the rule points a user who changes their mind or wants to close: the
#: engine's two chips (#2472). Stated only when the reply carries them
#: (``offer_projection.project_offers(case).reopen_chip``): a hold or an open
#: offer leaves both off.
RESOLVE_DECLINED_REOPEN_ACTION = (
    "A user who changes their mind without a new verification uses the "
    "'Mark it resolved' button under your reply: point them to it."
)
RESOLVE_DECLINED_CLOSE_ACTION = (
    "A user who wants to close the case instead uses the 'Close without "
    "resolving' button under your reply: point them to it."
)
RESOLVE_DECLINED_ACTIONS = (
    f"{RESOLVE_DECLINED_REOPEN_ACTION} {RESOLVE_DECLINED_CLOSE_ACTION}"
)


def resolve_declined_actions(pending_check_holds: bool) -> str:
    """``RESOLVE_DECLINED_ACTIONS``, for a caller that already knows the chips
    are built: the close action alone while a check the model asked for after
    the fix holds the case (``pending_symptom_check``, #1906 D5.2), since "Mark
    it resolved" then answers with that check, not an offer."""
    if pending_check_holds:
        return RESOLVE_DECLINED_CLOSE_ACTION
    return RESOLVE_DECLINED_ACTIONS


#: What follows an answer showing the problem gone while the user's decline of
#: the resolution stands: it lapses only when the confirmation rows gain one
#: (``offers.decline_stands``), so a need marked FULFILLED on any other row
#: leaves it binding. Scoped to that answer: the clause promises nothing on an
#: answer showing the problem present (a problem-bound one fails the fix's
#: window, leaving nothing to re-open).
PENDING_CHECK_DECLINE_CLAUSE = (
    "The user declined the resolution. Once an answer showing the problem gone "
    "is on record, a new problem-bound row showing it lapses that decline; if "
    "that answer is on any other row, the decline still binds, and the user "
    "re-opens the resolution with 'Mark it resolved'."
)


#: The held check's status, by why it holds (``held_check_reason``): one
#: entry per ``PendingCheckReason`` member, ``{named}`` the need.
PENDING_CHECK_STATUS: dict[PendingCheckReason, str] = {
    PendingCheckReason.UNANSWERED: "the check you asked for is still pending ({named})",
    PendingCheckReason.FULFILLED_BEFORE_ASK: (
        "the check you asked for ({named}) is marked FULFILLED, but the "
        "rows you cited predate the ask"
    ),
}


def pending_check_feedback(
    need_id: str,
    request_text: str,
    *,
    pending_check_reason: PendingCheckReason,
    proposed: bool,
    declined_stands: bool,
) -> str:
    """What the model is told while its own check holds the resolution
    (#1906 D5.2), naming both ways out: the answer on record, or the need
    superseded. ``proposed``: its ``resolved`` was refused (ruling 3); else
    the backstop held the offer. A held FULFILLED need cites only rows from
    turns before the ask (``PendingCheckReason.FULFILLED_BEFORE_ASK``), and
    the feedback says so, with a decline or without. While a resolve decline
    stands (``declined_stands``), the answer does not by itself bring the
    resolution back, so the feedback promises no offer or proposal and says
    what does (``PENDING_CHECK_DECLINE_CLAUSE``). What it promises is scoped
    to an answer showing the problem gone."""
    named = f"[{need_id}] {request_text}"
    status = PENDING_CHECK_STATUS[pending_check_reason].format(named=named)
    lead = "RESOLVED NOT PROPOSED" if proposed else "RESOLUTION HELD"
    exits = (
        "mark the need FULFILLED citing it. If the user cannot run the check, "
        "SUPERSEDE the need with the reason."
    )
    if declined_stands:
        return (
            f"{lead}: {status}. Record its answer as a row and {exits} "
            f"{PENDING_CHECK_DECLINE_CLAUSE}"
        )
    # Scoped like the clause: it promises nothing on an answer showing the
    # problem still present (a problem-bound one fails the fix's window).
    then = (
        "Propose resolved once an answer showing the problem gone is on record"
        if proposed
        else "The resolution is offered once an answer showing the problem gone "
        "is on record"
    )
    return f"{lead}: {status}. {then}: record the row and {exits}"


NO_PENDING_SOLUTION_NOTICE = (
    "SYSTEM: 'solution_accepted' was not registered — no "
    "SOLUTION proposal is currently pending (it may have been "
    "downgraded, withdrawn or superseded since it was made). If "
    "the user reported carrying out a change, put it on record in ONE "
    "response, justified by their report, and do not ask them to accept "
    "or confirm it again: name its ACTION_ID with accepted_action_ref "
    "when <pending_action> shows it, else re-propose it, with its "
    "description unchanged, as a SolutionToAdd and set solution_accepted "
    "with accepted_action_ref "
    "new_index_N naming it. It registers as the fix when the root cause "
    "stands established; otherwise it is recorded as carried out "
    "(<user_changes>) and counts as no fix until the cause is "
    "established. If the problem is already resolved, record the "
    "confirming evidence instead: causal_absence for the cause gone and "
    "symptom_absence for the reported problem gone."
)


#: How a refused re-proposal tells the model what binds it. Conditional, never
#: a flat ban: a model that obeys a ban never proposes, so a user who later
#: types "ok, close it" (on Slack, with no status menu) gets no refusal and no
#: card, and no way to close at all.
_DIRECTED_ONLY = (
    "Propose {what} only if the user directs it; the engine then attaches the "
    "Close action to your reply. Do not propose it unprompted."
)

#: The feedback when step 2 refuses a resolution the user declined (#1895),
#: the part that holds on every case: ``RESOLVE_DECLINED_RULE``, the binding
#: half the prompt line states too.
DECLINED_RESOLVE_FEEDBACK = (
    "TRANSITION NOT PROPOSED: the user declined marking this case resolved, "
    "and no new confirmation that the fix held has been recorded since. "
    + RESOLVE_DECLINED_RULE
)

#: Added to it only when the reply carries the engine's two chips (#2472).
_DECLINED_RESOLVE_CHIPS_FEEDBACK = (
    "The 'Mark it resolved' and 'Close without resolving' buttons are "
    "attached under this reply."
)


def license_notice(subject: str) -> str:
    """The M5 refusal: a permanent fix registers only on an established cause."""
    return (
        f"SYSTEM: 'solution_accepted' was not registered: {subject} targets a "
        "root cause that is no longer established, and a permanent fix needs "
        "one (M5). Re-ground the root cause with evidence first, or propose a "
        "temporary mitigation (WORKAROUND)."
    )


# ---------------------------------------------------------------------------
# The renderers of the decision log's notice codes (#2636 B1b)
# ---------------------------------------------------------------------------

Renderer = Callable[[dict, Optional[CaseOutcome], list], list[str]]
_RENDERERS: dict[str, Renderer] = {}

#: The notice codes whose renderers read the cycle's record: B1b's, the held
#: check (#2811 S2b-2c), the deferral refusal (#3300), the two refusals
#: step 2c can overtake (#3468) and the licence refusal (#3668). Every other renderer reads only its params and
#: the log, so a cycle whose log holds none of these, and no offer in
#: ``offers.RECORD_PROSE``, is narrated with no outcome computed (#2636).
READS_THE_RECORD = frozenset(
    {
        NoticeCode.SOLUTION_OFFER_WITHDRAWN,
        NoticeCode.MITIGATION_VERIFY_REFUSED,
        NoticeCode.MITIGATION_DISPOSITION_REFUSED,
        NoticeCode.PENDING_CHECK,
        NoticeCode.DEFERRAL_REFUSED,
        NoticeCode.FIX_LICENCE_REFUSED,
        NoticeCode.WITHDRAWAL_REFUSED,
        NoticeCode.HYPOTHESIS_ACTION_HELD,
    }
)


def _renders(code: NoticeCode):
    def register(fn: Renderer) -> Renderer:
        _RENDERERS[code] = fn
        return fn

    return register


def render_notice(
    code: str, params: dict, outcome: Optional[CaseOutcome], log: list
) -> list[str]:
    """The notices ``code`` renders to; ``log`` is the turn's decision log.
    The unbound re-checks have no renderer here: ``narrate_turn`` tells them
    from a stored record alone (``unbound_lines``, #2555)."""
    if code == NoticeCode.UNBOUND_RECHECKS:
        raise ValueError(
            "unbound_rechecks is rendered only by narrate_turn, from a stored "
            "record (#2555)"
        )
    return _RENDERERS[code](params, outcome, log)


def has_renderer(code: str) -> bool:
    return code in _RENDERERS


@_renders(NoticeCode.SOLUTION_OFFER_WITHDRAWN)
def _withdrawn(params: dict, outcome: Optional[CaseOutcome], log: list) -> list:
    """The variant is the record's; with no outcome, the one decided."""
    held_open = (
        outcome.cause.identification_held_open
        if outcome is not None
        else params["held_open"]
    )
    if held_open:
        # #2036, #3382: a cited row shows a mechanism re-producing the
        # cause's state (clause b, decided on the rows on record).
        return [
            "SYSTEM: Your pending SOLUTION proposal was withdrawn: the cause "
            "it targets validated, but a cited row shows a mechanism that "
            "produces its state again (ROOT-CAUSE TEST, clause b), so the "
            "fix only intercepts it. Re-root onto that mechanism and propose "
            "the fix of it. If the user has not run it, a WORKAROUND proposal "
            "restores service; if they have, report it as IF_CARRIED_OUT says."
        ]
    return [
        "SYSTEM: Your pending SOLUTION proposal was withdrawn because "
        "the root cause it targeted is no longer established. Re-ground "
        "the root cause with evidence before re-proposing a permanent "
        "fix, or propose a temporary mitigation (WORKAROUND) instead."
    ]


#: What the model is told of a cause that is a likelihood alone, where a fix of
#: it registers (M5 licenses one on any leg): never "established" (#3668), and
#: that registering needs no more, since other lines name an established cause
#: as the condition.
LIKELY_REGISTERS = (
    "The record holds a likely cause, not yet validated, which is enough to "
    "register a fix of it"
)


def registration_lead(outcome: Optional[CaseOutcome]) -> str:
    """The clause before the way to register a fix on a cause M5 licenses:
    what the record lets be said of that cause (``cause_claim``)."""
    leg = outcome.cause.identification_leg if outcome is not None else None
    return {
        CauseClaim.IDENTIFIED: "The root cause is established now",
        CauseClaim.LIKELY: LIKELY_REGISTERS,
        CauseClaim.NONE: "A fix of its cause can be registered now",
    }[cause_claim(leg)]


@_renders(NoticeCode.DEFERRAL_REFUSED)
def _deferral_refused(params: dict, outcome: Optional[CaseOutcome], log) -> list:
    """An accepted fix's route is remaining work as its own fix; a reported
    one's cause clause is the record's (``IF_CARRIED_OUT``'s rule): with no
    record, the cause is not named, as ``assembly._record_registers_a_fix``
    reads it.
    ``by_name``: its ACTION_ID registers it (``registers_by_name``, #3039 R2)."""
    if params.get("accepted"):
        return [
            "SYSTEM: solution_feasible is not 'deferred': "
            f"the fix registered as {params['action_id']} was carried out at turn "
            f"{params['turn']}, and "
            "the record shows the problem gone after it, so it is not waiting on "
            "another session. If other work remains for a later session, propose "
            "it as its own fix (a SolutionToAdd, not a workaround, with a "
            "description of its own), and set solution_feasible to 'deferred' in "
            "that same response."
        ]
    leg = outcome.cause.identification_leg if outcome is not None else None
    by_name = (
        f"set solution_accepted with accepted_action_ref {params['action_id']}"
        if params.get("by_name")
        else "re-propose it, with its description unchanged, as a SolutionToAdd "
        "and set solution_accepted with accepted_action_ref new_index_N naming it"
    )
    route = {
        CauseClaim.IDENTIFIED: (
            f"The root cause is established: {by_name}, which registers it as the fix."
        ),
        CauseClaim.LIKELY: (
            f"{LIKELY_REGISTERS}: {by_name}, which registers it as the fix."
        ),
        CauseClaim.NONE: "It needs no re-proposal until its root cause is established.",
    }[cause_claim(leg)]
    return [
        "SYSTEM: solution_feasible is not 'deferred': the user "
        f"reported carrying out {params['action_id']} ({params['description']}) "
        f"at turn {params['turn']}, and the record shows the problem gone after "
        f"it, so the fix is not waiting on another session. {route}"
    ]


_MITIGATION_PROCEEDED = (
    "SYSTEM: mitigation_verified was not recorded — the mitigation "
    "is recorded as proceed_unmitigated, which is written once."
)


@_renders(NoticeCode.MITIGATION_VERIFY_PROCEEDED)
def _mitigation_proceeded(params: dict, outcome, log) -> list:
    return [_MITIGATION_PROCEEDED]


@_renders(NoticeCode.MITIGATION_VERIFY_REFUSED)
def _mitigation_refused(params: dict, outcome: Optional[CaseOutcome], log) -> list:
    """Why ``mitigation_verified`` did not register: the branch decided
    (``params["reason"]``, A4), with the disposition, the attempt turn and the
    turn the problem was seen present read from the record. A disposition
    recorded as ``proceed_unmitigated`` later in the cycle (#2603) blocks
    every verify, so the line says that instead of asking for a re-check that
    can no longer count. The way to settle it is named only while no
    disposition is recorded. With no outcome, the disposition is the log's,
    else the one stored before the cycle (``stored_disposition``), and the
    turns are the decider's."""
    if outcome is None:
        disposition = next(
            (
                e["params"]["value"]
                for e in log
                if e["code"] == NoticeCode.MITIGATION_DISPOSED
            ),
            params.get("stored_disposition"),
        )
        turn, present = params["attempt_turn"], params["present_turn"]
    else:
        mitigation = outcome.mitigation
        disposition = mitigation.disposition if mitigation is not None else None
        turn = mitigation.attempt_turn if mitigation is not None else None
        present = mitigation.present_turn if mitigation is not None else None
    if disposition == "proceed_unmitigated":
        return [_MITIGATION_PROCEEDED]
    reason = params["reason"]
    head = "SYSTEM: mitigation_verified was not recorded — "
    declare = (
        "; or, if the user says it holds, set mitigation_disposition declared_stable"
    )
    if reason == MitigationRefusalReason.ATTEMPT_UNDATED:
        line = (
            head + "the mitigation's execution is not dated, so no re-check can "
            "verify it"
        )
        settle = (
            "; settle it with mitigation_disposition: declared_stable if the "
            "user says it holds, proceed_unmitigated to go on without one"
        )
    elif reason == MitigationRefusalReason.REVISION_PENDING:
        line = (
            head + "the revised problem statement awaits the user's "
            "confirmation: re-check the problem once it is confirmed"
        )
        settle = declare
    elif reason == MitigationRefusalReason.PROBLEM_UNVERIFIED:
        line = (
            head + "the problem is not verified: verify the problem first, "
            "citing symptom_verification_evidence_ids, then re-check it"
        )
        settle = declare
    else:
        ids = ", ".join(params["problem_row_ids"][:5])
        when = f" (turn {turn})" if turn is not None else ""
        seen = (
            f" (it was seen present at turn {present})" if present is not None else ""
        )
        line = (
            head + "no re-check bound to the problem shows it relieved after the "
            f"mitigation{when}{seen}: record the post-mitigation "
            "symptom_absence_evidence with rechecks "
            + (
                f"naming one of {ids}"
                if ids
                else "naming a row that showed the problem (none is on record: "
                "cite them in symptom_verification_evidence_ids)"
            )
        )
        settle = declare
    return [line + (settle if disposition is None else "") + "."]


@_renders(NoticeCode.MITIGATION_DISPOSITION_REFUSED)
def _disposition_refused(params: dict, outcome: Optional[CaseOutcome], log) -> list:
    why = params["why"]
    if why == "not_accepted":
        refused = "no mitigation is accepted"
    elif why == "verified":
        refused = "a problem-bound re-check already showed the mitigation holding"
    else:
        mitigation = outcome.mitigation if outcome is not None else None
        carried = (mitigation.disposition if mitigation else None) or params["carried"]
        refused = f"the mitigation already carries {carried}, written once"
    return [
        f"SYSTEM: mitigation_disposition {params['value']} was not recorded "
        f"— {refused}."
    ]


@_renders(NoticeCode.REFUTATION_REFUSED)
def _refutation_refused(params: dict, outcome, log) -> list:
    """What the link pass did, as decided. "It stays open." is not said of a
    hypothesis the cycle ends with no longer open (``HYPOTHESIS_RETIRED``,
    A19)."""
    h_id = params["hypothesis_id"]
    hedged = (
        " Its REFUTES links are self-hedged (stance_confidence below 0.6), "
        "which is not a disproof."
        if params["hedged"]
        else ""
    )
    retired_later = any(
        e["code"] == NoticeCode.HYPOTHESIS_RETIRED
        and e["params"]["hypothesis_id"] == h_id
        for e in log
    )
    if params["retired"] and params["hedged"]:
        where = (
            " It was already below the retirement bar without its self-hedged "
            "links, so it is set aside (RETIRED), which is not a disproof."
        )
    elif params["retired"]:
        where = (
            " Its links lowered its likelihood enough to set it aside (RETIRED), "
            "which is not a disproof."
        )
    else:
        where = "" if retired_later else " It stays open."
    return [
        f"Hypothesis {h_id} was NOT refuted: nothing on record refutes it."
        f"{hedged} A refutation stands only on an evidence row from submitted "
        f"data linked with stance REFUTES to the hypothesis "
        f"(hypothesis_evidence_links) or to a node of its chain "
        f"(node_evidence_links), this turn or earlier, or on a recorded "
        f"failed fix of it.{where} Do not tell the user it is ruled out: "
        f"ask for the check that would settle it, or set state=RETIRED if "
        f"you are setting it aside without a disproof."
    ]


# ---------------------------------------------------------------------------
# B1c: rendered from the facts their deciders read (decide-time, A4)
# ---------------------------------------------------------------------------


@_renders(NoticeCode.ABSENCE_IN_FAILED_WINDOW)
def _absence_in_failed(params: dict, outcome, log) -> list:
    """The FAILED window as ``latest_fix_window`` read it at the decision:
    whether it disconfirmed the cause, and its turns. The record's window can
    differ within the cycle (a FAILED window is carried whole), so it is not
    read here."""
    if params["disconfirmed"]:
        shape = "the cause was shown removed, then the problem was seen again"
        cause = (
            " — re-assert the cause with a root_cause_conclusion on a new "
            "hypothesis if the same cause was addressed again — then"
        )
    elif params["relief_turn"] is None:
        # No relief, and no pair, or a carried one whose cause row has left
        # the window (#2586).
        shape = f"the problem was seen again at turn {params['failure_turn']}, " + (
            "after a re-check of a cause re-rooted since"
            if params["paired"]
            else "before the cause it addressed was shown removed"
        )
        cause = (
            " — that does not disprove the cause the fix addressed: if that "
            "cause still stands, no new hypothesis is needed; if it no longer "
            "stands, re-assert it with a root_cause_conclusion on a new "
            "hypothesis — then"
        )
    else:
        shape = (
            f"the problem was seen gone at turn {params['relief_turn']}, then "
            "seen again"
        )
        if params["fix_turn"] is None:
            shape += f" at turn {params['failure_turn']}"
        cause = (
            " — a problem that went away after the fix and came back does not "
            "by itself disprove the cause the fix addressed: if that cause still "
            "stands, no new hypothesis is needed; if it no longer stands, "
            "re-assert it with a root_cause_conclusion on a new hypothesis — then"
        )
    # Window 0 (#2501): a fix done outside the case carries no execution turn.
    which = (
        "The fix done outside the case"
        if params["fix_turn"] is None
        else f"The fix executed at turn {params['fix_turn']}"
    )
    return [
        f"SYSTEM: {which} did not hold: {shape}. Absence evidence recorded "
        "after that cannot confirm a resolution. If the user has applied (or "
        "will apply) a new fix, record it: propose it as a SolutionToAdd and, "
        "once the user says it ran, set solution_accepted with "
        "accepted_action_ref naming it (new_index_N, or its ACTION_ID once "
        f"proposed){cause} record the "
        "cause gone and the problem gone after it. If the problem is only "
        "quiet after a workaround, offer to close instead."
    ]


#: The exit every per-turn surface of the identification hold carries where
#: it names its route (#3382): the hold stands only on a cited row showing a
#: mechanism that produces the root's state again, so its route is the cause
#: above, asked once like any data the user may not hold (the static
#: doctrine, ``blocks.py``), so no surface asks without end. It offers no
#: close: an insufficient-evidence close is capture-on-close only
#: (insufficient-evidence-handling.md §5.4).
HOLD_ASK_ONCE_EXIT = (
    "Ask once what drives that mechanism (what should renew, bound or stop "
    "it). When the user cannot say, nothing more is asked about it: do not "
    "ask for it again; the rows on record decide, and once re-rooted, a "
    "validated mechanism no cited row shows re-produced is the identified "
    "cause. Proving that nothing else renews or writes it is not asked"
)


#: Why the confirmation pool is empty, for the reasons that name roots: the
#: record's ids each names (``CauseOutcome``) and its line (#2496).
_EMPTY_POOL_BY_IDS = {
    PoolEmptyReason.HELD_OPEN: (
        "held_open_root_ids",
        "none can confirm the cause while a cited row shows a mechanism "
        "producing {ids} again; re-root onto that mechanism. "
        + HOLD_ASK_ONCE_EXIT
        + ".",
    ),
    PoolEmptyReason.IDENTIFICATION_CONTESTED: (
        "contested_root_ids",
        "none can confirm the cause while {ids} contest it; discriminate "
        "between them first.",
    ),
    PoolEmptyReason.FALLEN_WITH_OTHER_STANDING: (
        "fallen_root_ids",
        "none can confirm the fallen cause {ids} while another standing "
        "hypothesis is rooted elsewhere; settle or retire it first.",
    ),
    PoolEmptyReason.FIX_TARGETS_OTHER_CAUSE: (
        "fallen_root_ids",
        "none can confirm the fallen cause {ids}: the latest fix acted on a "
        "different cause.",
    ),
}


def empty_pool_text(cause: CauseOutcome) -> Optional[str]:
    """Why the confirmation pool is empty, as the record holds it
    (``pool_empty_reason``, #2496), naming the first five of the ids the
    reason names. None where the record says no more than that no row
    supports the cause: no reason, a reason whose ids are empty, or
    ``NO_CAUSE`` beside an identification leg."""
    reason = cause.pool_empty_reason
    if reason == PoolEmptyReason.ROOTLESS_VALIDATED_ONLY:
        return (
            "the validated hypothesis has no root node to re-check; attach it "
            "to a root cause first."
        )
    if reason == PoolEmptyReason.NO_CAUSE:
        if cause.identification_leg is not None:
            return None
        return "no root cause is on record that a re-check can confirm."
    if reason not in _EMPTY_POOL_BY_IDS:
        return None
    field, line = _EMPTY_POOL_BY_IDS[reason]
    ids = ", ".join(getattr(cause, field)[:5])
    return line.format(ids=ids) if ids else None


def unbound_lines(
    params: dict, outcome: Optional[CaseOutcome]
) -> list[tuple[str, list[str]]]:
    """The unbound re-check notice as ``(line, ids it names)`` (#2555). The
    rows are the record's: every unbound re-check not yet narrated in its
    unbound stretch (``narrated_turn`` None), whatever turn recorded it,
    while the record's problem is VERIFIED. What they could name, its ``why``
    and whether the confirmation pool has roots are the decider's params, as
    it read them (decide-time, A4); with no pool, why it is empty is the
    record's (``empty_pool_text``). One line for the rows their window binds
    but that do not bind to the root cause, then one for the rows that name nothing
    that binds; five ids each, so a row not named stays to be told."""
    if outcome is None or outcome.problem.status != ProblemStatus.VERIFIED:
        return []
    rows = [u for u in outcome.unbound_rechecks if u.narrated_turn is None]
    uncited = [u.evidence_id for u in rows if u.uncited][:5]
    unnamed = [u.evidence_id for u in rows if not u.uncited][:5]
    problem_ids = ", ".join(params["problem_row_ids"][:5])
    # The root's own state rows lead the list, never cutting the cited basis
    # away (#3382); a param recorded before them reads as none.
    states = params.get("state_row_ids", ())
    state, cited_ids = cause_row_shortlist(
        [i for i in params["cause_row_ids"] if i in states],
        [i for i in params["cause_row_ids"] if i not in states],
    )
    cause_ids = ", ".join(state + cited_ids)
    cited = ", ".join(cited_ids)
    held_route = False
    why = params["why"]
    if state:
        cause_text = f"one of {', '.join(state)} (the root cause's state)" + (
            f" or {cited} (the cited basis of the root cause)." if cited else "."
        )
    elif cause_ids:
        cause_text = f"one of {cause_ids} (the cited basis of the root cause)."
    elif params["pool_roots"]:
        # No row to re-check yet: a root's state rows bind inside a
        # registered fix of it (#3382). Under the hold the route carries the
        # exit.
        held_route = outcome.cause.identification_held_open
        cause_text = (
            f"{why}; once a fix of the root cause is registered, re-check a "
            "row that showed its state."
        )
    else:
        cause_text = (
            empty_pool_text(outcome.cause) or "none supports the root cause alone yet."
        )
    lines = []
    if uncited:
        lines.append(
            (
                f"SYSTEM: {'Post-fix row(s)' if params['fix_dated'] else 'Row(s)'} "
                f"{', '.join(uncited)} confirm nothing: "
                + (f"{why}." if cause_ids else cause_text),
                uncited,
            )
        )
    if unnamed:
        by_mitigation = {u.evidence_id for u in rows if u.after_mitigation}
        after = "Post-mitigation" if by_mitigation.issuperset(unnamed) else "Post-fix"
        lines.append(
            (
                f"SYSTEM: {after} row(s) {', '.join(unnamed)} name nothing they "
                "re-check that binds, so they confirm and disconfirm nothing. Set "
                "rechecks — symptom rows: "
                + (
                    f"one of {problem_ids}"
                    if problem_ids
                    else "none is on record as having shown the problem; cite "
                    "those rows in symptom_verification_evidence_ids"
                )
                + "; causal_absence rows: "
                + cause_text,
                unnamed,
            )
        )
    return _exit_once(lines, held_route)


def _exit_once(
    lines: list[tuple[str, list[str]]], held_route: bool
) -> list[tuple[str, list[str]]]:
    """The hold's ask-once exit once in the notice, on its last line (#3382):
    the pool-roots provenance route carries it under the hold
    (``held_route``); the held empty-pool reason carries it already; two
    lines holding it keep only the last."""
    if not lines:
        return lines
    if held_route and not any(HOLD_ASK_ONCE_EXIT in line for line, _ids in lines):
        line, ids = lines[-1]
        lines[-1] = (f"{line} {HOLD_ASK_ONCE_EXIT}.", ids)
    exit_ = f" {HOLD_ASK_ONCE_EXIT}."
    for index, (line, ids) in enumerate(lines[:-1]):
        lines[index] = (line.replace(exit_, ""), ids)
    return lines


#: Why the fix no longer stands, by ``fix_standing``'s reason (#3120), or
#: ``no_identity``: it stands, but a blank description keeps nothing.
_FAILED_FIX_REASONS = {
    "window_failed": "its fix window failed",
    "later_fix": "a later fix followed it",
    "relapse": (
        "the problem was seen again at turn {present}, after its relief "
        "(turn {relief})"
    ),
    "still_present": "the problem was still present after it (turn {present})",
    "undated": "it no longer stands",
    "no_identity": "it has no description it can be kept by",
}


@_renders(NoticeCode.FAILED_FIX_NOT_REREGISTERED)
def _failed_fix(params: dict, outcome, log) -> list:
    reason = _FAILED_FIX_REASONS[params["variant"]].format(**params)
    return [
        f"SYSTEM: 'solution_accepted' was not registered again: SOLUTION "
        f"{params['action_id']} is registered, and {reason}. If the user "
        "re-applied it, re-propose it as a SolutionToAdd and set "
        "accepted_action_ref new_index_N naming it."
    ]


@_renders(NoticeCode.PENDING_CHECK)
def _pending_check(params: dict, outcome, log) -> list:
    """``outcome`` is the cycle's record, None when none can be read (#2811
    S2b-2c; per decision, #3053 S3d-3). With a record that holds a check, the
    held need, why it holds and whether a resolve decline stands are the
    record's, the need's request text the one ``narrate_turn`` read for it
    (``record_request_text``, else the decision's). With none, or a record
    that holds no check, all are the decider's (A4). Whether the model
    proposed is always the decider's."""
    resolution = outcome.resolution if outcome is not None else None
    if resolution is None or resolution.pending_check_need_id is None:
        need_id, request_text = params["need_id"], params["request_text"]
        reason, declined = params["pending_check_reason"], params["declined_stands"]
    else:
        need_id = resolution.pending_check_need_id
        request_text = params["record_request_text"]
        if request_text is None:
            request_text = params["request_text"]
        reason, declined = (
            resolution.pending_check_reason,
            resolution.declined_stands,
        )
    return [
        pending_check_feedback(
            need_id,
            request_text,
            pending_check_reason=reason,
            proposed=params["proposed"],
            declined_stands=declined,
        )
    ]


@_renders(NoticeCode.DECLINED_RESOLUTION_REASK)
def _declined_resolution(params: dict, outcome, log) -> list:
    if not params["chips"]:
        return [DECLINED_RESOLVE_FEEDBACK]
    return [
        f"{DECLINED_RESOLVE_FEEDBACK} {_DECLINED_RESOLVE_CHIPS_FEEDBACK} "
        f"{resolve_declined_actions(params['pending_check_holds'])}"
    ]


@_renders(NoticeCode.FIX_UNTARGETED)
def _untargeted(params: dict, outcome, log) -> list:
    return [
        f"SYSTEM: fix {params['action_id']} is recorded without a target: the "
        "root-cause conclusion names its cause in words only. Set "
        "names_root_node_id on root_cause_conclusion to the cause's "
        "cn_... node, and node_ref on each fix to the node it changes."
    ]


@_renders(NoticeCode.SIGNALS_ON_INVALIDATED_PROBLEM)
def _signals_on_invalidated(params: dict, outcome, log) -> list:
    return [
        f"{', '.join(params['signals'])} NOT ACCEPTED: the evidence "
        "showed the reported symptom was never present, so there is "
        "nothing to mitigate or fix. If the user disputes the "
        "finding, record it (invalidation_withdrawn)."
    ]


@_renders(NoticeCode.DECLINED_CLOSE_REASK)
def _declined_close(params: dict, outcome, log) -> list:
    if params["side"] == "false_alarm":
        return [
            "TRANSITION NOT PROPOSED: resolution is not eligible on a false "
            "alarm, and the user declined closing on this finding at turn "
            f"{params['declined_at']}. " + _DIRECTED_ONLY.format(what="a close")
        ]
    return [
        "TRANSITION NOT PROPOSED: the user declined closing this case with "
        "the solution documented (the deferred-implementation close), and "
        "no new solution or confirmation has been recorded since. "
        + _DIRECTED_ONLY.format(what="that close")
    ]


@_renders(NoticeCode.ROOT_TERMINAL_NOT_QUALIFYING)
def _root_not_qualifying(params: dict, outcome, log) -> list:
    return [
        f"Root {params['node_id']}: not qualifying: {'; '.join(params['refused'])} "
        "(the root's verdict stands on its cited rows)."
    ]


@_renders(NoticeCode.ROOT_TERMINAL_REFUSED)
def _root_refused(params: dict, outcome, log) -> list:
    refused = params["refused"]
    not_qualifying = (
        f"Not qualifying: {'; '.join(refused)}. " if refused else "None cited. "
    )
    if params.get("verdict", True) is False:
        # #3382: a hold is a claim about the user's system, so it cites rows.
        return [
            f"Root {params['node_id']} was NOT held: root_is_terminal false "
            "must cite, in terminal_basis_evidence_ids, the causal_evidence "
            "row showing a mechanism that produces its state again (a fixed "
            "lifetime with no renewal, a job that rewrites the value). "
            + not_qualifying
            + "An origin no row shows is a follow-up, not a hold."
        ]
    return [
        f"Root {params['node_id']} was NOT marked terminal: root_is_terminal true "
        "must cite, in terminal_basis_evidence_ids, a causal_evidence row "
        f"recorded since this root, or a root it deepens, was posited (turn "
        f"{params['posited_turn']}) showing how its state came to be (how it "
        "was issued or set), with no row on record showing a mechanism that "
        "produces it again. "
        + not_qualifying
        + (
            # #3425: what only an older row shows counts once re-read; a
            # copy would pass the floor it exists to enforce.
            "What only an older row shows counts once its source is read "
            "again and recorded from that reading, never copied. "
            if refused
            else ""
        )
        + "No verdict is recorded."
    ]


@_renders(NoticeCode.FALSE_ALARM_REFUSED)
def _false_alarm_refused(params: dict, outcome, log) -> list:
    return [f"FALSE-ALARM FINDING NOT ACCEPTED: {params['reason']}."]


@_renders(NoticeCode.WITHDRAWAL_REFUSED)
def _withdrawal_refused(params: dict, outcome: Optional[CaseOutcome], log) -> list:
    """A finding that stood lacked its basis, whatever the record says; with
    none standing, the record tells whether the same response stated one."""
    if params["stood"]:
        why = "say what the user said that disputes the finding (withdrawal_basis)."
    elif outcome is None:
        why = "no false-alarm finding stood when the withdrawal was read."
    elif outcome.problem.status == ProblemStatus.INVALIDATED:
        why = (
            "the same response also stated a false-alarm finding, which stands; "
            "withdraw it only on what the user says disputes it (withdrawal_basis)."
        )
    else:
        why = "no false-alarm finding stands."
    return ["FALSE-ALARM WITHDRAWAL NOT ACCEPTED: " + why]


@_renders(NoticeCode.HYPOTHESIS_ACTION_HELD)
def _hypothesis_action_held(params: dict, outcome: Optional[CaseOutcome], log) -> list:
    """Held at turn start under a false alarm, which the same response can
    withdraw or carry under a revision: the record's status picks the text,
    and under a revision so does whether a decline restores the finding
    (``restores_to``, the open revision's prior status, from the narration)."""
    held = "The user's hypothesis action was not applied: the reported problem "
    status = outcome.problem.status if outcome is not None else None
    if status == ProblemStatus.INVALIDATED:
        return [held + "was found not present."]
    began = held + "stood as not present when the turn began"
    if (
        status == ProblemStatus.REVISION_PENDING
        and params["restores_to"] == ProblemStatus.INVALIDATED
    ):
        return [
            began + ", and that finding is held while the revised statement "
            "awaits the user's answer."
        ]
    if status is None:
        return [began + "."]
    return [
        began + ". That finding no longer stands; if the user still wants the "
        "action, ask them to send it again."
    ]


@_renders(NoticeCode.REVISION_REFUSED)
def _revision_refused(params: dict, outcome, log) -> list:
    return [f"STATEMENT REVISION NOT ACCEPTED: {params['reason']}."]


@_renders(NoticeCode.FIX_LICENCE_REFUSED)
def _licence_refused(params: dict, outcome, log) -> list:
    """A fix not registered for its licence: withdrawn ``license_lost`` once
    the license holds again where its name does not register it (a
    re-proposal does), its only bearer an M5-downgraded copy once it holds (the copy
    cannot register, a re-proposal can), or the license down."""
    subject = params["subject"]
    recorded = params.get("recorded")
    if recorded is not None:
        # INV-49 (#3039): the report is a fact of the case whatever the gate
        # decides; say so, so the model neither asks again nor reads the
        # refusal as "the user did not do it".
        return [
            _licence_refused_line(params, subject, outcome)
            + recorded_change_clause(subject, recorded)
        ]
    return [_licence_refused_line(params, subject, outcome)]


def recorded_change_clause(subject: str, turn: int) -> str:
    """The sentence a refusal adds when the user's report was recorded
    (INV-49): carried out, on record, and not a fix."""
    return (
        f" The user's report is recorded: {subject} is on record as carried "
        f"out at turn {turn} (see <user_changes>); it counts as a fix only "
        "once it is registered as one."
    )


def _licence_refused_line(
    params: dict, subject: str, outcome: Optional[CaseOutcome]
) -> str:
    """The licence was read at the decision, so the downgraded line's route
    stands whatever the record holds; only what it says of the cause is the
    record's (``registration_lead``, #3668)."""
    if params["variant"] == "withdrawn":
        return (
            f"SYSTEM: 'solution_accepted' was not registered: {subject} was "
            "withdrawn while its root cause was not established. If the user "
            "carried it out, "
            "re-propose it, with its description unchanged, as a SolutionToAdd "
            "and set solution_accepted with accepted_action_ref new_index_N "
            "naming it."
        )
    if params["variant"] == "downgraded":
        return (
            f"SYSTEM: 'solution_accepted' was not registered: {subject} was "
            "downgraded to a DIAGNOSTIC when it was proposed, because its root "
            f"cause was not established then. {registration_lead(outcome)}: if the "
            "user carried out the fix, set solution_accepted with "
            f"accepted_action_ref {subject}, which registers it as the fix."
        )
    return license_notice(subject)


def fix_report_reason(params: dict) -> str:
    """Why ``accepted_fix_report_quote`` was ignored, by its decider's code."""
    turn, previous = params.get("turn"), params.get("previous")
    dated_here = f"the fix is dated to turn {turn}"
    return {
        "unaccepted": lambda: "it is read only with solution_accepted",
        "carried": lambda: (
            "a fix carried through a revision hold is dated to its hold "
            f"turn, {turn}"
        ),
        "reported_earlier": lambda: (
            "the record holds the user's report of carrying it out at turn "
            f"{params['reported']}, before their previous message; {dated_here}"
        ),
        "unquoted": lambda: (
            "its words start no sentence of the user's message or of the one "
            f"before it; the report is dated to turn {turn}"
        ),
        "window_not_failed": lambda: (
            f"the fix executed at turn {params['fix_turn']} was not seen failing "
            f"before turn {previous}, so turn {previous}'s observations stay "
            f"with it; {dated_here}"
        ),
        "decides_disconfirmation": lambda: (
            f"turn {previous}'s observations decide whether the fix executed at "
            f"turn {params['fix_turn']} was disconfirmed, so they stay with it; "
            f"{dated_here}"
        ),
        "previous_held": lambda: (
            f"turn {previous} was held for the revised statement confirmed now, "
            f"so its record lacks the cause work replayed since; {dated_here}"
        ),
    }[params["reason"]]()


@_renders(NoticeCode.FIX_REPORT_IGNORED)
def _fix_report_ignored(params: dict, outcome, log) -> list:
    return [
        "SYSTEM: accepted_fix_report_quote was ignored: "
        f"{fix_report_reason(params)}."
    ]


@_renders(NoticeCode.ENGINE_OFFER_STANDS)
def _engine_offer_stands(params: dict, outcome, log) -> list:
    """The model's proposal was dropped for the engine's offer opened earlier
    in the cycle: that offer is what the user will answer, or, when it lapsed
    later in the cycle (``stands`` false, #2636 B3), the model's proposal was
    not opened and the offer lapsed unseen."""
    if params.get("stands") is False:
        return [
            "TRANSITION NOT PROPOSED: your "
            f"{params['proposed_to_state']!r} proposal was not opened, because "
            "the engine had already opened its own offer this turn. That offer "
            "then lapsed before the user saw it, because what it rested on no "
            "longer holds. Propose a transition again on a later turn if one is "
            "still earned."
        ]
    return [
        "TRANSITION NOT PROPOSED: the engine already offered the "
        f"user a {params['to_state']!r} transition this turn, "
        "and that offer is what they will answer. Do not re-propose a "
        "transition until they have answered it."
    ]
