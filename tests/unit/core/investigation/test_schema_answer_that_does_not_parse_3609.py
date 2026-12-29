"""A schema answer the tool loop cannot parse is asked for again on the no-tools
path (#3609), when the turn has time for it. A refused one is not: it ends in
``PROVIDER_REFUSED`` unless #1770's reduced re-issue answers.

Before this, the parse ran outside every handler: a cut or malformed answer left
the loop as a raw ``JSONDecodeError`` or ``ValidationError``, so neither the
fallback nor #662's minimal-prompt retry ran, and what the tools found was lost.

Entered at ``generate_structured_output``. The DA provider is distinct from the
router double, so a call reaching the router is the no-tools fallback.
"""

import json
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from faultmaven.core.investigation import llm_error_handler, turn_budget
from faultmaven.core.investigation.llm_error_handler import TURN_BUDGET_EXHAUSTED
from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    TerminalResponse,
)
from faultmaven.exceptions import PROVIDER_REFUSED, RawModelContentRefused
from faultmaven.infrastructure.llm import truncation
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.models.interfaces import ToolResult
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_refusal_reduced_retry_1770 import (
    REFUSED,
    SEARCH,
    SEARCHED,
    _case,
    _engine,
    _queue,
    _reply,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

FOUND = "node-3 imagefs is 97% full"
REBUILT, MINIMAL = "REBUILT PROMPT", "MINIMAL FALLBACK PROMPT"


def _answer(
    arguments: str, stop=StopReason.TOOL_CALLS, schema=InvestigationResponse_Diagnosis
):
    reply = _reply(tool=schema.__name__, stop=stop)
    reply.tool_calls[0].function["arguments"] = arguments
    return reply


WHOLE = json.dumps({"agent_response": "disk full", "state_updates": {}})
GOOD = _answer(WHOLE)
WHOLE_AT_CAP = _answer(WHOLE, stop=StopReason.MAX_TOKENS)
PARTIAL = '{"agent_response": "S3609 fu'
CUT = _answer(PARTIAL, stop=StopReason.MAX_TOKENS)
MALFORMED = _answer('{"agent_response": "S3609" x, "state_updates": {}}')
# The marker is last: pydantic elides the middle of the text it quotes.
UNPAIRED = '{"state_updates": {}, "agent_response": "S3609 \\ud800"}'
SURROGATE = _answer(UNPAIRED)


async def _generate(engine, schema=InvestigationResponse_Diagnosis):
    """One structured call with the fallback builder and the #662 retry armed:
    the answer, or the exception it ended in."""
    engine.deps.investigation_tools.execute_tool = AsyncMock(
        return_value=ToolResult(success=True, data=FOUND)
    )
    with patch(
        "faultmaven.core.investigation.prompts.templates.fallback."
        "get_fallback_prompt_for_case",
        return_value=MINIMAL,
    ):
        try:
            return await engine.generator.generate_structured_output(
                "why is node-3 NotReady?",
                schema,
                investigation_tools=[SEARCH],
                tool_context=MagicMock(),
                case=_case(),
                user_message="node-3 went NotReady",
                fallback_prompt_builder=lambda found: "\n".join([REBUILT, *found]),
                redaction_ctx=disabled_redaction(),
            )
        except Exception as exc:
            return exc


async def _turn(loop_replies, fallback_replies=(), **kwargs):
    """(outcome, the loop's caps, the fallback's (cap, prompt) sends)."""
    engine = _engine()
    engine.deps.da_target()[0]._generate, loop = _queue(loop_replies)
    engine.deps.llm_provider.route, fallback = _queue(fallback_replies)
    outcome = await _generate(engine, **kwargs)
    return (
        outcome,
        [call["max_tokens"] for call in loop],
        [(call["max_tokens"], str(call["prompt"])) for call in fallback],
    )


@pytest.mark.parametrize(
    "replies,caps,error,carried",
    [
        ([CUT, CUT], [8000, 16000], "JSONDecodeError", False),
        ([MALFORMED], [8000], "JSONDecodeError", False),
        ([SEARCHED, MALFORMED], [8000, 8000], "JSONDecodeError", True),
        ([SURROGATE], [8000], "ValidationError", False),
    ],
    ids=["cut_twice", "malformed", "searched_then_malformed", "lone_surrogate"],
)
async def test_the_no_tools_path_answers(replies, caps, error, carried, caplog):
    with caplog.at_level("WARNING", logger=generation.__name__):
        outcome, loop, fallback = await _turn(replies, [GOOD])

    assert outcome.agent_response == "disk full"
    assert loop == caps
    ((cap, prompt),) = fallback
    assert cap == 8000 and prompt.startswith(REBUILT)
    assert (FOUND in prompt) is carried
    # The log names the failure and quotes none of the answer.
    assert f"not parseable as schema ({error})" in caplog.text
    assert "S3609" not in caplog.text


@pytest.mark.parametrize(
    "replies,fallback_replies,code,caps,sends",
    [
        (
            [CUT] * 2,
            [CUT] * 4,
            "TOKEN_LIMIT",
            [8000, 16000],
            [(8000, REBUILT), (16000, REBUILT), (8000, MINIMAL), (16000, MINIMAL)],
        ),
        ([MALFORMED], [MALFORMED], "UNKNOWN_ERROR", [8000], [(8000, REBUILT)]),
        ([REFUSED, MALFORMED], [], PROVIDER_REFUSED, [8000, 8000], []),
        ([REFUSED, SURROGATE], [], PROVIDER_REFUSED, [8000, 8000], []),
    ],
    ids=["always_cut", "always_malformed", "refused_malformed", "refused_surrogate"],
)
async def test_the_turn_fails_with_a_code(replies, fallback_replies, code, caps, sends):
    outcome, loop, fallback = await _turn(replies, fallback_replies)

    assert isinstance(outcome, MilestoneEngineError)
    assert outcome.error_code == code
    assert "S3609" not in str(outcome)  # quotes none of the answer
    assert loop == caps
    assert [(cap, prompt.splitlines()[0]) for cap, prompt in fallback] == sends


@pytest.mark.parametrize(
    "replies,caps",
    [
        ([GOOD], [8000]),
        ([WHOLE_AT_CAP] * 2, [8000, 16000]),
        ([CUT, GOOD], [8000, 16000]),
    ],
    ids=["whole", "cut_but_parses", "cut_then_whole"],
)
async def test_an_answer_that_parses_never_reaches_the_fallback(replies, caps):
    outcome, loop, fallback = await _turn(replies)

    assert outcome.agent_response == "disk full"
    assert (loop, fallback) == (caps, [])


async def test_a_refused_model_call_is_not_turned_into_a_fallback():
    refusal = RawModelContentRefused("raw text")
    with patch.object(generation, "_parse_schema_tool_call", side_effect=refusal):
        outcome, _, fallback = await _turn([GOOD], [GOOD])

    assert outcome is refusal
    assert fallback == []


@pytest.mark.parametrize("schema", [InquiryResponse, TerminalResponse])
async def test_a_refused_answer_with_no_field_to_omit_is_final(schema):
    refused = _answer(PARTIAL, StopReason.CONTENT_FILTER, schema)
    outcome, loop, fallback = await _turn([refused], [refused] * 4, schema=schema)

    assert isinstance(outcome, MilestoneEngineError)
    assert outcome.error_code == PROVIDER_REFUSED
    assert (loop, fallback) == ([8000], [])

    whole = _answer(WHOLE, StopReason.CONTENT_FILTER, schema)
    outcome, loop, fallback = await _turn([whole], schema=schema)
    assert outcome.agent_response == "disk full"
    assert (loop, fallback) == ([8000], [])


@pytest.mark.parametrize("schema", [InquiryResponse, TerminalResponse])
async def test_the_refusal_quotes_none_of_the_answer(schema):
    refused = _answer(UNPAIRED, StopReason.CONTENT_FILTER, schema)
    with pytest.raises(ValidationError, match="S3609"):  # the parse error does
        generation._parse_schema_tool_call(refused.tool_calls[0], schema)

    outcome, _, fallback = await _turn([refused], schema=schema)

    assert outcome.error_code == PROVIDER_REFUSED and fallback == []
    assert "S3609" not in str(outcome)
    assert "S3609" not in "".join(traceback.format_exception(outcome))


LOOP, RETRY, FALLBACK = ("loop", 8000), ("loop", 16000), ("fallback", 8000)


@pytest.mark.parametrize(
    "steps,sends,code",
    [
        ([(CUT, 45), (CUT, 65), (CUT, 45)], [LOOP, RETRY], TURN_BUDGET_EXHAUSTED),
        ([(CUT, 20), (CUT, 40), (GOOD, 20)], [LOOP, RETRY, FALLBACK], None),
        # The first send's cost counts, not the retry's.
        ([(CUT, 20), (CUT, 60), (GOOD, 20)], [LOOP, RETRY, FALLBACK], None),
        ([(MALFORMED, 70), (GOOD, 70)], [LOOP], TURN_BUDGET_EXHAUSTED),
        ([(MALFORMED, 30), (GOOD, 30)], [LOOP, FALLBACK], None),
        # This iteration's first send, not the search's.
        (
            [(SEARCHED, 10), (MALFORMED, 70), (GOOD, 70)],
            [LOOP, LOOP],
            TURN_BUDGET_EXHAUSTED,
        ),
        (
            [(SEARCHED, 60), (MALFORMED, 20), (GOOD, 20)],
            [LOOP, LOOP, FALLBACK],
            None,
        ),
    ],
    ids=[
        "cut_no_time",
        "cut_time_left",
        "cut_slow_retry",
        "malformed_no_time",
        "malformed_time_left",
        "searched_malformed_no_time",
        "slow_search_malformed_time_left",
    ],
)
async def test_the_fallback_starts_only_if_the_first_sends_cost_fits(
    steps, sends, code, monkeypatch
):
    """A 120 s turn whose loop and fallback ask the same receiver, the router.
    The clock is the test's: each send moves it by its own cost."""
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in (generation, llm_error_handler, truncation, turn_budget):
        monkeypatch.setattr(module, "time", clock)
    reply, sent = _queue([reply for reply, _ in steps])
    costs = iter([cost for _, cost in steps])

    async def _send(**kwargs):
        now[0] += next(costs)
        return await reply(**kwargs)

    engine = _engine()
    engine.deps.da_target = lambda: (None, None)
    engine.deps.llm_provider.supports_tool_calling = MagicMock(return_value=True)
    engine.deps.llm_provider.route = _send
    with turn_budget.bind_turn_deadline(120):
        outcome = await _generate(engine)

    assert [
        ("loop" if call.get("messages") else "fallback", call["max_tokens"])
        for call in sent
    ] == sends
    assert getattr(outcome, "error_code", None) == code
    if code is None:
        assert outcome.agent_response == "disk full"
