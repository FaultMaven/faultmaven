"""What ``DocumentQATool`` asks the synthesis model for and does with a cut answer.

Driven with ``CaseEvidenceConfig``, the one store it serves
(``case_evidence_search``).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.infrastructure.llm.providers import LLMResponse, StopReason
from faultmaven.infrastructure.llm.truncation import TRUNCATION_NOTICE
from faultmaven.modules.agent.tools.document_qa_tool import (
    SYNTHESIS_MAX_TOKENS,
    SYNTHESIS_MAX_TOKENS_CEILING,
    DocumentQATool,
)
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from tests.model_content import disabled_redaction

pytestmark = pytest.mark.unit


def _llm_response(content: str, stop_reason: StopReason = StopReason.STOP):
    """Real ``LLMResponse`` rather than a ``MagicMock``.

    A MagicMock answers every attribute with a truthy Mock, so the moment the
    tool started consulting ``is_truncated`` (#1094) the stand-in silently
    claimed every synthesis had been cut off. A fake that cannot say "no" is
    not a fake, it is a defect generator.
    """
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=100,
        response_time_ms=10,
        stop_reason=stop_reason,
    )


def _make_tool(*scores: float):
    chunks = [
        {"content": f"line {i}", "metadata": {"filename": f"{i}.log"}, "score": s}
        for i, s in enumerate(scores)
    ]
    store = MagicMock()
    store.search = AsyncMock(return_value=chunks)
    router = MagicMock()
    router.route = AsyncMock(return_value=_llm_response("synthesized answer"))
    return DocumentQATool(store, router, CaseEvidenceConfig()), router


async def _ask(tool):
    return await tool.answer_question(
        "why", scope_id="case_1", k=5, redaction_ctx=disabled_redaction()
    )


async def test_weak_matches_are_still_answered_from():
    """The case's own evidence has no relevance floor: the closest lines are
    what there is to read."""
    tool, router = _make_tool(0.36, 0.35, 0.34)

    result = await _ask(tool)

    router.route.assert_called_once()
    assert result["chunk_count"] == 3


async def test_the_prompt_keeps_procedural_detail_and_states_no_length():
    tool, router = _make_tool(0.7)

    await _ask(tool)

    prompt = router.route.call_args.kwargs["messages"][-1]["content"].lower()
    assert "preserve procedural detail" in prompt
    assert "never actionable steps" in prompt
    assert "characters" not in prompt


class TestTruncatedSynthesis:
    """A cut answer is returned (#1094), but never as if it were whole: the
    model reasons over it, and "the file says only this" must stay
    distinguishable from "the answer stopped here"."""

    async def test_retries_once_at_double_then_annotates(self):
        tool, router = _make_tool(0.7)
        router.route = AsyncMock(
            side_effect=[
                _llm_response("half an answ", StopReason.MAX_TOKENS),
                _llm_response("half an answ", StopReason.MAX_TOKENS),
            ]
        )

        result = await _ask(tool)

        caps = [c.kwargs["max_tokens"] for c in router.route.call_args_list]
        assert caps == [SYNTHESIS_MAX_TOKENS, SYNTHESIS_MAX_TOKENS_CEILING]
        assert result["truncated"] is True
        assert "half an answ" in result["answer"]
        assert TRUNCATION_NOTICE.strip() in result["answer"]

    async def test_a_recovered_answer_carries_no_notice(self):
        tool, router = _make_tool(0.7)
        router.route = AsyncMock(
            side_effect=[
                _llm_response("half an answ", StopReason.MAX_TOKENS),
                _llm_response("the whole answer"),
            ]
        )

        result = await _ask(tool)

        assert result["truncated"] is False
        assert result["answer"] == "the whole answer"

    async def test_a_complete_answer_is_not_retried(self):
        tool, router = _make_tool(0.7)

        result = await _ask(tool)

        assert router.route.call_count == 1
        assert result["truncated"] is False

    async def test_an_empty_search_reports_the_flag_too(self):
        tool, router = _make_tool()

        result = await _ask(tool)

        assert result["truncated"] is False
        router.route.assert_not_called()
