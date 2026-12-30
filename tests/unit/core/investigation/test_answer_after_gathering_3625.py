"""#3625: where tools switch a model's reasoning off, the tool loop only
gathers and a call without tools writes the answer.

``gpt-6-luna`` takes function tools only with ``reasoning_effort: "none"``, so
an answer given through the loop's schema tool is never reasoned: on the
reported case it kept asking for output it had been shown instead of proposing
the fix. The bar here: on such a model the loop is offered no way to answer, the
answer call carries no tools and sees what the tools returned, and every other
model's requests are what they were.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.api.exception_handlers import llm_service_error_http_exception
from faultmaven.core.investigation import turn_budget
from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    FINISH_GATHERING_TOOL,
    _build_da_system_instruction,
)
from faultmaven.exceptions import LLMException, ServiceException
from faultmaven.infrastructure.llm.providers.base import (
    LLMResponse,
    StopReason,
    ToolCall,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputMode,
    StructuredOutputStrategy,
)
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import KbCitations
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_rebuilt_prompts_are_redacted_1949 import (
    _SEARCH_TOOL,
    PSEUDONYM,
    RAW,
    _MarkingRedaction,
    _Schema,
)

pytestmark = pytest.mark.unit

FOUND = "labels: app=frontend"


def _response(*calls, content="", stop=StopReason.UNKNOWN, thinking=None):
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=10,
        response_time_ms=1,
        thinking_tokens=thinking,
        stop_reason=stop,
        tool_calls=[
            ToolCall(
                id=f"call_{i}_{name}",
                type="function",
                function={"name": name, "arguments": json.dumps(args)},
            )
            for i, (name, args) in enumerate(calls)
        ]
        or None,
    )


SEARCH = ("search_file", {"query": "labels"})
FINISH = (FINISH_GATHERING_TOOL, {})


def _answer(text="Allow the frontend.", **kw):
    return _response(content=json.dumps({"agent_response": text}), **kw)


class _Provider:
    """Answers from a script and records each request; no model is called."""

    provider_name = "test"

    def __init__(self, *script, disables_reasoning=True):
        self.script = list(script)
        self.requests: list[dict] = []
        self.disables_reasoning = disables_reasoning

    def supports_tool_calling(self, model=None):
        return True

    def tools_disable_reasoning(self, model=None):
        return self.disables_reasoning

    def get_structured_output_capability(self, model=None):
        return StructuredOutputCapability.STRICT

    def get_structured_output_strategy(self, schema, model=None):
        return StructuredOutputStrategy(
            capability=StructuredOutputCapability.STRICT,
            mode=StructuredOutputMode.JSON_SCHEMA_STRICT,
            include_schema_in_prompt=False,
            response_format={"type": "json_schema"},
        )

    async def route(self, **kwargs):
        # The loop appends to the list it sent: keep what this request held.
        self.requests.append({**kwargs, "messages": [*kwargs.get("messages", [])]})
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        return step

    @property
    def gathering(self):
        return [r for r in self.requests if r.get("tools")]

    @property
    def answers(self):
        return [r for r in self.requests if not r.get("tools")]


async def _run(
    provider,
    *results,
    tool="search_file",
    builder=lambda gathered: "REBUILT\n" + "\n".join(gathered),
    citations=None,
    redaction_ctx=None,
    **kw,
):
    registry = MagicMock()
    registry.get_all_tools.return_value = []
    registry.execute_tool = AsyncMock(
        side_effect=[
            (
                r
                if isinstance(r, (ToolResult, Exception))
                else ToolResult(success=True, data=r)
            )
            for r in results
        ]
    )
    repo = MagicMock()
    repo.save = AsyncMock()
    engine = MilestoneEngine(
        llm_provider=provider, repository=repo, investigation_tools=registry
    )
    engine.deps.llm_error_handler.calculate_delay = lambda retry_count: 0.0
    result = await engine.generator.generate_structured_output(
        "LOOP PROMPT",
        _Schema,
        investigation_tools=[
            {"type": "function", "function": {**_SEARCH_TOOL["function"], "name": tool}}
        ],
        tool_context=SimpleNamespace(kb_citations=citations or KbCitations()),
        redaction_ctx=redaction_ctx or disabled_redaction(),
        fallback_prompt_builder=builder,
        **kw,
    )
    return result, registry


def _tool_names(request):
    return [t["function"]["name"] for t in request["tools"]]


# ---------------------------------------------------------------------------
# The split
# ---------------------------------------------------------------------------


async def test_the_answer_is_a_call_without_tools_that_sees_the_results():
    provider = _Provider(_response(SEARCH), _response(FINISH), _answer())

    result, _ = await _run(provider, FOUND, force_tool_use=True)

    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 2
    for request in provider.gathering:
        # Nothing the loop is offered can carry an answer.
        assert _tool_names(request) == ["search_file", FINISH_GATHERING_TOOL]
    (answer,) = provider.answers
    assert answer["prompt"] == f"REBUILT\n{FOUND}"
    assert answer["response_format"] == {"type": "json_schema"}
    # No intent: the provider's default for a structured call applies.
    assert "reasoning_intent" not in answer


async def test_a_model_that_reasons_beside_tools_still_answers_in_the_loop():
    provider = _Provider(
        _response(SEARCH),
        _response(("_Schema", {"agent_response": "In the loop."})),
        disables_reasoning=False,
    )

    result, _ = await _run(provider, FOUND, force_tool_use=True)

    assert result.agent_response == "In the loop."
    assert provider.answers == []
    assert _tool_names(provider.gathering[0]) == ["search_file", "_Schema"]


async def test_a_provider_without_the_capability_method_is_not_split():
    provider = _Provider(_response(("_Schema", {"agent_response": "Loop."})))
    provider.tools_disable_reasoning = None
    assert (await _run(provider))[0].agent_response == "Loop."


async def test_without_a_builder_the_loop_answers():
    """The answer would have neither the results nor a prompt for no tools."""
    provider = _Provider(_response(("_Schema", {"agent_response": "Loop."})))
    assert (await _run(provider, builder=None))[0].agent_response == "Loop."


async def test_a_terminal_case_is_not_split():
    generator = MilestoneEngine(
        _Provider(_answer()), MagicMock(), investigation_tools=None
    ).generator
    assert generator._answers_after_gathering(SimpleNamespace(is_terminal=True)) is (
        False
    )
    assert generator._answers_after_gathering(SimpleNamespace(is_terminal=False))


# ---------------------------------------------------------------------------
# Every way gathering ends, the answer is asked
# ---------------------------------------------------------------------------


async def test_a_text_reply_ends_gathering_and_is_not_the_answer():
    provider = _Provider(_response(content="The labels are missing."), _answer())
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 1


async def test_a_forced_call_answered_in_text_is_asked_once_more_for_a_tool():
    provider = _Provider(
        _response(content="I think..."), _response(SEARCH), _response(FINISH), _answer()
    )
    await _run(provider, FOUND, force_tool_use=True)
    nudge = provider.gathering[1]["messages"][-1]["content"]
    assert FINISH_GATHERING_TOOL in nudge and "agent_response" not in nudge
    assert FOUND in provider.answers[0]["prompt"]


async def test_the_last_round_is_the_answer_not_a_forced_finish():
    rounds = generation.StructuredOutputGenerator.MAX_TOOL_ITERATIONS
    provider = _Provider(*[_response(SEARCH)] * rounds, _answer())
    await _run(provider, *[FOUND] * rounds)
    assert len(provider.gathering) == rounds
    assert len(provider.answers) == 1


async def test_a_tool_called_beside_the_finish_call_still_runs():
    provider = _Provider(_response(SEARCH, FINISH), _answer())
    _, registry = await _run(provider, FOUND)
    registry.execute_tool.assert_awaited_once()
    assert len(provider.gathering) == 1
    assert FOUND in provider.answers[0]["prompt"]


async def test_a_refused_gathering_call_is_not_reissued():
    provider = _Provider(_response(stop=StopReason.CONTENT_FILTER), _answer())
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 1


async def test_a_gathering_call_that_fails_keeps_what_was_found():
    provider = _Provider(
        _response(SEARCH), LLMException("boom", status_code=500), _answer()
    )
    result, _ = await _run(provider, FOUND)
    assert result.agent_response == "Allow the frontend."
    assert FOUND in provider.answers[0]["prompt"]


async def test_the_answer_prompt_is_redacted():
    provider = _Provider(_response(SEARCH), _response(FINISH), _answer())
    await _run(
        provider,
        f"owner {RAW}",
        builder=lambda gathered: f"{RAW}\n" + "\n".join(gathered),
        redaction_ctx=_MarkingRedaction(),
    )
    assert provider.answers[0]["prompt"] == f"{PSEUDONYM}\nowner {PSEUDONYM}"


# ---------------------------------------------------------------------------
# What the answer is given
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shown", [True, False])
async def test_a_runbook_is_cited_only_when_the_answer_was_shown_it(shown):
    entry = {"title": "NetworkPolicy", "parent_document_id": "rb_1"}
    citations = KbCitations()
    citations.start_loop = lambda: None  # keep the entry the tool would add
    citations.add([entry])
    provider = _Provider(
        _response(("kb_qa", {"question": "q"})), _response(FINISH), _answer()
    )

    await _run(
        provider,
        "Allow the caller's label.",
        tool="kb_qa",
        builder=lambda gathered: "\n".join(gathered) if shown else "DROPPED",
        citations=citations,
    )

    assert citations.confirmed == ([entry] if shown else [])
    if shown:
        prompt = provider.answers[0]["prompt"]
        assert "Allow the caller's label." in prompt
        assert "SOURCE CITATION" in prompt
        # The answer has no schema tool to call.
        assert "schema tool" not in prompt


async def test_the_answer_is_told_a_file_was_reclassified():
    """The change is on the turn's own case, which only the turn's commit
    saves; the answer is written after it and must know."""
    provider = _Provider(
        _response(("reclassify_evidence", {"evidence_id": "ev_1"})),
        _response(FINISH),
        _answer(),
    )
    await _run(
        provider,
        {"evidence_id": "ev_1", "data_type": "logs", "note": "next"},
        tool="reclassify_evidence",
    )
    prompt = provider.answers[0]["prompt"]
    assert '"data_type": "logs"' in prompt and "note" not in prompt


# ---------------------------------------------------------------------------
# Time, and an answer that fails
# ---------------------------------------------------------------------------


async def test_gathering_leaves_the_answer_its_time():
    seen = {}

    def spend(name, response):
        def step():
            seen[name] = turn_budget.spendable_turn_budget()
            return response

        return step

    provider = _Provider(spend("gather", _response(FINISH)), spend("answer", _answer()))
    with turn_budget.bind_turn_deadline(120.0):
        await _run(provider)
    held = seen["answer"] - seen["gather"]
    assert held == pytest.approx(generation.ANSWER_RESERVE_SECONDS, abs=1.0)


def test_a_short_turn_holds_back_half_and_an_unbound_one_nothing():
    with turn_budget.bind_turn_deadline(30.0):
        before = turn_budget.spendable_turn_budget()
        with turn_budget.hold_back_turn_budget(40.0):
            assert turn_budget.spendable_turn_budget() == pytest.approx(
                before / 2, abs=0.1
            )
        assert turn_budget.spendable_turn_budget() == pytest.approx(before, abs=0.1)
    with turn_budget.hold_back_turn_budget(40.0):
        assert turn_budget.spendable_turn_budget() is None


async def test_a_failed_answer_is_asked_again():
    provider = _Provider(
        _response(FINISH), LLMException("busy", status_code=503), _answer()
    )
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.answers) == 2


@pytest.mark.parametrize("status", [429, 500, 503, 504])
async def test_an_answer_that_keeps_failing_is_a_5xx_with_a_code(status):
    """Never a reply, and never a 429: the caller's own rate is not the cause."""
    provider = _Provider(
        _response(FINISH), LLMException("provider", status_code=status)
    )
    with pytest.raises(MilestoneEngineError) as failed:
        await _run(provider)

    wrapped = ServiceException("turn failed")
    wrapped.__cause__ = failed.value
    http = llm_service_error_http_exception(wrapped)
    assert http.status_code == 503
    assert http.headers["x-error-code"] == "LLM_PROVIDER_UNAVAILABLE"
    assert http.headers["Retry-After"]


# ---------------------------------------------------------------------------
# Whether it reasoned
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "thinking, outcome",
    [(312, "reasoned"), (0, "unreasoned"), (None, "unreported")],
)
async def test_each_answer_is_counted_by_whether_it_reasoned(
    thinking, outcome, monkeypatch
):
    counter = MagicMock()
    monkeypatch.setattr(generation, "answer_after_gathering_total", counter)
    await _run(_Provider(_response(FINISH), _answer(thinking=thinking)))
    counter.labels.assert_called_once_with(outcome=outcome)


# ---------------------------------------------------------------------------
# The message
# ---------------------------------------------------------------------------


def test_the_gathering_message_asks_for_no_answer():
    tools = ["search_file", "deep_analysis", "kb_qa", "web_search"]
    text = _build_da_system_instruction(tools, FINISH_GATHERING_TOOL, gathering=True)
    assert text.startswith("THIS STEP ONLY GATHERS")
    assert "MUST search the evidence" in text and "PII tokens" in text
    for answering in ("structured response", "RESPONSE FORMAT", "evidence_to_add"):
        assert answering not in text
