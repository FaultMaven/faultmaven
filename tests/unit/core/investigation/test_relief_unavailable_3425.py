"""The user's answer that the relief offered cannot be carried out (#3425).

A run offered relief through an alternate route; the user said they could not
assess whether one exists. That is not a decline, and the offer had no other
way out of awaiting an answer, so the relief rule ("not while a mitigation
awaits the user's answer") held every later relief for seventeen turns,
including one the user could act on. ``relief: unavailable`` takes the offer
out of awaiting an answer with its own stamp, writes no decline, and renders
RELIEF UNAVAILABLE so the same relief is not offered again.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.milestone_engine.stage_gates import (
    held_relief_names,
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
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    _URGENCY_RECOGNITION_BLOCK,
)
from faultmaven.core.investigation.prompts.templates.fallback import (
    fallback_relief_line,
)
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    AnswerVia,
    InvestigationActionType,
    is_workaround_downgrade,
)
from tests.unit.core.investigation import test_relief_held_in_replay_order_3336 as held
from tests.unit.core.investigation.test_mitigation_record_2100 import (
    _feedback,
    _pending,
)
from tests.unit.core.investigation.test_refutation_needs_data_1911 import _engine
from tests.unit.core.investigation.test_relief_decline_on_record_3332 import (
    _OFFER,
    _declined_line,
    _mitigations,
    _prompt,
    _turn,
    _workaround,
)

pytestmark = pytest.mark.unit

_NOT_RECORDED = "SYSTEM: relief unavailable was not recorded"


def _unavailable_line(prompt: str) -> list[str]:
    return [ln for ln in prompt.splitlines() if ln.startswith("RELIEF UNAVAILABLE:")]


async def test_unavailable_takes_the_offer_out_of_awaiting_and_writes_no_decline():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(eng, case, 6, relief="unavailable")

    (offer,) = _mitigations(case)
    assert (offer.state, offer.unavailable_in_turn) == ("rejected", 6)
    assert offer.declined_in_turn is None
    assert case.progress.relief_declined_in_turn is None
    assert _NOT_RECORDED not in _feedback(meta)
    prompt = _prompt(case)
    assert f"ACTION_ID: {offer.action_id}" not in prompt
    assert _declined_line(prompt) == []
    assert _unavailable_line(prompt) == [
        "RELIEF UNAVAILABLE: the user cannot carry out this relief, so do not "
        "offer it again; a different relief the user can act on may still be "
        f"offered: said at turn 6: {_OFFER}"
    ]


async def test_a_different_relief_offered_beside_it_stands_pending():
    """The answer rejects what awaited an answer before this response, never
    the offer it minted; the new offer is the pending action."""
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, solutions=[_workaround()], relief="unavailable")

    old, new = _mitigations(case)
    assert (old.state, old.unavailable_in_turn) == ("rejected", 6)
    assert (new.state, new.unavailable_in_turn) == ("pending", None)
    prompt = _prompt(case)
    assert f"ACTION_ID: {new.action_id}" in prompt
    (line,) = _unavailable_line(prompt)
    assert _OFFER in line


async def test_unavailable_beside_a_registering_acceptance_changes_nothing():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(eng, case, 6, mitigation_accepted=True, relief="unavailable")

    assert [a.state for a in _mitigations(case)] == ["accepted"]
    assert _mitigations(case)[0].unavailable_in_turn is None
    assert _feedback(meta).count(_NOT_RECORDED) == 1
    assert _unavailable_line(_prompt(case)) == []


async def test_the_schema_reads_unavailable():
    body = {
        "agent_response": "Understood.",
        "state_updates": {"milestones": {"relief": "unavailable"}},
    }
    parsed = _validate_with_degradation(body, InvestigationResponse_Diagnosis)
    assert parsed.state_updates.milestones.relief == "unavailable"


async def test_the_reduced_turn_holds_relief_after_an_unavailable_offer():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="unavailable")
    line = fallback_relief_line(case, NarrationFold(case))
    assert "reported unavailable" in line
    assert "do not offer relief again on this reduced turn" in line


def test_a_held_answer_is_named_by_its_value():
    assert held_relief_names({"relief": "unavailable"}) == ["relief unavailable"]
    assert held_relief_names({"relief": "declined"}) == ["relief declined"]


def test_the_relief_rule_holds_only_an_offer_awaiting_an_answer():
    block = " ".join(_URGENCY_RECOGNITION_BLOCK.split())
    assert "recorded declined or unavailable" in block
    assert "`unavailable`" not in block, "the instruction is the per-turn cue"


def _cue_lines(prompt: str) -> list[str]:
    return [ln for ln in prompt.splitlines() if ln.startswith("IF_UNAVAILABLE:")]


@pytest.mark.parametrize("kind", ["mitigation", "downgraded workaround"])
async def test_the_cue_renders_under_a_displayed_relief_offer(kind):
    eng, (case, _shown) = _engine(), _pending()
    (offer,) = _mitigations(case)
    if kind == "downgraded workaround":
        offer.action_type = InvestigationActionType.DIAGNOSTIC
        offer.downgrade_reason = NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON
        assert is_workaround_downgrade(offer), "premise"
    prompt = _prompt(case)
    assert f"ACTION_ID: {offer.action_id}" in prompt
    (cue,) = _cue_lines(prompt)
    assert "set relief to unavailable" in cue
    assert "not yet having done it is not unavailable" in cue
    pending = prompt.split("<pending_action>\nACTION_ID")[1].split("</pending_action>")[
        0
    ]
    assert cue in pending


@pytest.mark.parametrize(
    "kind", [InvestigationActionType.SOLUTION, InvestigationActionType.DIAGNOSTIC]
)
async def test_the_cue_is_absent_under_any_other_action(kind):
    eng, (case, _shown) = _engine(), _pending()
    (offer,) = _mitigations(case)
    offer.action_type = kind
    prompt = _prompt(case)
    assert f"ACTION_ID: {offer.action_id}" in prompt
    assert _cue_lines(prompt) == []


# --- the answer names one offer (#3425 review, B7) ---------------------------

_REGION = "fail over to region b"


async def test_unavailable_answers_the_displayed_offer_only():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, solutions=[_workaround(_REGION)])
    m1, m2 = _mitigations(case)
    assert f"ACTION_ID: {m2.action_id}" in _prompt(case), "premise: M2 displayed"

    await _turn(eng, case, 7, relief="unavailable")
    assert (m1.state, m1.unavailable_in_turn) == ("pending", None)
    assert (m2.state, m2.unavailable_in_turn) == ("rejected", 7)
    prompt = _prompt(case)
    (line,) = _unavailable_line(prompt)
    assert _REGION in line and _OFFER not in line
    assert f"ACTION_ID: {m1.action_id}" in prompt
    assert len(_cue_lines(prompt)) == 1


async def test_unavailable_answers_a_mitigation_before_a_downgraded_workaround():
    eng, (case, _shown) = _engine(), _pending()
    (m,) = _mitigations(case)
    w = m.model_copy(
        update={
            "action_id": "act_restart",
            "action_type": InvestigationActionType.DIAGNOSTIC,
            "description": "restart the order pods",
            "downgrade_reason": NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
            "proposed_in_turn": 6,
        }
    )
    case.proposed_actions.append(w)
    await _turn(eng, case, 7, relief="unavailable")
    assert (m.state, m.unavailable_in_turn) == ("rejected", 7)
    assert (w.state, w.unavailable_in_turn) == ("pending", None)


# --- beside an acceptance (B5) ------------------------------------------------


async def test_unavailable_beside_the_acceptance_of_a_relief_it_mints_applies():
    eng, (case, _shown) = _engine(), _pending()
    meta = await _turn(
        eng,
        case,
        6,
        solutions=[_workaround(_REGION)],
        relief="unavailable",
        mitigation_accepted=True,
    )
    old, new = _mitigations(case)
    assert (old.state, old.unavailable_in_turn) == ("rejected", 6)
    assert (new.state, new.unavailable_in_turn) == ("accepted", None)
    assert _NOT_RECORDED not in _feedback(meta)


async def test_unavailable_after_an_earlier_acceptance_applies():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, solutions=[_workaround(_REGION)])
    await _turn(eng, case, 7, mitigation_accepted=True)
    old, new = _mitigations(case)
    assert (old.state, new.state) == ("pending", "accepted"), "premise"

    meta = await _turn(eng, case, 8, relief="unavailable")
    assert (old.state, old.unavailable_in_turn) == ("rejected", 8)
    assert _NOT_RECORDED not in _feedback(meta)
    assert f"ACTION_ID: {old.action_id}" not in _prompt(case)


# --- nothing awaiting (B3) ------------------------------------------------


async def test_unavailable_with_no_relief_offer_on_the_case_says_so():
    eng, (case, _shown) = _engine(), _pending()
    case.proposed_actions.clear()
    meta = await _turn(eng, case, 6, relief="unavailable")
    assert (
        "SYSTEM: relief unavailable was not recorded: no relief offer awaits an "
        "answer."
    ) in _feedback(meta)


async def test_unavailable_beside_only_the_offer_it_mints_says_so():
    eng, (case, _shown) = _engine(), _pending()
    case.proposed_actions.clear()
    meta = await _turn(
        eng, case, 6, solutions=[_workaround(_REGION)], relief="unavailable"
    )
    (new,) = _mitigations(case)
    assert (new.state, new.unavailable_in_turn) == ("pending", None)
    assert _feedback(meta).count(_NOT_RECORDED) == 1


# --- the name a refusal gives it (B2) -----------------------------------------


async def test_a_ref_to_an_unavailable_offer_is_not_called_declined():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="unavailable")
    (offer,) = _mitigations(case)
    meta = await _turn(
        eng, case, 7, solution_accepted=True, accepted_action_ref=offer.action_id
    )
    (refusal,) = [ln for ln in _feedback(meta).splitlines() if offer.action_id in ln]
    assert "(reported unavailable: to take it up, re-propose it" in refusal
    assert "declined" not in refusal


# --- a decline and an unavailable answer: the later governs (B4) --------------

_MAY = "a different relief the user can act on may still be offered"


async def _declined_then_unavailable():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="declined")
    await _turn(eng, case, 7, solutions=[_workaround(_REGION)])
    await _turn(eng, case, 8, relief="unavailable")
    return eng, case


async def test_an_unavailable_re_offer_after_a_decline_lifts_the_decline_line():
    _eng, case = await _declined_then_unavailable()
    prompt = _prompt(case)
    assert _declined_line(prompt) == []
    (line,) = _unavailable_line(prompt)
    assert _MAY in line


async def test_a_decline_after_an_unavailable_answer_withholds_the_permission():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="unavailable")
    await _turn(eng, case, 9, relief="declined")
    prompt = _prompt(case)
    assert len(_declined_line(prompt)) == 1
    (line,) = _unavailable_line(prompt)
    assert _MAY not in line


async def test_a_new_decline_after_both_renders_the_decline_again():
    eng, case = await _declined_then_unavailable()
    await _turn(eng, case, 9, relief="declined")
    prompt = _prompt(case)
    assert len(_declined_line(prompt)) == 1
    (line,) = _unavailable_line(prompt)
    assert _MAY not in line


# --- held with a discarded workaround (B1) ------------------------------------


@pytest.mark.parametrize("how", ["decline", "menu"])
async def test_a_held_unavailable_after_a_discarded_workaround_is_not_recorded(how):
    U = {"relief": "unavailable"}
    engine, case, _metas = await held._hold(
        held._offers(held._m0), [((), held.N), ((_workaround,), held.N), ((), U)]
    )
    case, notices = await held._end(engine, case, how)
    if how == "menu":
        case.current_turn += 1
        await engine.process_turn(case=case, user_message="no", redaction_ctx=None)
        notices = "\n".join(case.turn_history[-1].system_notices)
    (offer,) = _mitigations(case)
    assert (offer.state, offer.unavailable_in_turn) == ("pending", None)
    assert (
        "SYSTEM: relief unavailable from turn 6 not recorded: held with a "
        "workaround that was discarded with the revision."
    ) in notices


@pytest.mark.parametrize("answer", ["unavailable", "declined"])
async def test_the_replay_discards_a_held_unavailable_but_keeps_a_decline(answer):
    steps = [((), held.N), ((_workaround,), held.N), ((), {"relief": answer})]
    engine, case, _metas = await held._hold(held._offers(held._m0), steps)
    pending_revision(case).staged[1].updates["solutions_to_add"][0][
        "solution_type"
    ] = "x"
    meta: dict = {}
    case.current_turn = 7
    await confirm_revision(engine.responses, case, meta, via=AnswerVia.CLICK)
    (offer,) = _mitigations(case)
    if answer == "unavailable":
        assert (offer.state, offer.unavailable_in_turn) == ("pending", None)
        assert "relief unavailable from turn 6 not recorded" in _feedback(meta)
    else:
        assert (offer.state, offer.declined_in_turn) == ("rejected", 6)


# --- delta review of the ruling's build -----------------------------------------


async def test_a_held_unavailable_is_decided_as_the_same_live_turns_decide_it():
    """The workaround held before the answer is minted by the time the answer
    is decided, as on live turns (#3336): the answer is to it, and the line
    names no offer turn the replay moved."""
    U = {"relief": "unavailable"}
    steps = [((), held.N), ((_workaround,), held.N), ((), U)]
    engine, case, _metas = await held._hold(held._offers(held._m0), steps)
    meta: dict = {}
    case.current_turn = 7
    await confirm_revision(engine.responses, case, meta, via=AnswerVia.CLICK)
    old, minted = _mitigations(case)
    assert minted.proposed_in_turn > 6, "premise: minted at the replay"
    assert (old.state, old.unavailable_in_turn) == ("pending", None)
    assert (minted.state, minted.unavailable_in_turn) == ("rejected", 6)
    assert "offered at turn" not in "\n".join(_unavailable_line(_prompt(case)))


async def test_accepting_an_offer_already_carried_out_does_not_refuse_the_answer():
    """The acceptance took an offer that no longer awaited an answer (INV-49:
    reported carried out), so the answer to the displayed workaround stands."""
    eng, (case, _shown) = _engine(), _pending()
    (m,) = _mitigations(case)
    m.reported_done_in_turn = 5
    w = m.model_copy(
        update={
            "action_id": "act_restart",
            "action_type": InvestigationActionType.DIAGNOSTIC,
            "description": "restart the order pods",
            "downgrade_reason": NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
            "reported_done_in_turn": None,
            "proposed_in_turn": 6,
        }
    )
    case.proposed_actions.append(w)
    meta = await _turn(eng, case, 7, mitigation_accepted=True, relief="unavailable")
    assert m.state == "accepted", "premise: the acceptance took M"
    assert (w.state, w.unavailable_in_turn) == ("rejected", 7)
    assert _NOT_RECORDED not in _feedback(meta)


async def test_a_later_decline_withholds_the_leave_while_a_re_offer_awaits():
    eng, (case, _shown) = _engine(), _pending()
    await _turn(eng, case, 6, relief="unavailable")
    await _turn(eng, case, 8, relief="declined")
    await _turn(eng, case, 9, solutions=[_workaround(_REGION)])
    prompt = _prompt(case)
    assert _declined_line(prompt) == [], "premise: a re-offer awaits"
    (line,) = _unavailable_line(prompt)
    assert _MAY not in line
