"""A cut call's retry is judged against the turn budget (#3238).

claude-sonnet-5-5 thought through most of an 8000-token cap and the tool
loop's schema answer was cut at ~60 s. The truncation retry then started a
16000-token send with ~55 s of the turn left; the registry clamped it, it
timed out, and the non-tool fallback found the budget spent: a 503 at ~116 s
that no attempt after the first could have changed.

The retry asks for more output than the attempt just cut, so that attempt's
duration is the least it can cost. These tests pin the three places that read
it: the helper (not sent when it does not fit), the tool loop (the iteration
fails, carrying the cost), and the fallback ladder (its first attempt, which
asks for the same answer, is not started unless that cost fits).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from faultmaven.core.investigation import llm_error_handler as handler_module
from faultmaven.core.investigation import turn_budget
from faultmaven.core.investigation.llm_error_handler import (
    TURN_BUDGET_EXHAUSTED,
    ErrorAction,
    LLMErrorHandler,
    RetryConfig,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.exceptions import (
    LLMOutputFloorError,
    ToolCallingUnsupportedError,
    TruncationRetryUnaffordable,
)
from faultmaven.infrastructure.llm import truncation
from faultmaven.infrastructure.llm.providers import LLMResponse, StopReason
from faultmaven.infrastructure.llm.providers.base import ToolCall
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputMode,
    StructuredOutputStrategy,
)
from tests.model_content import disabled_redaction, vetted

pytestmark = [pytest.mark.unit, pytest.mark.llm, pytest.mark.asyncio]

RESERVES = (
    turn_budget.TURN_BUDGET_RESERVE_SECONDS + turn_budget.TURN_COMMIT_RESERVE_SECONDS
)


def _response(stop_reason: StopReason, content: str = "answer") -> LLMResponse:
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=10,
        response_time_ms=5,
        stop_reason=stop_reason,
    )


def _clock(monkeypatch, attempt_seconds: float) -> None:
    """The helper's clock: the first attempt takes ``attempt_seconds``."""
    ticks = iter([0.0, attempt_seconds])
    monkeypatch.setattr(
        truncation,
        "time",
        MagicMock(monotonic=lambda: next(ticks, attempt_seconds)),
    )


class _Recorder:
    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.caps = []

    async def __call__(self, cap: int) -> LLMResponse:
        self.caps.append(cap)
        outcome = self._outcomes[min(len(self.caps) - 1, len(self._outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spendable, retried", [(55.0, False), (65.0, True)])
async def test_the_retry_is_sent_only_when_the_cut_attempts_cost_fits(
    spendable, retried, monkeypatch
):
    _clock(monkeypatch, 60.0)
    call = _Recorder(
        _response(StopReason.MAX_TOKENS, "cut"), _response(StopReason.STOP, "whole")
    )

    with turn_budget.bind_turn_deadline(RESERVES + spendable):
        result = await truncation.generate_with_truncation_retry(
            call, max_tokens=8000, ceiling=16000
        )

    assert call.caps == ([8000, 16000] if retried else [8000])
    # Unaffordable, a read path gets the partial, as with no headroom.
    assert result.content == ("whole" if retried else "cut")


async def test_an_unaffordable_retry_re_raises_a_starved_floor_error(monkeypatch):
    _clock(monkeypatch, 60.0)
    starved = LLMOutputFloorError("starved")
    call = _Recorder(starved)

    with turn_budget.bind_turn_deadline(RESERVES + 30.0):
        with pytest.raises(LLMOutputFloorError) as raised:
            await truncation.generate_with_truncation_retry(
                call, max_tokens=8000, min_output_tokens=1000
            )

    assert raised.value is starved
    assert call.caps == [8000]


@pytest.mark.parametrize(
    "first",
    [_response(StopReason.MAX_TOKENS, "cut"), LLMOutputFloorError("starved")],
    ids=["cut", "starved"],
)
async def test_a_caller_can_ask_for_the_refusal_with_its_cost(first, monkeypatch):
    _clock(monkeypatch, 60.0)
    call = _Recorder(first)

    with turn_budget.bind_turn_deadline(RESERVES + 30.0):
        with pytest.raises(TruncationRetryUnaffordable) as raised:
            await truncation.generate_with_truncation_retry(
                call, max_tokens=8000, raise_if_unaffordable=True
            )

    assert raised.value.attempt_seconds == 60.0
    assert raised.value.retryable is False
    assert call.caps == [8000]
    if isinstance(first, BaseException):
        assert raised.value.__cause__ is first


async def test_no_headroom_is_not_reported_as_unaffordable(monkeypatch):
    """At the ceiling there was never a retry to refuse: the partial, as before."""
    _clock(monkeypatch, 60.0)
    call = _Recorder(_response(StopReason.MAX_TOKENS, "cut"))

    with turn_budget.bind_turn_deadline(RESERVES + 30.0):
        result = await truncation.generate_with_truncation_retry(
            call, max_tokens=8000, ceiling=8000, raise_if_unaffordable=True
        )

    assert result.content == "cut"


async def test_outside_a_turn_the_retry_always_runs(monkeypatch):
    _clock(monkeypatch, 600.0)
    call = _Recorder(_response(StopReason.MAX_TOKENS, "cut"))

    await truncation.generate_with_truncation_retry(
        call, max_tokens=8000, raise_if_unaffordable=True
    )

    assert call.caps == [8000, 16000]


# ---------------------------------------------------------------------------
# The fallback ladder
# ---------------------------------------------------------------------------


def _handler() -> LLMErrorHandler:
    return LLMErrorHandler(
        RetryConfig(max_retries=3, base_delay_seconds=0.0, max_delay_seconds=0.0)
    )


@pytest.mark.parametrize("spendable, started", [(55.0, False), (65.0, True)])
async def test_a_first_attempt_known_to_cost_more_than_is_left_is_not_started(
    spendable, started, monkeypatch
):
    monkeypatch.setattr(handler_module, "spendable_turn_budget", lambda: spendable)
    operation = AsyncMock(return_value="answer")

    result, error = await _handler().with_retry(operation, first_attempt_seconds=60.0)

    assert operation.await_count == (1 if started else 0)
    if started:
        assert (result, error) == ("answer", None)
    else:
        assert result is None
        assert error.action is ErrorAction.FAIL
        assert error.error_code == TURN_BUDGET_EXHAUSTED


async def test_with_no_known_cost_the_first_attempt_always_starts(monkeypatch):
    monkeypatch.setattr(handler_module, "spendable_turn_budget", lambda: 1.0)
    operation = AsyncMock(return_value="answer")

    result, _ = await _handler().with_retry(operation)

    assert result == "answer"


# ---------------------------------------------------------------------------
# The tool loop, end to end through the generator
# ---------------------------------------------------------------------------


class _Schema(BaseModel):
    agent_response: str
    next_action: str = "continue"


def _schema_answer(agent_response: str, stop_reason: StopReason) -> LLMResponse:
    import json

    response = _response(stop_reason, "")
    response.tool_calls = [
        ToolCall(
            id="call_schema",
            type="function",
            function={
                "name": "_Schema",
                "arguments": json.dumps({"agent_response": agent_response}),
            },
        )
    ]
    return response


def _engine(route: AsyncMock) -> MilestoneEngine:
    provider = AsyncMock()
    provider.route = route
    provider.supports_tool_calling = MagicMock(return_value=True)
    provider.get_structured_output_strategy = MagicMock(
        return_value=StructuredOutputStrategy(
            capability=StructuredOutputCapability.FUNCTION_CALLING,
            mode=StructuredOutputMode.FUNCTION_CALLING,
            include_schema_in_prompt=False,
            response_format=None,
            extra_config={},
        )
    )
    repo = MagicMock()
    repo.save = AsyncMock()
    return MilestoneEngine(
        llm_provider=provider, repository=repo, investigation_tools=None
    )


_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_file",
            "description": "Search files",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


async def test_the_tool_loop_fails_the_iteration_carrying_the_cost(monkeypatch):
    _clock(monkeypatch, 60.0)
    route = AsyncMock(return_value=_schema_answer("partial", StopReason.MAX_TOKENS))
    engine = _engine(route)

    with turn_budget.bind_turn_deadline(RESERVES + 55.0):
        with pytest.raises(ToolCallingUnsupportedError) as raised:
            await engine.generator._tool_augmented_generate(
                prompt=vetted("Investigate"),
                schema_model=_Schema,
                investigation_tools=_TOOLS,
                tool_context=MagicMock(),
                redaction_ctx=disabled_redaction(),
            )

    assert raised.value.unaffordable_seconds == 60.0
    assert isinstance(raised.value.__cause__, TruncationRetryUnaffordable)
    assert route.await_count == 1


@pytest.mark.parametrize("spendable, answered", [(55.0, False), (65.0, True)])
async def test_the_turn_ends_without_an_attempt_it_cannot_finish(
    spendable, answered, monkeypatch
):
    """The #3238 turn: one cut send, then a classified 503 (TURN_BUDGET_EXHAUSTED)
    at once instead of a doubled send and a clamped fallback. Where the cost
    fits, the cut answer is retried at the doubled cap, as before."""
    _clock(monkeypatch, 60.0)
    route = AsyncMock(
        side_effect=[
            _schema_answer("partial", StopReason.MAX_TOKENS),
            _schema_answer("complete", StopReason.TOOL_CALLS),
        ]
    )
    engine = _engine(route)

    with turn_budget.bind_turn_deadline(RESERVES + spendable):
        if answered:
            result = await engine.generator.generate_structured_output(
                prompt="Investigate",
                schema_model=_Schema,
                investigation_tools=_TOOLS,
                tool_context=MagicMock(),
                redaction_ctx=disabled_redaction(),
            )
        else:
            with pytest.raises(MilestoneEngineError) as raised:
                await engine.generator.generate_structured_output(
                    prompt="Investigate",
                    schema_model=_Schema,
                    investigation_tools=_TOOLS,
                    tool_context=MagicMock(),
                    redaction_ctx=disabled_redaction(),
                )

    if answered:
        assert result.agent_response == "complete"
        assert [c.kwargs["max_tokens"] for c in route.await_args_list][1] > (
            route.await_args_list[0].kwargs["max_tokens"]
        )
    else:
        assert raised.value.error_code == TURN_BUDGET_EXHAUSTED
    assert route.await_count == (2 if answered else 1)


async def test_the_refusal_names_the_cut_call_as_its_cause(monkeypatch):
    _clock(monkeypatch, 60.0)
    route = AsyncMock(return_value=_schema_answer("partial", StopReason.MAX_TOKENS))
    engine = _engine(route)

    with turn_budget.bind_turn_deadline(RESERVES + 55.0):
        with pytest.raises(MilestoneEngineError) as raised:
            await engine.generator.generate_structured_output(
                prompt="Investigate",
                schema_model=_Schema,
                investigation_tools=_TOOLS,
                tool_context=MagicMock(),
                redaction_ctx=disabled_redaction(),
            )

    assert "truncated at max_tokens=8000 after 60.0s" in str(raised.value)


async def test_a_dedicated_da_providers_cost_does_not_refuse_the_routers_fallback(
    monkeypatch,
):
    """The fallback goes to the router's model, not the DA provider: the cut
    DA call's cost says nothing about it, so the fallback starts and answers."""
    _clock(monkeypatch, 60.0)
    da_provider = AsyncMock()
    da_provider.provider_name = "anthropic"
    da_provider.supports_tool_calling = MagicMock(return_value=True)
    da_provider._generate = AsyncMock(
        return_value=_schema_answer("partial", StopReason.MAX_TOKENS)
    )
    route = AsyncMock(return_value=_schema_answer("complete", StopReason.TOOL_CALLS))
    engine = _engine(route)
    engine.deps.da_provider = da_provider
    engine.deps.da_model = "claude-sonnet-5-5"

    with turn_budget.bind_turn_deadline(RESERVES + 55.0):
        result = await engine.generator.generate_structured_output(
            prompt="Investigate",
            schema_model=_Schema,
            investigation_tools=_TOOLS,
            tool_context=MagicMock(),
            redaction_ctx=disabled_redaction(),
        )

    assert result.agent_response == "complete"
    assert da_provider._generate.await_count == 1
    assert route.await_count == 1


async def test_a_kb_answer_cut_with_no_time_left_returns_its_annotated_partial(
    monkeypatch,
):
    """kb_qa runs inside the turn. A synthesis cut with less of the turn left
    than it took is not retried: the cut answer is returned under the
    truncation notice. Before, the retry was sent, clamped to the budget, and
    timed out, which failed the tool with the turn's time spent."""
    from types import SimpleNamespace

    from faultmaven.modules.agent.tools.document_qa_tool import DocumentQATool
    from faultmaven.modules.agent.tools.kb_configs.unified_kb_config import (
        UnifiedKBConfig,
    )

    _clock(monkeypatch, 20.0)
    chunks = [
        {"content": "chunk", "metadata": {"title": "Node NotReady"}, "score": 0.71}
    ]
    vector_store = MagicMock()
    vector_store.hybrid_search = AsyncMock(return_value=chunks)
    vector_store.search = AsyncMock(return_value=chunks)
    router = MagicMock()
    router.route = AsyncMock(
        return_value=SimpleNamespace(content="the kubelet ran out", is_truncated=True)
    )
    tool = DocumentQATool(vector_store, router, UnifiedKBConfig())

    with turn_budget.bind_turn_deadline(RESERVES + 10.0):
        result = await tool.answer_question(
            question="Why is node-3 NotReady?",
            scope_id=None,
            k=5,
            redaction_ctx=disabled_redaction("case_3238"),
        )

    assert router.route.await_count == 1
    assert result["answer"].startswith(truncation.TRUNCATION_NOTICE)
