"""#3343: a menu close's own notices reach the next prompt.

The status-menu close withdraws a revision awaiting re-confirmation and
decides its held relief answers (INV-45, #3336). It builds no prompt, so its
record is the one the next prompt reads: ``record_promptless_turn`` records
the turn's own notices beside the forwarded ones, by the channel's merge
rule, bounded, narrated first. Driven through ``process_turn``; no live LLM.
"""

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.milestone_engine.stage_gates import (
    merge_system_notices,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    drop_unrendered_tokens,
)
from faultmaven.core.investigation.narration import codes as narration_codes
from faultmaven.core.investigation.narration.codes import decision_token, is_token
from faultmaven.core.investigation.problem_status import pending_revision
from faultmaven.core.investigation.prompts.templates.fallback import (
    get_fallback_prompt_for_case,
)
from faultmaven.modules.case.contracts import CaseState
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)
from tests.unit.core.investigation import test_system_feedback_delivery_1688 as fb
from tests.unit.core.investigation.test_relief_held_in_replay_order_3336 import (
    A,
    D,
    N,
    S,
    V,
    _accepted_record,
    _hold,
    _m0,
    _offers,
    _workaround,
)

pytestmark = pytest.mark.unit

ASK = "why did the gateway pool exhaust at 14:02, and is the retry storm related?"
WITHDRAWN = (
    "At turn 7 the user asked to close the case; that withdrew the revised "
    f"problem statement ('{revision.REVISED}'), which was not confirmed. The "
    "wording is not declined: propose the revision again if the evidence still "
    "shows it."
)
DISCARDED = (
    " The cause work held for it (1 hypothesis(es), 1 causal node(s), 1 proposed "
    "solution(s)) was discarded, not recorded: re-send what still holds once the "
    "problem is verified."
)
HELPER = (
    "SYSTEM: mitigation_accepted from turn 6 not recorded: held with a workaround "
    "that was discarded with the revision. Send it again if it still holds."
)
EARLIER = "IMPORTANT - SYSTEM FEEDBACK FROM EARLIER TURNS (not shown to you until now):"
PREVIOUS = "IMPORTANT - SYSTEM FEEDBACK FROM PREVIOUS TURN:"


async def _say(engine, case, message: str = "", **intent) -> str | None:
    """One turn; the prompt it built, or None."""
    case.current_turn += 1
    calls = engine.generator.generate_structured_output.call_count
    await engine.process_turn(
        case=case, user_message=message, redaction_ctx=None, **intent
    )
    if engine.generator.generate_structured_output.call_count == calls:
        return None
    return engine.generator.generate_structured_output.call_args[0][0]


async def _menu(engine, case) -> None:
    assert await _say(engine, case, **fb.DROPDOWN_CLOSE) is None
    assert pending_revision(case) is None, "premise: the revision is withdrawn"


async def _discard_hold(*, forwarded: bool):
    """Sequence 1: staged cause work, a bare acceptance held after a WORKAROUND
    the withdrawal discards; ``forwarded``: the hold turn's notice is unread."""
    engine, case, metas = await _hold(
        _offers(_m0), [((), N), ((_workaround,), N), ((), A)]
    )
    if forwarded:
        case.turn_history.append(fb._record(6, metas[-1]["system_notices"][0]))
    await _menu(engine, case)
    return engine, case


@pytest.mark.parametrize("how", ["declined", "escaped"])
async def test_the_next_prompt_names_the_withdrawal_and_the_discard(how):
    engine, case = await _discard_hold(forwarded=False)
    if how == "declined":
        assert await _say(engine, case, "no") is None
        prompt = await _say(engine, case, ASK)
    else:
        prompt = await _say(engine, case, ASK)
        assert case.offer_record.open is None, "premise: the card is escaped"
    assert f"\n{WITHDRAWN}{DISCARDED}\n{HELPER}\n" in prompt


async def test_an_accepted_close_records_no_notice():
    engine, case = await _discard_hold(forwarded=True)
    assert await _say(engine, case, "yes") is None
    assert case.state == CaseState.CLOSED
    assert case.turn_history[-1].system_notices == []


async def test_a_held_refusal_is_narrated_at_the_menu_close():
    engine, case, _metas = await _hold(_accepted_record, [((), N), ((), V)])
    await _menu(engine, case)
    assert await _say(engine, case, "no") is None
    prompt = await _say(engine, case, ASK)
    assert "SYSTEM: mitigation_verified was not recorded" in prompt
    assert not any(is_token(n) for r in case.turn_history for n in r.system_notices)


async def test_a_full_forwarded_list_is_bounded_with_the_withdrawal_first():
    engine, case, _metas = await _hold(_offers(_m0), [((), N)])
    full = [f"n{i}" for i in range(20)]
    case.turn_history.append(fb._record(4).model_copy(update={"system_notices": full}))
    await _menu(engine, case)
    notices = case.turn_history[-1].system_notices
    assert len(notices) == 20
    assert notices[0].startswith("At turn 5 the user asked to close the case")
    assert notices[-1] == "[2 more notices dropped at the record]"


async def test_the_withdrawal_names_a_held_relief_decline():
    """R5: a WORKAROUND staged, then a relief decline held after it."""
    engine, case, _metas = await _hold(*S["R5"])
    await _menu(engine, case)
    assert await _say(engine, case, "no") is None
    prompt = await _say(engine, case, ASK)
    (line,) = [ln for ln in prompt.splitlines() if ln.startswith("At turn 6 ")]
    assert "proposed solution(s)" not in line
    assert line.endswith(
        "The user declined relief at turn 5: do not re-send the workaround(s) "
        "held before it."
    )


def test_a_stripped_token_keeps_the_head_count(monkeypatch):
    monkeypatch.setattr(narration_codes, "TOKENS_FAIL", False)
    token = decision_token("k")
    own = {"system_notices": [token, "P", "T"], "system_notices_head": 2}
    drop_unrendered_tokens(SimpleNamespace(case_id="c", current_turn=1), own)
    assert own["system_notices_head"] == 1
    channel = {"system_notices": ["F"]}
    merge_system_notices(channel, own)
    assert channel["system_notices"] == ["P", "F", "T"]


async def test_the_fallback_keeps_the_withdrawal():
    engine, case = await _discard_hold(forwarded=True)
    assert await _say(engine, case, "no") is None
    prompt = get_fallback_prompt_for_case(case, ASK)
    assert WITHDRAWN in prompt


async def test_a_mixed_record_is_headed_from_earlier_turns():
    engine, case = await _discard_hold(forwarded=True)
    assert fb.system_feedback_block(case).startswith(f"{EARLIER}\n{WITHDRAWN}")
    assert await _say(engine, case, "no") is None
    assert fb.system_feedback_block(case).startswith(f"{EARLIER}\n{WITHDRAWN}")


async def test_an_own_only_record_is_headed_by_its_turn():
    engine, case = await _discard_hold(forwarded=False)
    assert not case.turn_history[-1].system_feedback_forwarded
    assert fb.system_feedback_block(case).startswith(f"{PREVIOUS}\n{WITHDRAWN}")
    assert await _say(engine, case, "no") is None
    heading = "IMPORTANT - SYSTEM FEEDBACK FROM TURN 7 (not shown to you until now):"
    assert fb.system_feedback_block(case).startswith(f"{heading}\n{WITHDRAWN}")


async def test_a_gate_click_with_no_notices_of_its_own_only_forwards():
    engine, case = fb._engine(), fb._pending_close(
        fb._with_notice(fb._investigating_case())
    )
    intent = {"value": False, "proposal_id": case.offer_record.open.proposal_id}
    assert not await fb._turn(
        engine, case, "", intent_type="confirmation", intent_data=intent
    )
    record = case.turn_history[-1]
    assert (record.system_notices, record.system_feedback_forwarded) == (
        [fb.NOTICE],
        True,
    )


async def test_a_revision_with_nothing_staged_is_named_alone():
    engine, case = revision._engine(), revision._case()
    revision._propose(case)
    await _menu(engine, case)
    at = case.current_turn
    assert case.turn_history[-1].system_notices == [WITHDRAWN.replace("7", str(at))]


async def test_an_unreadable_held_answer_is_on_the_record():
    engine, case, _metas = await _hold(_offers(_m0), [((), N), ((), D | A)])
    pending_revision(case).staged[1].updates["milestones"]["mitigation_accepted"] = "x"
    await _menu(engine, case)
    assert case.turn_history[-1].validation_repairs == [
        "Held mitigation_accepted from turn 5 could not be read"
    ]
