"""A refused structured call is re-issued once without ``REFUSAL_OMITTED_FIELDS``
(#1770): ``evidence_trail``, and ``check_readings`` since #3597.

A refusal is a response normalized to ``StopReason.CONTENT_FILTER``. Before
this, every layer read one as something else: the tool loop nudged it, then
fell back to the no-tools single shot, whose ladder doubled the cap on the
empty body, and #662's minimal-prompt degrade ran it twice more (six billed
calls). Now, on a schema that declares one of the fields, the refused call is
re-issued once, where it was refused, on the same provider, without the fields
and never from cache; a second refusal fails with ``PROVIDER_REFUSED``.

Entered at ``generate_structured_output``. The DA provider is distinct from the
router double, so a call reaching the router is the no-tools fallback.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.core.investigation.llm_error_handler import LLMErrorHandler, RetryConfig
from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.milestone_engine.generation import (
    TOOLLESS_INFERENCE_OUTPUT_FLOOR,
    StructuredOutputGenerator,
)
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    RESPONSE_EMPTY_TEXT,
    RESPONSE_TRUNCATED_TEXT,
    RESPONSE_WITHHELD_TEXT,
    is_agent_response_synthesized,
    state_drop_of,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_General,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    StateDrop,
)
from faultmaven.exceptions import PROVIDER_REFUSED
from faultmaven.infrastructure.llm.providers import ReasoningIntent, StopReason
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    create_strategy_for_capability,
)
from faultmaven.models.interfaces import ToolResult
from tests.model_content import disabled_redaction, vetted

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SCHEMAS = [
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    InvestigationResponse_General,
]
SEARCH = {"type": "function", "function": {"name": "search_file", "parameters": {}}}
ARGS = {"agent_response": "disk", "state_updates": {}}
LAST = StructuredOutputGenerator.MAX_TOOL_ITERATIONS


def _reply(content="", tool=None, stop=StopReason.STOP) -> LLMResponse:
    calls = None
    if tool is not None:
        args = {"query": "disk"} if tool == "search_file" else ARGS
        calls = [
            ToolCall(
                id=f"call_{tool}",
                type="function",
                function={"name": tool, "arguments": json.dumps(args)},
            )
        ]
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="anthropic",
        model="claude-opus-5-5",
        tokens_used=10,
        response_time_ms=1,
        tool_calls=calls,
        stop_reason=stop,
    )


REFUSED = _reply("", stop=StopReason.CONTENT_FILTER)
SEARCHED = _reply(tool="search_file", stop=StopReason.TOOL_CALLS)


def _answer(schema=InvestigationResponse_Diagnosis):
    return _reply(tool=schema.__name__, stop=StopReason.TOOL_CALLS)


def _queue(replies):
    """A send recorder answering *replies* in order; it snapshots ``messages``
    (the loop keeps appending to the list it sent)."""
    queue, sent = list(replies), []

    async def _send(**kwargs):
        if kwargs.get("messages") is not None:
            kwargs["messages"] = list(kwargs["messages"])
        sent.append(kwargs)
        return queue.pop(0)

    return AsyncMock(side_effect=_send), sent


def _engine(capability=StructuredOutputCapability.FUNCTION_CALLING):
    registry = MagicMock()
    registry.execute_tool = AsyncMock(return_value=ToolResult(success=True, data="ok"))
    repo = MagicMock()
    repo.save = AsyncMock()
    da = AsyncMock()
    da.provider_name = "anthropic"
    da.supports_tool_calling = MagicMock(return_value=True)
    da.get_structured_output_capability = MagicMock(return_value=capability)
    engine = MilestoneEngine(
        llm_provider=AsyncMock(),
        repository=repo,
        investigation_tools=registry,
        da_target=lambda: (da, None),
    )
    engine.deps.llm_error_handler = LLMErrorHandler(
        RetryConfig(max_retries=3, base_delay_seconds=0.0, max_delay_seconds=0.0)
    )
    engine.deps.llm_provider.get_structured_output_strategy = MagicMock(
        side_effect=lambda schema, model=None: create_strategy_for_capability(
            capability, schema
        )
    )
    return engine


def _case():
    case = MagicMock()
    case.case_id = "case_1770"
    return case


async def _turn(engine, schema=InvestigationResponse_Diagnosis, tools=True):
    """One structured call, with the #662 degrade armed (case + user message)."""
    kwargs = (
        dict(investigation_tools=[SEARCH], tool_context=MagicMock())
        if tools
        else dict(
            reasoning_intent=ReasoningIntent.INFERENCE,
            min_output_tokens=TOOLLESS_INFERENCE_OUTPUT_FLOOR,
        )
    )
    with patch(
        "faultmaven.core.investigation.prompts.templates.fallback."
        "get_fallback_prompt_for_case",
        return_value="MINIMAL FALLBACK PROMPT",
    ):
        return await engine.generator.generate_structured_output(
            "why is node-3 NotReady?",
            schema,
            case=_case(),
            user_message="node-3 went NotReady",
            redaction_ctx=disabled_redaction(),
            **kwargs,
        )


OMITTED = {"evidence_trail", "EvidenceTrail", "check_readings", "CheckReading"}


def _omitted_names_in(request) -> set[str]:
    text = json.dumps(
        {k: request.get(k) for k in ("prompt", "messages", "tools", "response_format")},
        default=str,
    )
    return {name for name in OMITTED if name in text}


def _names(call):
    return [tool["function"]["name"] for tool in call["tools"]]


# --- The tool loop -------------------------------------------------------------


@pytest.mark.parametrize("schema", SCHEMAS)
async def test_a_refused_iteration_is_reissued_once_on_the_da_provider(schema):
    engine = _engine(StructuredOutputCapability.STRICT)  # the strict schema tool
    engine.deps.da_target()[0]._generate, sent = _queue([REFUSED, _answer(schema)])
    engine.deps.llm_provider.route = AsyncMock()

    result = await _turn(engine, schema)

    assert result.agent_response == "disk" and result.evidence_trail is None
    first, second = sent
    engine.deps.llm_provider.route.assert_not_called()  # no no-tools fallback
    assert second["messages"] == first["messages"]  # no nudge appended
    assert _names(second) == _names(first) == ["search_file", schema.__name__]
    assert (second["tool_choice"], second["max_tokens"]) == (
        first["tool_choice"],
        first["max_tokens"],
    )
    assert _omitted_names_in(first) >= {"evidence_trail", "check_readings"}
    assert not _omitted_names_in(second)


async def test_a_refusal_after_a_tool_call_keeps_the_tool_result():
    engine = _engine()
    replies = [SEARCHED, SEARCHED, REFUSED, _answer()]
    engine.deps.da_target()[0]._generate, sent = _queue(replies)

    assert (await _turn(engine)).agent_response == "disk"
    assert len(sent) == 4
    assert sent[3]["messages"] == sent[2]["messages"]
    assert [m["role"] for m in sent[3]["messages"]].count("tool") == 2
    assert not _omitted_names_in(sent[3])


async def test_a_refusal_on_the_final_iteration_is_still_reissued():
    engine = _engine()
    replies = [SEARCHED] * LAST + [REFUSED, _answer()]
    engine.deps.da_target()[0]._generate, sent = _queue(replies)
    engine.deps.llm_provider.route = AsyncMock()

    assert (await _turn(engine)).agent_response == "disk"
    assert len(sent) == LAST + 2
    refused, reissued = sent[-2:]
    assert _names(reissued) == _names(refused) == ["InvestigationResponse_Diagnosis"]
    assert reissued["tool_choice"] == "required"
    assert reissued["messages"] == refused["messages"]
    engine.deps.llm_provider.route.assert_not_called()


async def test_a_refusal_on_a_forced_schema_iteration_is_still_reissued():
    prose = _reply("The kubelet is out of disk.")
    engine = _engine()
    engine.deps.da_target()[0]._generate, sent = _queue([prose, REFUSED, _answer()])
    engine.deps.llm_provider.route = AsyncMock()

    assert (await _turn(engine)).agent_response == "disk"
    _, refused, reissued = sent
    assert _names(reissued) == _names(refused) == ["InvestigationResponse_Diagnosis"]
    assert reissued["messages"] == refused["messages"]
    engine.deps.llm_provider.route.assert_not_called()


@pytest.mark.parametrize("tools", [True, False], ids=["tool_loop", "single_shot"])
async def test_refused_twice_fails_after_two_calls(tools):
    engine = _engine()
    send, sent = _queue([REFUSED] * 6)
    if tools:
        engine.deps.da_target()[0]._generate = send
        engine.deps.llm_provider.route = AsyncMock()
    else:
        engine.deps.llm_provider.route = send
    degrade = MagicMock()

    with (
        patch.object(generation, "prompt_context_recovery_total", degrade),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await _turn(engine, tools=tools)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == 2
    assert sent[0]["max_tokens"] == sent[1]["max_tokens"]  # no cap raise
    degrade.labels.assert_not_called()  # no #662 degrade
    if tools:
        engine.deps.llm_provider.route.assert_not_called()


# --- The single shot -----------------------------------------------------------


@pytest.mark.parametrize("content", ["", "I can't help with that."])
async def test_a_single_shot_refusal_is_reissued_once_past_the_cache(content):
    engine = _engine()
    refused = _reply(content, stop=StopReason.CONTENT_FILTER)
    engine.deps.llm_provider.route, sent = _queue([refused, _answer()])

    result = await _turn(engine, tools=False)

    assert result.agent_response == "disk" and result.evidence_trail is None
    first, second = sent
    assert (first["bypass_cache"], second["bypass_cache"]) == (False, True)
    assert "store_in_cache" not in first and second["store_in_cache"] is False
    assert second["max_tokens"] == first["max_tokens"]
    assert second["prompt"] == first["prompt"] and "messages" not in second
    assert second["reasoning_intent"] is ReasoningIntent.INFERENCE


@pytest.mark.parametrize("schema", SCHEMAS)
@pytest.mark.parametrize(
    "capability",
    [
        StructuredOutputCapability.STRICT,
        StructuredOutputCapability.BEST_EFFORT,
        StructuredOutputCapability.FUNCTION_CALLING,
    ],
)
async def test_the_reduced_request_carries_no_trace_of_the_fields(capability, schema):
    """Through the real strategy: prompt, ``response_format`` and tools."""
    engine = _engine(capability)
    engine.deps.llm_provider.route, sent = _queue([REFUSED, REFUSED])

    with pytest.raises(MilestoneEngineError):
        await _turn(engine, schema, tools=False)

    full, reduced = sent
    found = _omitted_names_in(full)
    assert found >= {"evidence_trail", "check_readings"}, "positive control"
    assert not _omitted_names_in(reduced)


@pytest.mark.parametrize("tools", [True, False], ids=["tool_loop", "single_shot"])
async def test_a_reissue_the_budget_cannot_afford_is_not_made(tools):
    """A positive budget under the ladder's per-attempt estimate (``T``): the
    refused call's own duration (~0 s) would have approved the re-issue."""
    from faultmaven.config.settings import get_settings
    from faultmaven.core.investigation import turn_budget
    from faultmaven.infrastructure.llm.router import resolve_request_timeout

    spendable = resolve_request_timeout(get_settings()) / 2
    assert spendable > 1.0
    engine = _engine()
    send, sent = _queue([REFUSED, _answer()])
    if tools:
        engine.deps.da_target()[0]._generate = send
    else:
        engine.deps.llm_provider.route = send

    reserves = turn_budget.TURN_BUDGET_RESERVE_SECONDS + (
        turn_budget.TURN_COMMIT_RESERVE_SECONDS
    )
    with (
        turn_budget.bind_turn_deadline(reserves + spendable),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await _turn(engine, tools=tools)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == 1


# --- The cache -----------------------------------------------------------------


async def test_a_refusal_is_not_stored_so_its_reissue_reaches_the_provider():
    """Through a real ``LLMRouter`` and ``LLMResponseCache``: a refusal carrying
    text at a storable confidence must not answer the identical call again."""
    from faultmaven.infrastructure.llm.cache import LLMResponseCache

    registry = MagicMock()
    registry.get_available_providers.return_value = ["anthropic"]
    registry.get_fallback_chain.return_value = ["anthropic"]
    registry.route_request = AsyncMock(
        side_effect=[_reply("I can't help.", stop=StopReason.CONTENT_FILTER), _answer()]
    )
    with patch(
        "faultmaven.infrastructure.llm.router.get_registry", return_value=registry
    ):
        from faultmaven.infrastructure.llm.router import LLMRouter

        router = LLMRouter()
        router.cache = LLMResponseCache()
        for _ in range(2):
            await router.route(prompt=vetted("p"), model="claude-opus-5-5")

    assert registry.route_request.await_count == 2


# --- After a refusal, the engine call never leaves its path (#1770 review) ----


class _Timeout(TimeoutError):
    pass


def _raising_queue(replies):
    """``_queue`` whose exception entries are raised; ends after *replies*."""
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs)
        reply = replies[len(sent) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return AsyncMock(side_effect=_send), sent


CUT = _reply('{"agent_response": "the kub', stop=StopReason.MAX_TOKENS)
PROSE = _reply("The kubelet is out of disk.")


@pytest.mark.parametrize(
    "outcome", [PROSE, CUT, _Timeout("deadline"), RuntimeError("503")]
)
async def test_a_single_shot_reissue_that_fails_is_final(outcome):
    engine = _engine()
    engine.deps.llm_provider.route, sent = _raising_queue([REFUSED, outcome])
    degrade = MagicMock()
    with (
        patch.object(generation, "prompt_context_recovery_total", degrade),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await _turn(engine, tools=False)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == 2  # no ladder retry, re-ask or cap raise
    degrade.labels.assert_not_called()


@pytest.mark.parametrize(
    "refused_at,reissue", [(0, RuntimeError("503")), (LAST, PROSE)]
)
async def test_a_tool_loop_reissue_that_fails_never_takes_the_fallback(
    refused_at, reissue
):
    engine = _engine()
    replies = [SEARCHED] * refused_at + [REFUSED, reissue]
    engine.deps.da_target()[0]._generate, sent = _raising_queue(replies)
    engine.deps.llm_provider.route = AsyncMock()
    degrade = MagicMock()
    with (
        patch.object(generation, "prompt_context_recovery_total", degrade),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await _turn(engine)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == refused_at + 2
    engine.deps.llm_provider.route.assert_not_called()  # no no-tools fallback
    degrade.labels.assert_not_called()


async def test_a_refusal_carrying_an_investigation_tool_call_runs_no_tool():
    refused = _reply(tool="search_file", stop=StopReason.CONTENT_FILTER)
    engine = _engine()
    engine.deps.da_target()[0]._generate, sent = _queue([refused, _answer()])

    assert (await _turn(engine)).agent_response == "disk"
    engine.deps.investigation_tools.execute_tool.assert_not_awaited()
    first, second = sent
    assert second["messages"] == first["messages"]
    assert not _omitted_names_in(second)


async def test_the_reissue_is_the_refused_request_even_over_the_token_ceiling(
    monkeypatch,
):
    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.llm.metering import (
        TurnTokenTracker,
        active_token_tracker,
    )

    monkeypatch.setattr(get_settings().prompt_budget, "turn_token_ceiling", 0)
    metered = _reply("", stop=StopReason.CONTENT_FILTER)
    metered.input_tokens = 10  # the refused call alone crosses the ceiling
    engine = _engine()
    engine.deps.da_target()[0]._generate, sent = _queue([metered, _answer()])
    token = active_token_tracker.set(TurnTokenTracker())
    try:
        assert (await _turn(engine)).agent_response == "disk"
    finally:
        active_token_tracker.reset(token)

    first, second = sent
    assert (
        _names(second)
        == _names(first)
        == [
            "search_file",
            "InvestigationResponse_Diagnosis",
        ]
    )
    assert second["tool_choice"] == first["tool_choice"]


async def test_a_refused_reask_is_reissued_as_the_reask():
    engine = _engine()
    engine.deps.llm_provider.route, sent = _queue([PROSE, REFUSED, _answer()])

    assert (await _turn(engine, tools=False)).agent_response == "disk"
    _, reask, reissue = sent
    assert "messages" in reask and reissue["messages"] == reask["messages"]
    assert not _omitted_names_in(reissue)


async def test_a_reduced_response_is_not_stored():
    """Through a real ``LLMRouter`` and cache: ``store_in_cache=False`` keeps
    the reduced answer from being served to a later full-schema call."""
    from faultmaven.infrastructure.llm.cache import LLMResponseCache

    registry = MagicMock()
    registry.get_available_providers.return_value = ["anthropic"]
    registry.get_fallback_chain.return_value = ["anthropic"]
    registry.route_request = AsyncMock(side_effect=[_answer(), _answer()])
    with patch(
        "faultmaven.infrastructure.llm.router.get_registry", return_value=registry
    ):
        from faultmaven.infrastructure.llm.router import LLMRouter

        router = LLMRouter()
        router.cache = LLMResponseCache()
        await router.route(
            prompt=vetted("p"), model="m", bypass_cache=True, store_in_cache=False
        )
        await router.route(prompt=vetted("p"), model="m")

    assert registry.route_request.await_count == 2


# --- Delta review of 1ed549e6f ---------------------------------------------------


async def test_the_budget_is_the_receiving_providers_timeout():
    """A DA provider slower than the chat provider: the budget fits the chat
    ``T`` but not the DA provider's own, so no re-issue is sent."""
    from types import SimpleNamespace

    from faultmaven.config.settings import get_settings
    from faultmaven.core.investigation import turn_budget
    from faultmaven.infrastructure.llm.router import resolve_request_timeout

    chat_t = resolve_request_timeout(get_settings())
    engine = _engine()
    engine.deps.da_target()[0].config = SimpleNamespace(timeout=chat_t * 4)
    engine.deps.da_target()[0]._generate, sent = _queue([REFUSED, _answer()])
    reserves = turn_budget.TURN_BUDGET_RESERVE_SECONDS + (
        turn_budget.TURN_COMMIT_RESERVE_SECONDS
    )
    with (
        turn_budget.bind_turn_deadline(reserves + chat_t * 2),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await _turn(engine)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == 1


async def test_the_reissue_is_held_to_the_turn_token_ceiling(monkeypatch):
    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.llm.metering import (
        TurnTokenTracker,
        active_token_tracker,
    )

    monkeypatch.setattr(get_settings().prompt_budget, "turn_token_ceiling", 500)
    searched = _reply(tool="search_file", stop=StopReason.TOOL_CALLS)
    searched.input_tokens = 100000  # the re-issue crosses the ceiling
    engine = _engine()
    engine.deps.da_target()[0]._generate, sent = _queue([REFUSED, searched, _answer()])
    token = active_token_tracker.set(TurnTokenTracker())
    try:
        assert (await _turn(engine)).agent_response == "disk"
    finally:
        active_token_tracker.reset(token)

    assert _names(sent[2]) == ["InvestigationResponse_Diagnosis"]


async def test_the_reissue_runs_at_the_refused_calls_own_cap():
    engine = _engine()
    engine.deps.da_target()[0]._generate, sent = _queue([CUT, REFUSED, _answer()])

    assert (await _turn(engine)).agent_response == "disk"
    assert [call["max_tokens"] for call in sent] == [8000, 16000, 16000]


@pytest.mark.parametrize("tools", [True, False], ids=["tool_loop", "single_shot"])
async def test_the_reissues_own_failure_is_named_and_logged(tools, caplog):
    from faultmaven.exceptions import LLMException

    failure = LLMException("upstream SENTINEL-1770 rejected the call")
    engine = _engine()
    send, _ = _raising_queue([REFUSED, failure])
    if tools:
        engine.deps.da_target()[0]._generate = send
    else:
        engine.deps.llm_provider.route = send

    with caplog.at_level("WARNING"), pytest.raises(MilestoneEngineError) as raised:
        await _turn(engine, tools=tools)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert raised.value.__cause__ is None  # the 503 depends on it
    assert "LLMException" in str(raised.value) and "SENTINEL-1770" in str(raised.value)
    assert any(
        r.name == generation.__name__
        and r.levelname == "WARNING"
        and "re-issue failed" in r.getMessage()
        and "LLMException" in r.getMessage()
        for r in caplog.records
    )


async def test_a_da_reissue_that_never_returns_is_bounded_to_its_timeout():
    """The DA path's re-issue is cut at its provider's timeout, clamped to the
    turn; the outer ``wait_for`` only stops an unbounded call from hanging."""
    import asyncio
    from types import SimpleNamespace

    from faultmaven.core.investigation import turn_budget

    never = asyncio.Event()
    replies = iter([REFUSED])

    async def _send(**kwargs):
        reply = next(replies, None)
        if reply is None:
            await never.wait()
        return reply

    engine = _engine()
    engine.deps.da_target()[0].config = SimpleNamespace(timeout=0.2)
    engine.deps.da_target()[0]._generate = AsyncMock(side_effect=_send)
    reserves = turn_budget.TURN_BUDGET_RESERVE_SECONDS + (
        turn_budget.TURN_COMMIT_RESERVE_SECONDS
    )
    with (
        turn_budget.bind_turn_deadline(reserves + 30.0),
        pytest.raises(MilestoneEngineError) as raised,
    ):
        await asyncio.wait_for(_turn(engine), 5.0)

    assert raised.value.error_code == PROVIDER_REFUSED


# --- A refused or cut answer with no reply of its own is no answer (#3597) -----

READING = {"check": "curl", "healthy_result": "401", "shows": "no fault"}
STATE = {"milestones": {"symptom_verified": True}}
NO_REPLY = {
    "readings_only": {"check_readings": [READING]},
    "nothing": {},
    "null": {"check_readings": [READING], "agent_response": None},
    "blank": {"agent_response": " \n", "state_updates": STATE},
}
PATHS = pytest.mark.parametrize("tools", [True, False], ids=["tool_loop", "single"])
STOPS = pytest.mark.parametrize(
    "stop", [StopReason.CONTENT_FILTER, StopReason.MAX_TOKENS]
)


def _partial(args, stop, schema=InvestigationResponse_Diagnosis):
    """Tool input that parses, in a response the provider refused or cut."""
    reply = _reply(tool=schema.__name__, stop=stop)
    reply.tool_calls[0].function["arguments"] = json.dumps(args)
    return reply


def _sends(engine, tools, replies):
    """The path's own sends; the router is not reached from the tool loop."""
    send, sent = _queue(replies)
    if tools:
        engine.deps.da_target()[0]._generate = send
        engine.deps.llm_provider.route = AsyncMock()
    else:
        engine.deps.llm_provider.route = send
    return sent


@PATHS
@pytest.mark.parametrize("args", NO_REPLY.values(), ids=NO_REPLY)
async def test_a_refused_answer_without_a_reply_is_reissued_once(args, tools):
    engine = _engine()
    refused = _partial(args, StopReason.CONTENT_FILTER)
    sent = _sends(engine, tools, [refused, _answer()])

    result = await _turn(engine, tools=tools)

    assert result.agent_response == "disk"
    assert not is_agent_response_synthesized(result)
    assert len(sent) == 2
    assert sent[0]["max_tokens"] == sent[1]["max_tokens"]
    assert "check_readings" in _omitted_names_in(sent[0])
    assert not _omitted_names_in(sent[1])


@PATHS
@STOPS
async def test_a_reissue_without_a_reply_is_final(tools, stop):
    """Refused again, or cut: as a second refusal that does not parse ends."""
    engine = _engine()
    args = NO_REPLY["readings_only"]
    replies = [_partial(args, StopReason.CONTENT_FILTER)] + [_partial(args, stop)] * 5
    sent = _sends(engine, tools, replies)

    with pytest.raises(MilestoneEngineError) as raised:
        await _turn(engine, tools=tools)

    assert raised.value.error_code == PROVIDER_REFUSED
    assert len(sent) == 2


@PATHS
@pytest.mark.parametrize("args", NO_REPLY.values(), ids=NO_REPLY)
async def test_a_cut_answer_without_a_reply_is_sent_again(args, tools):
    """The single shot's first re-send is the starved-INFERENCE one (#2802)."""
    engine = _engine()
    cut = _partial(args, StopReason.MAX_TOKENS)
    sent = _sends(engine, tools, [cut] * (1 if tools else 2) + [_answer()])

    result = await _turn(engine, tools=tools)

    assert result.agent_response == "disk"
    assert not is_agent_response_synthesized(result)
    assert [s["max_tokens"] for s in sent] == (
        [8000, 16000] if tools else [8000, 8000, 16000]
    )


@pytest.mark.parametrize(
    "cut", [_partial(NO_REPLY["readings_only"], StopReason.MAX_TOKENS), CUT]
)
async def test_a_single_shot_always_cut_ends_alike_whether_or_not_it_parses(cut):
    engine = _engine()
    sent = _sends(engine, False, [cut] * 9)

    with pytest.raises(MilestoneEngineError) as raised:
        await _turn(engine, tools=False)

    assert raised.value.error_code == "TOKEN_LIMIT"
    assert [s["max_tokens"] for s in sent] == [8000, 8000, 16000, 8000, 16000]


async def test_a_tool_loop_answer_cut_twice_is_named_and_marked():
    """The loop's one retry is spent, so the cut is told, not sent again."""
    engine = _engine()
    cut = _partial(NO_REPLY["readings_only"], StopReason.MAX_TOKENS)
    sent = _sends(engine, True, [cut] * 9)

    result = await _turn(engine)

    assert result.agent_response == RESPONSE_TRUNCATED_TEXT
    assert state_drop_of(result) is StateDrop.WHOLE
    assert [s["max_tokens"] for s in sent] == [8000, 16000]


@PATHS
@STOPS
async def test_a_refused_or_cut_answer_with_a_reply_is_kept(tools, stop):
    engine = _engine()
    kept = _partial({"agent_response": "The reply.", "state_updates": STATE}, stop)
    sent = _sends(engine, tools, [kept] * 9)

    result = await _turn(engine, tools=tools)

    assert result.agent_response == "The reply."
    assert result.state_updates.milestones.symptom_verified is True
    # The loop raises the cap of any cut call once, before it is parsed.
    assert len(sent) == (2 if tools and stop is StopReason.MAX_TOKENS else 1)


@PATHS
async def test_an_uncut_answer_without_a_reply_keeps_the_placeholder(tools):
    engine = _engine()
    sent = _sends(engine, tools, [_partial({"state_updates": STATE}, StopReason.STOP)])

    result = await _turn(engine, tools=tools)

    assert result.agent_response == RESPONSE_EMPTY_TEXT and len(sent) == 1
    assert result.state_updates.milestones.symptom_verified is True


async def test_a_refused_answer_on_a_schema_with_nothing_to_omit_is_not_resent():
    engine = _engine()
    refused = _partial({}, StopReason.CONTENT_FILTER, InquiryResponse)
    sent = _sends(engine, False, [refused])

    result = await _turn(engine, InquiryResponse, tools=False)

    assert result.agent_response == RESPONSE_WITHHELD_TEXT and len(sent) == 1
