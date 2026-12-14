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
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _validate_with_degradation,
)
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
    InvestigationActionType,
    is_workaround_downgrade,
)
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
        f"offered: offered at turn 5, said at turn 6: {_OFFER}"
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
