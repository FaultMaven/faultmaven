"""#3650: a runbook is named as a source only when the answer drew on it.

Sources were every document with a chunk over the relevance floor, and the
relay wrapper asked for a source line after every ``kb_qa`` answer. A systemd
case was told its answer rested on Kubernetes and NGINX runbooks, in a reply
that itself said the knowledge base held no such procedure. The synthesiser
now declares the chunks it used, and the wrapper asks for a source line only
when the answer lists one.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.core.investigation.milestone_engine.text_budget import (
    KB_QA_RELAY_SUFFIX,
    KB_QA_RELAY_SUFFIX_NO_SOURCES,
)
from faultmaven.infrastructure.llm.providers.base import LLMResponse, StopReason
from faultmaven.infrastructure.llm.truncation import TRUNCATION_NOTICE
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.document_qa_tool import (
    NOTHING_CLOSE_ENOUGH,
    DocumentQATool,
)
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from faultmaven.modules.agent.tools.kb_configs.unified_kb_config import (
    UnifiedKBConfig,
)
from faultmaven.modules.agent.tools.used_chunks import (
    USED_CHUNKS_LABEL,
    split_used_chunks,
)
from tests.model_content import disabled_redaction

pytestmark = pytest.mark.unit

_TITLES = ["Pod CrashLoopBackOff", "Unit File Paths", "NGINX 502"]


def _tool(reply, *, scores=(0.62, 0.6, 0.55), config=None, stop=StopReason.STOP):
    chunks = [
        {"content": f"body-{t}", "metadata": {"title": t}, "score": s}
        for t, s in zip(_TITLES, scores)
    ]
    store = MagicMock()
    store.hybrid_search = AsyncMock(return_value=chunks)
    store.search = AsyncMock(return_value=chunks)
    router = MagicMock()
    router.route = AsyncMock(
        return_value=LLMResponse(
            content=reply,
            confidence=0.9,
            provider="test",
            model="test-model",
            tokens_used=100,
            response_time_ms=10,
            stop_reason=stop,
        )
    )
    return DocumentQATool(store, router, config or UnifiedKBConfig()), router


async def _answer(reply, **kwargs) -> tuple[str, list[str]]:
    tool, _router = _tool(reply, **kwargs)
    text, cited = await tool.answer_with_citations(
        "a unit fails with 203/EXEC", redaction_ctx=disabled_redaction()
    )
    return text, [c["metadata"]["title"] for c in cited]


def _relayed(answer: str) -> str:
    return StructuredOutputGenerator._format_tool_result(
        ToolResult(success=True, data=answer), tool_name="kb_qa"
    )


async def test_only_the_runbook_the_answer_used_is_cited():
    text, cited = await _answer("CHUNKS USED: 2\nCorrect ExecStart.")
    assert text == "Correct ExecStart.\n\nSources: Unit File Paths"
    assert cited == ["Unit File Paths"]
    assert _relayed(text).endswith(KB_QA_RELAY_SUFFIX)


async def test_an_answer_built_from_no_runbook_asks_for_no_source_line():
    text, cited = await _answer(
        "CHUNKS USED: none\nThe documents hold no systemd procedure."
    )
    assert cited == []
    assert "Sources:" not in text
    relayed = _relayed(text)
    assert relayed.endswith(KB_QA_RELAY_SUFFIX_NO_SOURCES)
    assert "SOURCE CITATION" not in relayed
    assert "calling the response schema tool" in relayed


async def test_none_and_no_more_says_nothing_was_close_enough():
    text, cited = await _answer("CHUNKS USED: none")
    assert text.strip() == NOTHING_CLOSE_ENOUGH
    assert cited == []


@pytest.mark.parametrize(
    "answer", [NOTHING_CLOSE_ENOUGH, UnifiedKBConfig().empty_result_message]
)
def test_a_search_that_found_nothing_asks_for_no_source_line(answer):
    text = UnifiedKBConfig().format_response(answer, [], 0, 0.0)
    assert _relayed(text).endswith(KB_QA_RELAY_SUFFIX_NO_SOURCES)


def test_an_answers_own_last_line_is_not_read_as_the_source_list():
    prose = "Restart it.\n\nSources: the unit's journal."
    text = UnifiedKBConfig().format_response(prose, [], 3, 0.6)
    assert _relayed(text).endswith(KB_QA_RELAY_SUFFIX_NO_SOURCES)


async def test_a_used_chunk_is_cited_whatever_its_score():
    """The reranker can put a chunk under the cosine floor in front of the
    synthesiser; an answer built from it does not claim to draw on none."""
    text, cited = await _answer("CHUNKS USED: 2\nFix it.", scores=(0.62, 0.48, 0.41))
    assert cited == ["Unit File Paths"]
    assert _relayed(text).endswith(KB_QA_RELAY_SUFFIX)


async def test_none_with_its_reason_cites_nothing():
    """The reported failure, with the model explaining itself."""
    text, cited = await _answer(
        "CHUNKS USED: none (chunks 1-3 are about Kubernetes and NGINX)\n"
        "The documents hold no systemd procedure."
    )
    assert cited == []
    assert text.strip() == "The documents hold no systemd procedure."
    assert _relayed(text).endswith(KB_QA_RELAY_SUFFIX_NO_SOURCES)


async def test_a_reply_that_declares_nothing_is_cited_by_the_floor(caplog):
    text, cited = await _answer("Correct ExecStart.", scores=(0.62, 0.6, 0.41))
    assert cited == _TITLES[:2]
    assert text.startswith("Correct ExecStart.")
    assert "declared no chunks used" in caplog.text


async def test_a_cut_answer_keeps_its_declaration_and_its_notice():
    text, cited = await _answer(
        "CHUNKS USED: 2\nCorrect Exec", stop=StopReason.MAX_TOKENS
    )
    assert cited == ["Unit File Paths"]
    assert TRUNCATION_NOTICE.strip() in text
    assert USED_CHUNKS_LABEL not in text


async def test_case_evidence_is_not_asked_and_its_answer_is_left_alone():
    reply = "CHUNKS USED: 1\nfirst error at line 4"
    tool, router = _tool(reply, config=CaseEvidenceConfig())
    result = await tool.answer_question(
        "first error?", "case_1", 3, redaction_ctx=disabled_redaction()
    )
    assert result["answer"] == reply
    assert len(result["cited_chunks"]) == 3
    prompt = router.route.call_args.kwargs["messages"][-1]["content"]
    assert USED_CHUNKS_LABEL not in prompt


async def test_the_runbook_synthesis_is_asked_for_the_line():
    tool, router = _tool("CHUNKS USED: 1\nx")
    await tool.answer_with_citations("q", redaction_ctx=disabled_redaction())
    prompt = router.route.call_args.kwargs["messages"][-1]["content"]
    assert f"`{USED_CHUNKS_LABEL} none`" in prompt


@pytest.mark.parametrize(
    "reply, answer, used",
    [
        ("CHUNKS USED: 1, 3\nDo it.", "Do it.", {1, 3}),
        ("**Chunks used:** Chunk 2\n\nDo it.", "Do it.", {2}),
        ("`CHUNKS USED: 2`\nDo it.", "Do it.", {2}),
        ("CHUNKS USED: none\nNothing.", "Nothing.", set()),
        ("CHUNKS USED: None.", "", set()),
        ("CHUNKS USED: none of the 3 chunks\nNothing.", "Nothing.", set()),
        ("CHUNKS USED: 0\nNothing.", "Nothing.", set()),
        ("CHUNKS USED: N/A\nNothing.", "Nothing.", set()),
        ("CHUNKS USED: 1, 3 (2 is about ECS)\nDo it.", "Do it.", {1, 3}),
        ("CHUNKS USED: 1-3\nDo it.", "Do it.", {1, 2, 3}),
        ("CHUNKS USED: 1 and 3\nDo it.", "Do it.", {1, 3}),
        ("CHUNKS USED: [1], [3]\nDo it.", "Do it.", {1, 3}),
        ("CHUNKS USED: 2 Correct it.", "Correct it.", {2}),
        ("Here it is.\nCHUNKS USED: none\nNo.", "Here it is.\nNo.", set()),
        # Numbers it was not given name nothing.
        ("CHUNKS USED: 9\nDo it.", "Do it.", None),
        ("CHUNKS USED: 1, 9\nDo it.", "Do it.", {1}),
        ("CHUNKS USED:\nDo it.", "Do it.", set()),
        ("CHUNKS USED:\n1, 3\nDo it.", "Do it.", {1, 3}),
        ("CHUNKS USED:\n1. Stop it.\n2. Fix it.", "1. Stop it.\n2. Fix it.", set()),
        ("CHUNKS USED: No. 2\nDo it.", "Do it.", None),
        ("CHUNKS USED: none (1-3 are about ECS)", "", set()),
        ("Here:\n\n\nCHUNKS USED: 1\nDo it.", "Here:\n\n\nDo it.", {1}),
        ("Do it.\nCHUNKS USED: 1", "Do it.", {1}),
        ("a\nb\nc\nCHUNKS USED: 1", "a\nb\nc\nCHUNKS USED: 1", None),
        ("CHUNKS USED: the NGINX one\nDo it.", "Do it.", None),
        ("", "", None),
    ],
)
def test_the_declaration_line_is_read_and_removed(reply, answer, used):
    assert split_used_chunks(reply, 3) == (answer, used)
