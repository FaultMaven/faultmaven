"""The reply on a turn whose offer the model's own proposal opened (#2584).

The model writes its own question, and the engine decides which act its
confirmation pair performs. The reply ends with the engine's question for the
open offer's kind, so the two name one act. Real ``process_turn`` turns with a
stubbed generator: no live LLM.
"""

from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.cause_assurance import (
    resolution_confirmation_rows,
)
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    _NARRATION_OVERCLAIM_NOTICE_PENDING,
)
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from tests.case_builders import investigating_case
from tests.unit.core.investigation import (
    test_declined_resolution_binds_the_model_1895 as t1895,
)
from tests.unit.core.investigation.test_offer_cites_its_rows_1906 import _ready_case

pytestmark = pytest.mark.unit

_ASKS_CLOSE = (
    "The incident is fully mitigated and resolved. Would you like to proceed "
    "with closing this case?"
)
_RESOLVE = "To be clear about what is on offer: shall I mark this case **resolved**?"
_CLOSE = (
    "To be clear about what is on offer: shall I **close** this case without "
    "marking it resolved?"
)
_LEAD = "To be clear about what is on offer"
_PAIR = {
    "resolve": ["Yes, mark as resolved", "Not yet, continue investigating"],
    "close": ["Yes, close this case", "Not yet, continue investigating"],
}


def _thin_case():
    return investigating_case(current_turn=3)


async def _propose(case, to_state, narration, *, placeholder=False):
    """A turn whose model reply is ``narration`` and proposes ``to_state``."""
    engine = t1895._engine()
    response = InvestigationResponse_Diagnosis(
        agent_response=narration,
        state_updates={"proposed_transition": {"to_state": to_state}},
    )
    response._agent_response_synthesized = placeholder
    engine.generator.generate_structured_output = AsyncMock(return_value=response)
    case.current_turn += 1
    return await engine.process_turn(
        case=case, user_message="all clear", redaction_ctx=None
    )


def _parts(result) -> list[str]:
    """The reply's composed parts, less the outcome statement below them."""
    parts = result["agent_response"].split("\n\n---\n\n")
    return [p for p in parts if not p.startswith("**Case record:**")]


@pytest.mark.parametrize(
    "build, to_state, kind, question",
    [
        (_ready_case, "resolved", "resolve", _RESOLVE),
        (_thin_case, "closed", "close", _CLOSE),
    ],
    ids=["resolve", "close"],
)
async def test_the_question_names_the_act_the_pair_performs(
    build, to_state, kind, question
):
    case = build()
    result = await _propose(case, to_state, _ASKS_CLOSE)
    offer = case.offer_record.open
    assert (offer.kind, offer.basis) == (kind, "model")
    assert t1895._labels(result) == _PAIR[kind]
    assert _parts(result) == [_ASKS_CLOSE, question]


async def test_a_close_the_engine_turns_into_a_resolve_says_why():
    case = _ready_case()
    result = await _propose(case, "closed", _ASKS_CLOSE)
    assert case.offer_record.open.kind == "resolve"
    assert t1895._labels(result) == _PAIR["resolve"]
    model, offered = _parts(result)
    assert (model, offered) == (_ASKS_CLOSE, case.offer_record.open.summary)
    assert offered.startswith("This case qualifies for **resolved** status")
    assert offered.endswith("Would you like to mark it **resolved** instead?")


async def test_a_resolve_the_engine_turns_into_a_close_says_why():
    case = _thin_case()
    result = await _propose(case, "resolved", "Shall I mark it resolved?")
    assert case.offer_record.open.kind == "close"
    assert t1895._labels(result) == _PAIR["close"]
    _, offered = _parts(result)
    assert offered == f"{case.offer_record.open.summary}\n\n{_CLOSE}"
    assert offered.startswith("This case has nothing investigated yet")


async def test_a_placeholder_reply_carries_the_offers_summary():
    case = _ready_case()
    result = await _propose(case, "resolved", "(no reply)", placeholder=True)
    assert _parts(result) == [f"{case.offer_record.open.summary}\n\n{_RESOLVE}"]
    assert "Here's what I have on record" in result["agent_response"]


@pytest.mark.parametrize("to_state", ["resolved", "closed"])
async def test_the_overclaim_notice_stays_once_above_the_question(to_state):
    result = await _propose(_ready_case(), to_state, "Case resolved.")
    assert result["agent_response"].count(_NARRATION_OVERCLAIM_NOTICE_PENDING) == 1
    model, notice, offered = _parts(result)
    assert (model, notice) == ("Case resolved.", _NARRATION_OVERCLAIM_NOTICE_PENDING)
    assert "**resolved**" in offered.splitlines()[-1]


async def test_a_pivots_summary_is_not_restated_in_the_case_record_line():
    """The confirmation the pivot's summary shows is new this turn, and only
    the summary says it."""
    case = _ready_case()
    rows = resolution_confirmation_rows(case)
    held = [e for e in case.evidence if e in rows]
    case.evidence = [e for e in case.evidence if e not in rows]
    await t1895._turn(t1895._engine(), case, "still looking")
    case.evidence = case.evidence + held
    result = await _propose(case, "closed", _ASKS_CLOSE)
    assert case.offer_record.open.summary in result["agent_response"]
    assert "**Case record:**" not in result["agent_response"]


async def test_no_question_without_an_offer_from_the_model():
    """An engine offer keeps its own prose, a refused proposal and a plain turn
    keep the model's."""
    engine, case = t1895._engine(), t1895._confirmed_case()
    backstop = await t1895._turn(engine, case, "errors gone")
    assert case.offer_record.open.basis == "backstop"
    plain = await t1895._turn(engine, case, "no")
    refused = await t1895._turn(engine, case, "please mark it", propose="resolved")
    assert case.offer_record.open is None
    for result in (backstop, plain, refused):
        assert _LEAD not in result["agent_response"]
