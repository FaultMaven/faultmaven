"""#1088 — the tool-result cut must be observable, per tool.

``StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS`` truncates every tool result before it
re-enters the model's context. That clip used to be completely silent: no log
line, no counter, nothing recorded that it had fired. So the clip rate was not
merely unmeasured, it was **unmeasurable** without arithmetic across two
unrelated log lines — which is why #1088 could argue about the ceiling but not
compute it.

These tests pin the observability, not the ceiling. Nothing here asserts that
8000 is right, and nothing here changes what the engine relays: a result under
the cap must still arrive whole, and one over it must still be cut in exactly
the way it was before. What must now also happen is that both events are
counted and the cut is logged with what it dropped.

The Prometheus counters are NoOp shims unless ``ENABLE_METRICS`` is set (they
have no readable value in the unit env), so they are patched with mocks and the
``inc``/``observe`` calls and their ``tool`` label asserted directly — the same
approach as ``test_work_gate_crossing.py``. The log line is asserted through
``caplog``, because that is the surface a standalone simulation run actually
has: it does not set ``ENABLE_METRICS``, so on that run the log IS the
instrument.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

from faultmaven.core.investigation.milestone_engine import generation as me
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.models.interfaces import ToolResult
from tests.model_content import disabled_redaction, vetted

pytestmark = [pytest.mark.unit]

SEARCH_FILE_TOOL = [
    {"type": "function", "function": {"name": "search_file", "parameters": {}}}
]


class SampleResponse(BaseModel):
    agent_response: str = "test response"
    next_action: str = "continue"


def _tool_call_response(tool_name: str, call_id: str = "call_1") -> LLMResponse:
    return LLMResponse(
        content="",
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=100,
        response_time_ms=500,
        tool_calls=[
            ToolCall(
                id=call_id,
                type="function",
                function={"name": tool_name, "arguments": json.dumps({"query": "x"})},
            )
        ],
    )


def _schema_response() -> LLMResponse:
    return LLMResponse(
        content="",
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=200,
        response_time_ms=600,
        tool_calls=[
            ToolCall(
                id="call_schema",
                type="function",
                function={
                    "name": "SampleResponse",
                    "arguments": json.dumps(
                        {"agent_response": "done", "next_action": "continue"}
                    ),
                },
            )
        ],
    )


def _engine_returning(data: str, called_tool: str = "search_file"):
    """An engine whose single tool call returns ``data``, then the schema."""
    provider = AsyncMock()
    provider.route = AsyncMock(
        side_effect=[_tool_call_response(called_tool), _schema_response()]
    )

    registry = MagicMock()
    registry.get_all_tools.return_value = []
    registry.execute_tool = AsyncMock(return_value=ToolResult(success=True, data=data))

    repo = MagicMock()
    repo.save = AsyncMock()
    return MilestoneEngine(
        llm_provider=provider,
        repository=repo,
        investigation_tools=registry,
    )


async def _run(engine):
    return await engine.generator._tool_augmented_generate(
        prompt=vetted("Search"),
        schema_model=SampleResponse,
        investigation_tools=SEARCH_FILE_TOOL,
        tool_context=MagicMock(),
        redaction_ctx=disabled_redaction(),
    )


@pytest.mark.asyncio
async def test_truncation_is_logged_with_what_it_dropped(caplog):
    """The cut must name the tool, the original size, the cap and the overflow.

    Without these four fields the line answers "something was cut" and not
    "how much, from where" — and it is the second question the ceiling
    decision turns on.
    """
    overflow = 1500
    engine = _engine_returning(
        "x" * (StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + overflow)
    )

    with caplog.at_level("WARNING", logger=me.__name__):
        await _run(engine)

    cut = [r for r in caplog.records if r.getMessage() == "tool_result_truncated"]
    assert len(cut) == 1, (
        "the tool-result truncation produced no log record; it is silent, so "
        "nothing on a standalone run can observe that it fired"
    )
    record = cut[0]
    assert record.tool == "search_file"
    assert (
        record.original_chars
        == StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + overflow
    )
    assert record.cap_chars == StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
    assert record.dropped_chars == overflow


@pytest.mark.asyncio
async def test_truncation_counts_against_the_relayed_denominator():
    """A clip rate needs both halves — the fire alone is not a rate.

    ``lifecycle_metrics``' house rule: pair every rule-fire with the outcome it
    should be read against. Here the pair is truncated-over-relayed, so the
    relayed counter and the size observation must fire on the SAME result that
    the truncation counter does.
    """
    engine = _engine_returning(
        "x" * (StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + 1000)
    )

    with (
        patch.object(me, "tool_result_relayed_total") as relayed,
        patch.object(me, "tool_result_truncated_total") as truncated,
        patch.object(me, "tool_result_chars") as sizes,
    ):
        await _run(engine)

    relayed.labels.assert_called_once_with(tool="search_file")
    relayed.labels.return_value.inc.assert_called_once()
    truncated.labels.assert_called_once_with(tool="search_file")
    truncated.labels.return_value.inc.assert_called_once()
    # Observed PRE-cut: a distribution recorded after the cut would pile every
    # oversized result onto the cap value and hide the overflow entirely.
    sizes.labels.assert_called_once_with(tool="search_file")
    sizes.labels.return_value.observe.assert_called_once_with(
        StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + 1000
    )


@pytest.mark.asyncio
async def test_a_result_under_the_cap_is_counted_but_not_reported_as_cut(caplog):
    """The denominator counts everything; the numerator counts only cuts.

    A clip rate that counted uncut results as cuts would read 100% forever.
    """
    engine = _engine_returning(
        "x" * (StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS - 100)
    )

    with caplog.at_level("WARNING", logger=me.__name__):
        with (
            patch.object(me, "tool_result_relayed_total") as relayed,
            patch.object(me, "tool_result_truncated_total") as truncated,
        ):
            await _run(engine)

    relayed.labels.assert_called_once_with(tool="search_file")
    relayed.labels.return_value.inc.assert_called_once()
    truncated.labels.assert_not_called()
    assert not [r for r in caplog.records if r.getMessage() == "tool_result_truncated"]


@pytest.mark.asyncio
async def test_an_unoffered_tool_name_cannot_mint_a_new_metric_label():
    """The tool name is model-supplied, so the label vocabulary must be bounded.

    A model that invents tool names would otherwise mint one Prometheus label
    per invention. Only names this call actually offered are real; everything
    else folds into ``unknown``.
    """
    engine = _engine_returning("x" * 100, called_tool="totally_made_up_tool")

    with patch.object(me, "tool_result_relayed_total") as relayed:
        await _run(engine)

    relayed.labels.assert_called_once_with(tool="unknown")


@pytest.mark.asyncio
async def test_instrumentation_does_not_change_what_the_model_receives():
    """Observability only — the relayed string must be byte-identical to before.

    #1088 is explicit that the ceiling is a separate, unmade decision. This
    pins that the instrumentation did not quietly make it.
    """
    engine = _engine_returning(
        "x" * (StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + 1000)
    )
    await _run(engine)

    second_call = engine.deps.llm_provider.route.call_args_list[1]
    messages = second_call.kwargs["messages"]
    tool_msg = [m for m in messages if m.get("role") == "tool"][0]
    assert tool_msg["content"] == (
        "x" * StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + "\n[truncated]"
    )


KB_QA_TOOL = [{"type": "function", "function": {"name": "kb_qa", "parameters": {}}}]


class _ExpandingRedaction(CaseRedactionContext):
    """A case redaction context (the minting helpers take no other, #1998)
    standing in for PII redaction, which EXPANDS text.

    Every entity becomes a ``<TYPE_digest>`` placeholder: an IPv4 grows from 8
    characters to 29, so a result under the cap can be over it when it is cut.
    """

    def __init__(self, needle: str, replacement: str):
        super().__init__(case_id="case-1088", sanitizer=None, enabled=True)
        self._needle = needle
        self._replacement = replacement

    async def asanitize(self, text: str) -> str:
        return text.replace(self._needle, self._replacement)


async def _run_kb_qa(engine, *, redaction_ctx):
    return await engine.generator._tool_augmented_generate(
        prompt=vetted("Look it up"),
        schema_model=SampleResponse,
        investigation_tools=KB_QA_TOOL,
        tool_context=MagicMock(),
        redaction_ctx=redaction_ctx,
    )


@pytest.mark.asyncio
async def test_a_result_redaction_grew_past_the_cap_is_one_measured_cut(caplog):
    """Measured after redaction, which is the text the cut sees."""
    raw = "10.0.0.1 "
    grown = "<IP_ADDRESS_0123456789abcdef> "
    count = 400
    assert len(raw) * count < StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
    engine = _engine_returning(raw * count, called_tool="kb_qa")

    with caplog.at_level("WARNING", logger=me.__name__):
        await _run_kb_qa(
            engine, redaction_ctx=_ExpandingRedaction(raw.strip(), grown.strip())
        )

    [record] = [r for r in caplog.records if r.getMessage() == "tool_result_truncated"]
    assert record.tool == "kb_qa"
    assert record.original_chars == len(grown) * count
    assert record.dropped_chars == record.original_chars - record.cap_chars
