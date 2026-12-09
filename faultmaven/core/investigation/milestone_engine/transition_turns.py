"""The pending-transition confirm/decline turns, the refused confirmation click, and the explicit status_transition intents: 'closed', and 'resolved' from the reopen chip.

None of these turns writes anything. Each mutates the case in memory and
returns it; the turn commits once, at the service, with the report rows a
confirm adds to the turn's ``TurnCommitPlan`` (#1882).
"""

import logging
from typing import Optional

from faultmaven.core.investigation.lifecycle_metrics import (
    confirmation_click_refused_total,
)
from faultmaven.core.investigation.milestone_engine.regeneration import (
    _remaining_regens_for,
)
from faultmaven.core.investigation.milestone_engine.turn_commit import TurnCommitPlan
from faultmaven.core.investigation.milestone_engine.turn_records import (
    _finish_deterministic_turn,
)
from faultmaven.core.investigation.narration.codes import OfferCode
from faultmaven.core.investigation.narration.fix_verification import content_by_id
from faultmaven.core.investigation.narration.offers import record_params, render_offer
from faultmaven.core.investigation.offer_projection import project_offers
from faultmaven.core.investigation.offers import open_terminal_offer
from faultmaven.core.investigation.problem_status import (
    false_alarm_close_declined_at,
    problem_on_hold,
)
from faultmaven.core.investigation.terminal_transitions import (
    cause_recheck_names,
    open_disposition_offer,
)
from faultmaven.modules.case.contracts import (
    AnswerVia,
    CaseState,
    ConfirmationGap,
    OfferBasis,
    OfferKind,
    ResolutionReason,
    ResolutionVerdict,
)

from .cause_state import (
    _count_gate1_turn,
    _gate1_statement_presentation,
    _investigation_confirmation_suggestions,
)
from .progress import confirmed_transition_arms
from .stage_gates import declined_close_card
from .statement_revision import revision_presentation
from .terminal_replies import (
    _build_resolution_confirmation,
    _compose_terminal_reply,
    _reply_outcome,
    _select_ack_follow_ups,
    count_unreadable_record,
)
from .transition_consent import (
    TYPED_CONFIRMATION_LINE,
    TYPED_DECLINE_LINE,
    OfferRefusal,
)

logger = logging.getLogger(__name__)

#: The first line of the reply to a confirmation click that names no standing
#: offer (#1812, ruling (a)). Also the reply to a click that named no offer at
#: all (``untargeted``): from the user's side both are a button for an offer
#: that is not the one open now.
STALE_OFFER_LINE = "That button was for an earlier offer that's no longer open."


async def _confirm_pending_transition(
    report_service,
    repository,
    terminal,
    *,
    case,
    plan: TurnCommitPlan,
    upload_report,
    user_message,
    confirmed_via,
    via: AnswerVia,
):
    """Execute the accepted offer: transition, render the closure/resolution report and compose the ack turn.

    ``repository`` is read for the regeneration count only. The report row
    goes into ``plan`` and commits with the terminal state, in the turn's one
    transaction: a turn whose commit fails leaves no CLOSED/RESOLVED state and
    no report (#1882).
    """
    from faultmaven.core.investigation.terminal_transitions import (
        confirm_open_offer,
    )

    # The confirming ACTOR (ADR-020 D6): the turn's principal, which is the
    # case's effective driver — no one else may submit a turn.
    executed = confirm_open_offer(case, case.effective_driver_id, via=via)
    if not executed:
        # INV-37 resolve-preservation: the accepted CLOSE pivoted to a
        # RESOLVED offer (the case became resolvable). Nothing terminal
        # committed — present the resolve confirmation instead of a CLOSED
        # report, which would falsely record the case as closed-unresolved.
        # The pivot's message is the SUGGEST_RESOLVE prose the guard computed
        # and stored on the resolve offer (the same text the proposal-time
        # pivot shows, and it renders the no-record out-of-band fix correctly,
        # which _build_resolution_confirmation does not).
        resolve_msg = open_terminal_offer(case).summary
        turn_metadata = _finish_deterministic_turn(
            case,
            user_message or "",
            resolve_msg,
            upload_report,
            progress_made=False,
        )
        return {
            "agent_response": resolve_msg,
            "suggested_follow_ups": project_offers(case).pair,
            "case_updated": case,
            "metadata": turn_metadata,
        }

    # Synchronous summary render, its row added to the plan so it commits
    # with the terminal state (the report row FKs to the case, which the same
    # transaction writes first). Returns rendered markdown on success, a skip
    # note when the gate blocks generation, a failure note when the render
    # raised, or None when no report service is configured. The second tuple
    # element flags a render failure so the ack-turn can offer the regen
    # affordance (G2 — there's no inline summary to be noisy next to when
    # generation failed).
    (
        summary_payload,
        summary_failed,
    ) = await terminal.auto_generate_report(case, plan=plan)

    agent_response = _compose_terminal_reply(case, summary_payload)
    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        agent_response,
        upload_report,
        progress_made=True,
        **confirmed_transition_arms(case, executed, confirmed_via),
    )

    # Closure-ack follow-ups depend on whether
    # generation succeeded. Success: minimal
    # suggestions (the summary is rendered inline,
    # so a regen card next to it would be noise).
    # Failure: include the regen affordance so the
    # user can retry immediately — the "noise next
    # to inline summary" rationale doesn't apply
    # when there's no summary inline.
    remaining = await _remaining_regens_for(
        report_service, repository, case, pending=plan.pending_reports()
    )
    follow_ups = _select_ack_follow_ups(case, summary_failed, remaining)

    return {
        "agent_response": agent_response,
        "suggested_follow_ups": follow_ups,
        "case_updated": case,
        "metadata": turn_metadata,
    }


#: The reply to a bare "no" to closing on a false-alarm finding. "Remains open
#: for further investigation" would be untrue there: nothing is investigated on
#: a false alarm, the case holds until one of two things moves it, and a user
#: on a client with no status menu needs to be told the close is still theirs.
FALSE_ALARM_HOLD_REPLY = (
    "Understood, the case stays open. It holds on the finding that the "
    "reported problem was not present, so nothing more is investigated unless "
    "one of two things moves it: new evidence of a different problem, or "
    "information showing the reported problem was real (that disputes the "
    "finding). I won't ask about closing again on this finding; the close "
    "stays available whenever you want it."
)


def _decline_bare_reply(*, case, upload_report, user_message):
    """Reply to a bare (non-substantive) decline of the open CLOSE offer,
    leaving the case open. Only a close reaches it: a declined resolution is
    always answered by the model (#2223, ruling (b)).

    On a false-alarm close the decline was just recorded with the finding as
    its premise, and the reply says what the hold is and how it moves, with the
    close card (``declined_close_card``) as its one follow-up (#1889). Any other
    close gets the plain reply; one the user declines while their resolve
    decline stands (#2360) carries the "Mark it resolved" chip (#1895) and
    the "Close without resolving" chip beside it (#2222).
    """
    follow_ups: list = []
    projection = project_offers(case)
    if false_alarm_close_declined_at(case) is not None:
        agent_response = FALSE_ALARM_HOLD_REPLY
        follow_ups = [declined_close_card("false_alarm")]
    else:
        agent_response = "Understood. The case remains open for further investigation."
        if projection.reopen_chip is not None:
            follow_ups = [projection.reopen_chip, projection.close_chip]
    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        agent_response,
        upload_report,
        progress_made=False,
    )

    return {
        "agent_response": agent_response,
        "suggested_follow_ups": follow_ups,
        "case_updated": case,
        "metadata": turn_metadata,
    }


def _pending_transition_reask(case) -> tuple[str, list]:
    """The open offer's re-ask text and its confirmation pair.

    The pair names the offer by its ``proposal_id`` (#1812). The last
    paragraph says what a typed confirmation and a typed decline must look
    like (#1814, ruling (b); #2222, ruled copy 2026-11-02): a typed reply
    answers only when it is one bare consent or decline token (#1783, #1813),
    so it names the "Not yet" click too.
    """
    summary = open_terminal_offer(case).summary
    ask = (
        "Please select one of the options above to continue.\n\n"
        f"{TYPED_CONFIRMATION_LINE} {TYPED_DECLINE_LINE}"
    )
    agent_response = ask if not summary else f"{summary}\n\n{ask}"
    return agent_response, project_offers(case).pair


def _represent_pending_transition(*, case, upload_report, user_message):
    """Re-present the pending transition's options when the user's reply answered neither yes nor no.

    Every time it is asked for, and recording nothing: a re-ask is never a
    refusal and never withdraws the proposal (#1783, ruling (a)).
    """
    agent_response, follow_ups = _pending_transition_reask(case)

    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        agent_response,
        upload_report,
        progress_made=False,
    )

    return {
        "agent_response": agent_response,
        "suggested_follow_ups": follow_ups,
        "case_updated": case,
        "metadata": turn_metadata,
    }


def _refuse_offer_click(
    *,
    case,
    upload_report,
    user_message,
    standing: Optional[str],
    reason: OfferRefusal,
):
    """Refuse a confirmation click that does not name the offer standing now (#1812).

    Nothing executes, nothing is withdrawn and no refusal is recorded. The
    reply is ``STALE_OFFER_LINE`` and then the standing offer again, exactly as
    the gate re-asks any non-answer: ``standing="terminal"`` re-shows the
    pending transition with its pair, ``"gate1"`` re-shows the problem
    statement with its pair, ``"revision"`` re-shows the revised statement
    with its pair, and ``None`` (nothing a click can answer is standing) is the
    line alone. No LLM call on any of them.
    """
    follow_ups: list = []
    agent_response = STALE_OFFER_LINE
    presentation: Optional[str] = None
    if standing == "terminal":
        reask, follow_ups = _pending_transition_reask(case)
        agent_response = f"{STALE_OFFER_LINE}\n\n{reask}"
    elif standing == "gate1":
        presentation = _gate1_statement_presentation(case)
        agent_response = f"{STALE_OFFER_LINE}\n\n{presentation}"
        follow_ups = _investigation_confirmation_suggestions(case)
    elif standing == "revision":
        agent_response = f"{STALE_OFFER_LINE}\n\n{revision_presentation(case)}"
        follow_ups = project_offers(case).pair

    confirmation_click_refused_total.labels(
        gate=standing or "none", reason=reason
    ).inc()
    logger.info(
        "confirmation_click_refused",
        extra={
            "case_id": case.case_id,
            "turn": case.current_turn,
            "gate": standing or "none",
            "reason": reason,
        },
    )

    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        agent_response,
        upload_report,
        progress_made=False,
    )

    if presentation is not None:
        # INV-01's pair, through the one helper ``_compose_turn_reply`` uses.
        _count_gate1_turn(case, presentation, agent_response)

    return {
        "agent_response": agent_response,
        "suggested_follow_ups": follow_ups,
        "case_updated": case,
        "metadata": turn_metadata,
    }


def _close_on_explicit_intent(
    *,
    assess_closure_readiness,
    case,
    upload_report,
    user_message,
    metadata=None,
):
    """Handle an explicit status_transition intent to 'closed': open the menu
    close, or its INV-37 resolve pivot, per closure readiness. ``metadata``:
    the engine turn's, whose notices and repairs the turn records (#3343)."""
    if case.state not in (
        CaseState.INQUIRY,
        CaseState.INVESTIGATING,
    ):
        raise ValueError(f"Cannot transition to CLOSED from {case.state.value}")

    from faultmaven.core.investigation.terminal_transitions import (
        assess_close_summary,
        close_pivots_to_resolve,
    )

    # Use closure readiness for a meaningful summary, and pivot to RESOLVED
    # if the case confirms its resolution (SUGGEST_RESOLVE — symmetric to the
    # model path's SUGGEST_CLOSE pivot for the opposite direction), unless the
    # user declined that resolution (#2360). The user's own offer: never bound
    # by a decline (``offers.binding_decline``).
    closure = assess_closure_readiness(case)
    if close_pivots_to_resolve(case, closure.verdict):
        record = open_disposition_offer(
            case,
            kind=OfferKind.RESOLVE,
            basis=OfferBasis.MENU,
            summary=closure.message,
        )
        logger.info(
            f"User dropdown-requested CLOSED for case {case.case_id} but "
            f"verdict=SUGGEST_RESOLVE; pivoting to a RESOLVED offer."
        )
    else:
        if closure.verdict == closure.SUGGEST_RESOLVE:
            # A resolve decline stands: the close closes, so it is asked about
            # as a close, not with the pivot's "mark it resolved instead?".
            closure = assess_close_summary(case)
        # closure_reason is derived inside open_disposition_offer from case state.
        record = open_disposition_offer(
            case,
            kind=OfferKind.CLOSE,
            basis=OfferBasis.MENU,
            summary=closure.message,
        )
        logger.info(
            f"Proposed CLOSED transition for case {case.case_id} via dropdown "
            f"(pending user confirmation)"
        )
    # The user's own offer, which no decline binds; handled as every opener.
    if record is not None:
        case.offer_record = record

    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        closure.message,
        upload_report,
        progress_made=False,
        own=metadata,
    )
    return {
        "agent_response": closure.message,
        "suggested_follow_ups": project_offers(case).pair,
        "case_updated": case,
        "metadata": turn_metadata,
    }


#: The reopen chip's reply when the record it decides from cannot be read
#: this turn (#3053 Q11, ruled copy): nothing is opened.
RECORD_UNREADABLE_LINE = (
    "This case can't be marked resolved right now: the case record could not "
    "be read this turn."
)

#: The reopen chip's refusal when the record no longer holds a resolution
#: the user can confirm; the readiness ask follows.
_NO_LONGER_STANDS = (
    "This case can't be marked resolved right now: the confirmation that "
    "earned the resolution no longer stands."
)


def _kept_chips(case) -> list:
    """The case's reopen and close chips, which a refused chip reply keeps:
    Slack has no other way to close, and its close chip is built only beside
    this one (#2222). Empty when the case has no reopen chip."""
    projection = project_offers(case)
    if projection.reopen_chip is None:
        return []
    return [projection.reopen_chip, projection.close_chip]


def _fail_closed(case) -> tuple[str, list]:
    """The chip's reply when the record cannot be read this turn (#3053 Q11):
    the ruled line, with the case's chips, empty when the projection raises
    too."""
    try:
        chips = _kept_chips(case)
    except Exception:  # noqa: BLE001 — the reply stands without its chips
        logger.exception("Case %s: the reply's chips could not be built", case.case_id)
        chips = []
    return RECORD_UNREADABLE_LINE, chips


def _chip_refusal(case, outcome, held) -> tuple[str, list]:
    """The reopen chip's refusal and its chips (#3053 S3d-2): the record's
    readiness ask (``record_params`` for ``RESOLUTION_NEEDS_INFO``), every
    record fact from the fold the chip decided on, and the content the ask
    names read beside it: ``held``, the held check's content by its id, and
    under that gap the cause re-check's names (``cause_recheck_names``, which
    reads the latest fix window outside the fold). A held check with no text
    fails closed, counted once."""
    resolution = outcome.resolution
    if resolution.reason == ResolutionReason.PENDING_CHECK:
        # The confirmation stands; a check the agent asked for after the fix
        # is pending (#1906 D5.2), and the ask says so, keeping the chips.
        if held is None:
            logger.error(
                "Case %s: the held check %s has no text",
                case.case_id,
                resolution.pending_check_need_id,
            )
            count_unreadable_record()
            return _fail_closed(case)
        params = record_params(OfferCode.RESOLUTION_NEEDS_INFO, {}, outcome, held.text)
        return render_offer(OfferCode.RESOLUTION_NEEDS_INFO, params), _kept_chips(case)
    names = (
        cause_recheck_names(case)
        if ConfirmationGap.RELIEF_WITHOUT_CAUSE_RECHECK in resolution.confirmation_gaps
        else {}
    )
    params = record_params(OfferCode.RESOLUTION_NEEDS_INFO, names, outcome, None)
    ask = render_offer(OfferCode.RESOLUTION_NEEDS_INFO, params)
    return (f"{_NO_LONGER_STANDS}\n\n{ask}" if ask else _NO_LONGER_STANDS), []


def _resolve_on_reopen_chip(*, case, upload_report, user_message):
    """Handle the "Mark it resolved" chip: re-open the resolution the user
    declined, as an offer the user confirms on the next step (#1895).

    Reached only with the chip's key admitted (``resolve_reopen_admitted``, at
    the service boundary and again at the engine's guard): RESOLVED is not
    user-selectable, and this is the engine's own declined offer coming back,
    not a request for the state. It OPENS an offer and never confirms
    (INV-03): the canonical confirmation pair follows, as on every other
    opener. The user's own offer, so the decline does not bind it.

    The bar is read here, from one fold of the record (``_reply_outcome``,
    #3053 S3d-2): the offer is made only when the record's resolution verdict
    is READY, the bar step 2 applies to the model's proposal, and not while
    the problem statement is on hold (a revision awaiting the user, when no
    transition is proposed). The verdict and every record fact the
    confirmation and the refusal's ask state come from that same fold; the
    content they name is read beside it (``_chip_refusal``). Otherwise nothing
    is opened or recorded, and the reply says why; when the fold raises, or
    the held check's text cannot be read, it says the record could not be
    read, counted once.
    """
    if problem_on_hold(case):
        agent_response = (
            "This case can't be marked resolved while its problem statement is "
            "in question. Answer the revised statement first."
        )
        turn_metadata = _finish_deterministic_turn(
            case,
            user_message or "",
            agent_response,
            upload_report,
            progress_made=False,
        )
        return {
            "agent_response": agent_response,
            "suggested_follow_ups": [],
            "case_updated": case,
            "metadata": turn_metadata,
        }

    outcome = _reply_outcome(case)
    if outcome is None:
        agent_response, follow_ups = _fail_closed(case)
    elif outcome.resolution.verdict != ResolutionVerdict.READY:
        logger.info(
            f"Reopen chip for case {case.case_id} refused: resolution readiness "
            f"is {outcome.resolution.verdict} (missing: "
            f"{outcome.resolution.missing})."
        )
        need_id = outcome.resolution.pending_check_need_id
        pending = outcome.resolution.reason == ResolutionReason.PENDING_CHECK
        held = content_by_id(case, need_id) if pending and need_id else None
        agent_response, follow_ups = _chip_refusal(case, outcome, held)
    else:
        agent_response = _build_resolution_confirmation(case, outcome)
        record = open_disposition_offer(
            case,
            kind=OfferKind.RESOLVE,
            basis=OfferBasis.REOPEN,
            summary=agent_response,
        )
        if record is not None:
            case.offer_record = record
        follow_ups = project_offers(case).pair
        logger.info(
            f"Opened a RESOLVED offer for case {case.case_id} from the reopen "
            f"chip (pending user confirmation)"
        )

    turn_metadata = _finish_deterministic_turn(
        case,
        user_message or "",
        agent_response,
        upload_report,
        progress_made=False,
    )
    return {
        "agent_response": agent_response,
        "suggested_follow_ups": follow_ups,
        "case_updated": case,
        "metadata": turn_metadata,
    }
