"""#3332: a declined relief offer is the case's record, not only a journal
entry.

The relief rule recorded a decline as a ``user_context`` journal entry, the
first channel the prompt cuts, while the declined MITIGATION stayed
``pending`` and kept rendering as awaiting an answer. Now the model sets
``milestones.relief: declined``; the stage gate alone records the turn on the
case and rejects every relief offer (a MITIGATION, or a workaround downgraded
to DIAGNOSTIC) that awaited an answer before that response, never one it
minted, and RELIEF DECLINED renders it beside ``<pending_action>`` on every
turn. Beside an acceptance in the same response that registers, or one held
on the open revision, on a record not accepted, with a MITIGATION pending or
a WORKAROUND staged, or on an accepted mitigation, the decline changes
nothing; beside any other held acceptance it records, and leaves pending the
downgraded workaround the replay stamps. Driven through the real
``_apply_investigation_updates``; no live LLM.
"""

import re

import pytest

from faultmaven.core.investigation.cause_assurance import has_actionable_solution
from faultmaven.core.investigation.milestone_engine.milestone_inference import (
    validate_reasoning_first,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    is_relief_offer,
    is_workaround_downgrade,
)
from faultmaven.core.investigation.milestone_engine.statement_revision import (
    confirm_revision,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _validate_with_degradation,
)
from faultmaven.core.investigation.problem_status import pending_revision
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.fallback import (
    fallback_relief_line,
    get_fallback_prompt_for_case,
)
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    MilestoneUpdates,
    SolutionToAdd,
)
from faultmaven.modules.case.contracts import (
    AnswerVia,
    ClosureReason,
    InvestigationActionType,
    JournalEntry,
    MitigationRecord,
    Solution,
    SolutionType,
)
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.test_mitigation_record_2100 import (
    _feedback,
    _pending,
)
from tests.unit.core.investigation.test_refutation_needs_data_1911 import (
    _DSU,
    _apply,
    _engine,
)
from tests.unit.modules.report.test_report_solution_section import _closed

pytestmark = pytest.mark.unit

_MITIGATION = InvestigationActionType.MITIGATION
_OFFER = "route orders to the replica"
_NOT_RECORDED = "SYSTEM: relief declined was not recorded"


def _workaround(text: str = "drain the primary and serve reads from cache"):
    return SolutionToAdd(
        solution_type="workaround",
        description=text,
        estimated_impact="orders answer again",
        risks="stale reads",
    )


async def _turn(eng, case, turn: int, *, solutions=(), **milestones) -> dict:
    case.current_turn = turn
    dsu = _DSU(
        solutions_to_add=list(solutions),
        milestones=MilestoneUpdates(**milestones) if milestones else None,
    )
    return await _apply(eng, case, dsu)


def _mitigations(case) -> list:
    return [a for a in case.proposed_actions if a.action_type == _MITIGATION]


def _prompt(case) -> str:
    return get_prompt_for_case(case, "what now?", given_tools=DEFAULT_GIVEN)


def _declined_line(prompt: str) -> list[str]:
    return [ln for ln in prompt.splitlines() if ln.startswith("RELIEF DECLINED:")]


async def test_a_decline_rejects_the_pending_offer_and_renders_from_the_record():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(eng, case, 6, relief="declined")

    (offer,) = _mitigations(case)
    assert (offer.state, offer.declined_in_turn) == ("rejected", 6)
    assert case.progress.relief_declined_in_turn == 6
    assert _NOT_RECORDED not in _feedback(meta)
    prompt = _prompt(case)
    assert f"ACTION_ID: {offer.action_id}" not in prompt
    assert _declined_line(prompt) == [
        "RELIEF DECLINED: the user declined relief at turn 6, the relief "
        f"offered at turn 5: {_OFFER}"
    ]


async def test_a_decline_and_a_new_offer_in_one_response():
    """The decline rejects what was pending before this response, never the
    offer it minted; with that one pending, no RELIEF DECLINED renders."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, solutions=[_workaround()], relief="declined")

    old, new = _mitigations(case)
    assert (old.state, old.declined_in_turn) == ("rejected", 6)
    assert (new.state, new.declined_in_turn) == ("pending", None)
    prompt = _prompt(case)
    assert f"ACTION_ID: {new.action_id}" in prompt
    assert _declined_line(prompt) == []


async def test_a_re_offer_replaces_the_line_and_a_declined_re_offer_moves_it():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="declined")
    await _turn(eng, case, 8, solutions=[_workaround()])
    assert _declined_line(_prompt(case)) == []

    await _turn(eng, case, 9, relief="declined")
    assert case.progress.relief_declined_in_turn == 9
    (line,) = _declined_line(_prompt(case))
    assert line.startswith(
        "RELIEF DECLINED: the user declined relief at turn 9, the relief "
        "offered at turn 8: drain the primary"
    )


def _long_journal(case) -> None:
    case.investigation_journal.append(
        JournalEntry(
            turn=2,
            entry_type="user_context",
            content="User declined any workaround; wants only the root-cause fix",
        )
    )
    for t in range(3, 63):
        case.investigation_journal.append(
            JournalEntry(
                turn=t,
                entry_type="finding",
                content=f"finding {t}: pool saturation on host-{t} at the gateway "
                "tier, retries climbing steadily across the window",
            )
        )


async def test_a_decline_with_no_offer_survives_the_journal_cut():
    """Refused before any offer: recorded, rendered on a prompt whose journal
    is cut, and held by the fallback."""
    eng, (case, _shown) = _engine(), _pending()
    case.proposed_actions.clear()
    _long_journal(case)
    meta = await _turn(eng, case, 70, relief="declined")

    assert case.progress.relief_declined_in_turn == 70
    assert _NOT_RECORDED not in _feedback(meta)
    prompt = _prompt(case)
    journal = re.search(
        r"<investigation_journal>\n(.*?)</investigation_journal>", prompt, re.S
    ).group(1)
    assert "entries omitted" in journal, "premise: the journal renders cut"
    assert "User declined any workaround" not in journal, "premise: cut"
    assert _declined_line(prompt) == [
        "RELIEF DECLINED: the user declined relief at turn 70"
    ]
    assert fallback_relief_line(case, NarrationFold(case)) == (
        "RELIEF: the user declined relief at turn 70; do not offer it again on "
        "this reduced turn."
    )


async def test_a_decline_on_a_hold_turn_applies_then_and_is_not_replayed():
    engine, case = revision._engine(), revision._case()
    case.proposed_actions.append(_pending()[0].proposed_actions[0])
    dsu = revision._revision_turn_with_cause_work()
    dsu.milestones = MilestoneUpdates(relief="declined")
    await revision._apply(engine, case, dsu)
    assert case.hypotheses == {}, "premise: the cause work is staged"
    assert case.progress.relief_declined_in_turn == 4
    assert _mitigations(case)[0].state == "rejected"

    case.current_turn = 5
    await confirm_revision(engine.responses, case, {}, via=AnswerVia.CLICK)
    assert case.hypotheses, "premise: the staged work replayed"
    assert case.progress.relief_declined_in_turn == 4


async def test_a_decline_beside_a_registering_acceptance_changes_nothing():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(eng, case, 6, mitigation_accepted=True, relief="declined")

    assert case.progress.relief_declined_in_turn is None
    assert [a.state for a in _mitigations(case)] == ["accepted"]
    assert _feedback(meta).count(_NOT_RECORDED) == 1
    assert "the same response accepts the mitigation" in _feedback(meta)


@pytest.mark.parametrize("settled", [None, "verified", "disposed"])
async def test_a_decline_on_an_accepted_mitigation_names_what_can_follow(settled):
    """Review item 2: proceed_unmitigated is named only where
    ``_register_disposition`` would take it: not on a settled record."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, mitigation_accepted=True)
    if settled == "verified":
        case.progress.mitigation.verified = True
    elif settled == "disposed":
        case.progress.mitigation.disposition = "declared_stable"
    meta = await _turn(eng, case, 7, relief="declined")

    assert case.progress.relief_declined_in_turn is None
    assert _feedback(meta).count(_NOT_RECORDED) == 1
    advice = "set mitigation_disposition proceed_unmitigated" in _feedback(meta)
    assert advice is (settled is None)
    assert ("the mitigation is accepted and settled" in _feedback(meta)) is bool(
        settled
    )


async def test_a_decline_beside_an_acceptance_held_on_a_hold_turn_changes_nothing():
    """Review item 1: on a revision-hold turn the acceptance is held with the
    workaround it accepts, and registers at the confirmation; the decline
    beside it records nothing and rejects nothing."""
    engine, case = revision._engine(), revision._case()
    case.proposed_actions.append(_pending()[0].proposed_actions[0])
    dsu = revision._revision_turn_with_cause_work()
    dsu.solutions_to_add = [_workaround()]
    dsu.milestones = MilestoneUpdates(relief="declined", mitigation_accepted=True)
    meta = await revision._apply(engine, case, dsu)
    assert meta.get("staged_gate_signals") == ["mitigation_accepted"], "premise"

    assert case.progress.relief_declined_in_turn is None
    assert [a.state for a in case.proposed_actions] == ["pending"]
    assert _feedback(meta).count(_NOT_RECORDED) == 1

    case.current_turn = 5
    await confirm_revision(engine.responses, case, {}, via=AnswerVia.CLICK)
    accepted = [a for a in _mitigations(case) if a.state == "accepted"]
    assert [a.description for a in accepted] == [_workaround().description]
    assert case.progress.mitigation.proposed_at_turn == accepted[0].proposed_in_turn


async def test_a_reported_but_unregistered_offer_does_not_hide_the_decline():
    """Review item 3: RELIEF DECLINED yields only to an offer <pending_action>
    renders, by the same predicate."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="declined")
    await _turn(eng, case, 8, solutions=[_workaround()])
    _old, new = _mitigations(case)
    new.reported_done_in_turn = 8
    prompt = _prompt(case)
    assert f"ACTION_ID: {new.action_id}" not in prompt, "premise"
    assert len(_declined_line(prompt)) == 1


async def test_a_ref_to_a_declined_mitigation_says_how_to_take_it_up():
    """Review item 4: the refusal does not advise accepting a declined
    action."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="declined")
    (offer,) = _mitigations(case)
    meta = await _turn(
        eng, case, 7, solution_accepted=True, accepted_action_ref=offer.action_id
    )
    text = _feedback(meta)
    assert (
        f"{offer.action_id}, a MITIGATION (declined: to take it up, re-propose it "
        "and set mitigation_accepted in the same response)" in text
    )
    assert "(set mitigation_accepted for it)" not in text


async def test_a_decline_rejects_a_downgraded_workaround():
    """Review item 5: a workaround the symptom gate downgraded is still the
    user's relief offer."""
    eng, (case, _shown) = _engine(), _pending()
    case.proposed_actions.clear()
    case.evidence.clear()
    await _turn(eng, case, 6, solutions=[_workaround()])
    (offer,) = case.proposed_actions
    assert offer.action_type == InvestigationActionType.DIAGNOSTIC, "premise"
    assert f"ACTION_ID: {offer.action_id}" in _prompt(case), "premise"

    await _turn(eng, case, 7, relief="declined")
    assert (offer.state, offer.declined_in_turn) == ("rejected", 7)
    prompt = _prompt(case)
    assert f"ACTION_ID: {offer.action_id}" not in prompt
    assert _declined_line(prompt) == [
        "RELIEF DECLINED: the user declined relief at turn 7, the relief offered "
        "at turn 6: drain the primary and serve reads from cache"
    ]


async def _downgraded(eng, case) -> object:
    """A workaround offered at 6 with no symptom row: downgraded (3D)."""
    case.proposed_actions.clear()
    case.evidence.clear()
    await _turn(eng, case, 6, solutions=[_workaround()])
    (offer,) = case.proposed_actions
    assert is_workaround_downgrade(offer), "premise"
    return offer


async def test_a_decline_leaves_an_offer_already_reported_carried_out():
    """Delta item 1: an offer the user reported carrying out awaits no
    answer, so the decline records itself and rejects nothing."""
    eng, (case, _shown) = _engine(), _pending()
    offer = await _downgraded(eng, case)
    await _turn(eng, case, 7, mitigation_accepted=True)
    assert offer.reported_done_in_turn == 7, "premise: recorded as carried out"

    await _turn(eng, case, 8, relief="declined")
    assert case.progress.relief_declined_in_turn == 8
    assert (offer.state, offer.declined_in_turn) == ("pending", None)
    assert _declined_line(_prompt(case)) == [
        "RELIEF DECLINED: the user declined relief at turn 8"
    ]


@pytest.mark.parametrize("settled", [False, True])
async def test_a_decline_beside_a_held_acceptance_on_an_accepted_record_is_refused(
    settled,
):
    """Delta item 3: on an accepted record a held acceptance cannot register
    (INV-24), so the decline gets the accepted record's line. The revision is
    staged on an unsettled record (a settled one refuses it), and the record
    settles while the revision waits."""
    engine, case = revision._engine(), revision._case()
    case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
    await revision._apply(engine, case, revision._revision_turn_with_cause_work())
    if settled:
        case.progress.mitigation.disposition = "declared_stable"
    case.current_turn = 5
    dsu = _DSU(
        solutions_to_add=[_workaround()],
        milestones=MilestoneUpdates(relief="declined", mitigation_accepted=True),
    )
    meta = await revision._apply(engine, case, dsu)
    assert meta.get("staged_gate_signals") == ["mitigation_accepted"], "premise"

    assert case.progress.relief_declined_in_turn is None
    text = _feedback(meta)
    assert text.count(_NOT_RECORDED) == 1
    assert "the same response accepts the mitigation" not in text
    assert ("the mitigation is accepted and settled" in text) is settled
    assert ("set mitigation_disposition proceed_unmitigated" in text) is not settled


def _config_change() -> SolutionToAdd:
    return SolutionToAdd(
        solution_type="config_change",
        description="raise pool size",
        estimated_impact="x",
        risks="y",
    )


def _dg(stamped=None):
    """A workaround offered at 2, downgraded (3D); on record as carried out at
    ``stamped`` when given."""
    offer = _pending()[0].proposed_actions[0]
    offer.action_type = InvestigationActionType.DIAGNOSTIC
    offer.downgrade_reason = NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON
    offer.proposed_in_turn, offer.reported_done_in_turn = 2, stamped
    return offer


async def _hold(engine, case, **milestones) -> dict:
    """A revision-hold turn whose held solution holds ``mitigation_accepted``."""
    dsu = revision._revision_turn_with_cause_work()
    dsu.solutions_to_add = [_config_change()]
    dsu.milestones = MilestoneUpdates(**milestones)
    meta = await revision._apply(engine, case, dsu)
    assert meta.get("staged_gate_signals") == ["mitigation_accepted"], "premise"
    return meta


async def _confirm(engine, case, turn: int) -> None:
    case.current_turn = turn
    await confirm_revision(engine.responses, case, {}, via=AnswerVia.CLICK)


async def test_a_held_acceptance_beside_a_downgraded_workaround_keeps_its_report():
    """Re-entry property 3: a held acceptance that only stamps the downgraded
    workaround (INV-49, at the replay) leaves the decline: it records, and
    the workaround stays pending for the replay to stamp."""
    engine, case = revision._engine(), revision._case()
    offer = _dg()
    case.proposed_actions.append(offer)
    hold_turn = case.current_turn
    meta = await _hold(engine, case, relief="declined", mitigation_accepted=True)

    assert case.progress.relief_declined_in_turn == hold_turn
    assert (offer.state, offer.declined_in_turn) == ("pending", None)
    assert _NOT_RECORDED not in _feedback(meta)

    await _confirm(engine, case, hold_turn + 1)
    assert (offer.state, offer.reported_done_in_turn) == ("pending", hold_turn)


@pytest.mark.parametrize("on_hold", [False, True])
async def test_a_decline_beside_an_acceptance_that_stamps_ends_alike_live_and_held(
    on_hold,
):
    """Re-entry E2: one case state and one response, live or on a hold turn
    and its confirmation, end equal."""
    if on_hold:
        engine, case = revision._engine(), revision._case()
    else:
        engine, (case, _shown) = _engine(), _pending()
        case.proposed_actions.clear()
    older, newer = _dg(), _dg()
    case.proposed_actions += [older, newer]
    turn = 4
    if on_hold:
        assert case.current_turn == turn, "premise"
        meta = await _hold(engine, case, relief="declined", mitigation_accepted=True)
        await _confirm(engine, case, turn + 1)
    else:
        meta = await _turn(
            engine,
            case,
            turn,
            solutions=[_config_change()],
            relief="declined",
            mitigation_accepted=True,
        )

    assert _NOT_RECORDED not in _feedback(meta)
    assert case.progress.relief_declined_in_turn == turn
    assert (older.state, older.declined_in_turn) == ("rejected", turn)
    assert (newer.state, newer.reported_done_in_turn) == ("pending", turn)


async def test_a_held_acceptance_beside_a_stamped_workaround_leaves_the_decline():
    """Re-entry E1: the newest downgraded workaround is already on record as
    carried out, so it awaits no answer: the decline records, the older offer
    is rejected, and the stamp keeps its turn."""
    engine, case = revision._engine(), revision._case()
    older, newer = _dg(), _dg(stamped=3)
    case.proposed_actions += [older, newer]
    turn = case.current_turn
    meta = await _hold(engine, case, relief="declined", mitigation_accepted=True)

    assert _NOT_RECORDED not in _feedback(meta)
    assert case.progress.relief_declined_in_turn == turn
    assert (older.state, older.declined_in_turn) == ("rejected", turn)
    await _confirm(engine, case, turn + 1)
    assert (older.state, newer.state, newer.reported_done_in_turn) == (
        "rejected",
        "pending",
        3,
    )


async def test_a_later_decline_on_the_hold_keeps_the_held_report():
    """Re-entry E3: a bare decline one response after the held acceptance
    leaves the workaround the replay stamps, and rejects the other offers."""
    engine, case = revision._engine(), revision._case()
    older, newer = _dg(), _dg()
    case.proposed_actions += [older, newer]
    hold_turn = case.current_turn
    await _hold(engine, case, mitigation_accepted=True)
    case.current_turn = hold_turn + 1
    meta = await revision._apply(
        engine, case, _DSU(milestones=MilestoneUpdates(relief="declined"))
    )
    assert pending_revision(case) is not None, "premise: still on hold"

    assert _NOT_RECORDED not in _feedback(meta)
    assert case.progress.relief_declined_in_turn == hold_turn + 1
    assert (older.state, older.declined_in_turn) == ("rejected", hold_turn + 1)
    assert (newer.state, newer.declined_in_turn) == ("pending", None)
    await _confirm(engine, case, hold_turn + 2)
    assert (newer.state, newer.reported_done_in_turn) == ("pending", hold_turn)


async def test_a_later_decline_beside_a_held_acceptance_of_a_mitigation():
    """Re-entry E3b: a bare decline one response after a held acceptance
    beside a pending MITIGATION changes nothing, with one line that does not
    say the same response, and the replay registers the acceptance."""
    engine, case = revision._engine(), revision._case()
    (offer,) = _mitigations(_pending()[0])
    case.proposed_actions.append(offer)
    hold_turn = case.current_turn
    await _hold(engine, case, mitigation_accepted=True)
    case.current_turn = hold_turn + 1
    meta = await revision._apply(
        engine, case, _DSU(milestones=MilestoneUpdates(relief="declined"))
    )

    text = _feedback(meta)
    assert text.count(_NOT_RECORDED) == 1
    assert "the same response" not in text
    assert case.progress.relief_declined_in_turn is None
    assert (offer.state, offer.declined_in_turn) == ("pending", None)
    await _confirm(engine, case, hold_turn + 2)
    assert offer.state == "accepted"
    assert case.progress.mitigation.accepted


async def test_a_decline_beside_a_held_workaround_and_its_acceptance_is_refused():
    """Statement commit R4: with no relief offer on the record, one hold-turn
    response carries a WORKAROUND, mitigation_accepted and the decline. The
    held acceptance will register, so the decline is refused with the
    held-acceptance line, and the confirmation accepts the minted
    MITIGATION."""
    engine, case = revision._engine(), revision._case()
    assert not any(map(is_relief_offer, case.proposed_actions)), "premise"
    dsu = revision._revision_turn_with_cause_work()
    dsu.solutions_to_add = [_workaround()]
    dsu.milestones = MilestoneUpdates(relief="declined", mitigation_accepted=True)
    meta = await revision._apply(engine, case, dsu)
    assert meta.get("staged_gate_signals") == ["mitigation_accepted"], "premise"

    assert case.progress.relief_declined_in_turn is None
    assert [
        ln for ln in _feedback(meta).splitlines() if ln.startswith(_NOT_RECORDED)
    ] == [
        "SYSTEM: relief declined was not recorded: a held mitigation_accepted "
        "registers when the revision is confirmed."
    ]
    await _confirm(engine, case, case.current_turn + 1)
    (minted,) = _mitigations(case)
    assert minted.state == "accepted"
    assert case.progress.mitigation.accepted
    assert case.progress.mitigation.proposed_at_turn == minted.proposed_in_turn


async def test_a_held_acceptance_with_nothing_to_register_leaves_the_decline():
    """Exception finding 4: a held non-workaround solution, no MITIGATION
    pending and no downgraded workaround: the held acceptance registers
    nothing, so the decline records."""
    engine, case = revision._engine(), revision._case()
    dsu = revision._revision_turn_with_cause_work()
    dsu.solutions_to_add = [_config_change()]
    dsu.milestones = MilestoneUpdates(relief="declined", mitigation_accepted=True)
    meta = await revision._apply(engine, case, dsu)
    assert meta.get("staged_gate_signals") == ["mitigation_accepted"], "premise"
    assert not case.progress.mitigation, "premise: no accepted record"

    assert case.progress.relief_declined_in_turn == case.current_turn
    assert _NOT_RECORDED not in _feedback(meta)


async def test_a_ref_to_a_declined_downgraded_workaround_says_when_it_downgrades():
    """Exception finding 2, worded by re-entry E4: a re-proposal is downgraded
    again while the case has no symptom row, which holds with or without
    one."""
    eng, (case, _shown) = _engine(), _pending()
    offer = await _downgraded(eng, case)
    await _turn(eng, case, 7, relief="declined")
    meta = await _turn(
        eng, case, 8, solution_accepted=True, accepted_action_ref=offer.action_id
    )
    assert (
        f"{offer.action_id}, a DIAGNOSTIC (declined: to take it up, re-propose it "
        "and set mitigation_accepted in the same response); a re-proposal is "
        "downgraded again while the case has no SYMPTOM_EVIDENCE." in _feedback(meta)
    )


async def test_a_ref_to_a_declined_downgraded_workaround_says_it_was_declined():
    """Delta item 4: its ENGINE_NOTE no longer renders, so the refusal says
    it was declined."""
    eng, (case, _shown) = _engine(), _pending()
    offer = await _downgraded(eng, case)
    await _turn(eng, case, 7, relief="declined")
    meta = await _turn(
        eng, case, 8, solution_accepted=True, accepted_action_ref=offer.action_id
    )
    text = _feedback(meta)
    assert (
        f"{offer.action_id}, a DIAGNOSTIC (declined: to take it up, re-propose it "
        "and set mitigation_accepted in the same response)" in text
    )
    assert "see its ENGINE_NOTE" not in text


async def test_the_fallback_holds_relief_on_a_downgraded_workaround():
    """Delta item 5: a downgraded workaround is a relief offer, so the
    reduced turn holds relief on it with the held-by-offer line."""
    eng, (case, _shown) = _engine(), _pending()
    await _downgraded(eng, case)
    line = fallback_relief_line(case, NarrationFold(case))
    assert line.startswith("RELIEF: a mitigation was offered on this case")
    prompt = get_fallback_prompt_for_case(case, "what now?")
    assert [ln for ln in prompt.splitlines() if ln.startswith("RELIEF:")] == [line]


async def test_a_decline_is_no_milestone():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(eng, case, 6, relief="declined")
    assert meta["milestones_completed"] == []

    response = InvestigationResponse_Diagnosis(
        agent_response="Understood.",
        state_updates=_DSU(milestones=MilestoneUpdates(relief="declined")),
    )
    ok, errors, _offending = validate_reasoning_first(response, case)
    assert (ok, errors) == (True, [])


async def test_an_off_enum_value_costs_the_field_and_is_reported():
    eng, (case, _shown) = _engine(), _pending()
    body = {
        "agent_response": "Noted.",
        "state_updates": {"milestones": {"relief": "refused"}},
    }
    parsed = _validate_with_degradation(body, InvestigationResponse_Diagnosis)
    assert parsed.state_updates.milestones.relief is None
    _case, meta = await eng.responses.process_response_structured(
        case, "no thanks", parsed
    )

    assert _mitigations(case)[0].state == "pending"
    assert (
        "SYSTEM: relief 'refused' was ignored: it is declined; the decline was "
        "not recorded." in "\n".join(meta["system_notices"])
    )


async def test_a_reversal_re_proposes_and_accepts_in_one_response():
    """Ruling Q1: a rejected action stays rejected. The re-proposal is
    accepted in the response that minted it, and the record dates the
    mitigation to it."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="declined")
    meta = await _turn(
        eng, case, 8, solutions=[_workaround(_OFFER)], mitigation_accepted=True
    )

    old, new = _mitigations(case)
    assert (old.state, new.state) == ("rejected", "accepted")
    assert "mitigation_accepted" in meta["milestones_completed"]
    assert case.progress.mitigation.proposed_at_turn == new.proposed_in_turn == 8
    assert _declined_line(_prompt(case)) == []


# ---------------------------------------------------------------------------
# What a rejected MITIGATION changes downstream (critique S3)
# ---------------------------------------------------------------------------


def _declined_workaround(case) -> None:
    commands = ["kubectl patch svc orders --replica"]
    case.solutions = [
        Solution(
            solution_type=SolutionType.WORKAROUND,
            title="Fix: route orders",
            immediate_action=_OFFER,
            commands=commands,
        )
    ]
    (offer,) = _mitigations(case)
    offer.state, offer.declined_in_turn, offer.commands = "rejected", 6, commands


def test_a_declined_workaround_is_not_an_actionable_solution():
    case, _shown = _pending()
    _declined_workaround(case)
    assert not has_actionable_solution(case)
    _mitigations(case)[0].state = "pending"
    assert has_actionable_solution(case), "control: the pending one counts"


@pytest.mark.parametrize("state", ["pending", "rejected"])
async def test_the_report_lists_no_declined_workaround(state):
    case, _shown = _pending()
    _declined_workaround(case)
    _mitigations(case)[0].state = state
    case.progress.mitigation = None
    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
    assert (_OFFER in report) is (state == "pending")


def test_an_accepted_record_renders_no_decline():
    case, _shown = _pending()
    case.progress.relief_declined_in_turn = 3
    case.proposed_actions.clear()
    case.progress.mitigation = MitigationRecord(proposed_at_turn=4, accepted=True)
    assert _declined_line(_prompt(case)) == []
