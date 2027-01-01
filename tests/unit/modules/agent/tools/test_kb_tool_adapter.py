"""Tests for KB tool adapters — KBToolAdapter, CaseEvidenceQAAdapter."""

from unittest.mock import AsyncMock

import pytest

from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from faultmaven.modules.agent.tools.kb_tool_adapter import (
    KB_QA_SECTIONS,
    CaseEvidenceQAAdapter,
    KBToolAdapter,
)
from tests.kb_store import kb_store
from tests.model_content import disabled_redaction
from tests.unit.modules.agent.tools.leaky_failure import (
    assert_reported_by_class,
    leaky_error,
)
from tests.utils import admit_every_parent

#: A case scope as ``case_retrieval_scope`` builds it for a shared case.
CASE_SCOPE = {
    "$or": [
        {"scope": "global"},
        {"parent_document_id": {"$in": ["kb_shared_1", "kb_shared_2"]}},
    ]
}


@pytest.fixture
def context():
    return ToolContext(
        session_id="sess_1",
        case_id="case_123",
        enterprise_id="org_1",
        user_id="user_42",
        kb_scope_filter=CASE_SCOPE,
        redaction_ctx=disabled_redaction(),
    )


@pytest.fixture
def mock_case_evidence_tool():
    tool = AsyncMock()
    tool._arun = AsyncMock(
        return_value="Found 3 OOM errors in the evidence.\n\nSources: app.log"
    )
    return tool


def _chunk(title: str, score: float = 0.7, text: str = "Scale the consumers."):
    return {
        "content": text,
        "score": score,
        "metadata": {"title": title, "parent_document_id": f"rb_{title}"},
    }


def _adapter(store) -> KBToolAdapter:
    return KBToolAdapter(store, admit=admit_every_parent)


@pytest.mark.asyncio
class TestKBToolAdapter:
    """``kb_qa`` searches once, under the case's scope, and returns sections."""

    async def test_searches_under_the_case_scope_and_returns_the_text(self, context):
        store = kb_store(_chunk("Kafka"))

        result = await _adapter(store).execute_with_context(
            {"question": "consumer lag?"}, context
        )

        assert result.success is True
        assert "Scale the consumers." in result.data["sections"]
        store.hybrid_search.assert_awaited_once_with(
            collection_name="faultmaven_kb",
            query="consumer lag?",
            k=KB_QA_SECTIONS,
            where=CASE_SCOPE,
            admit=admit_every_parent,
        )

    async def test_a_context_without_a_scope_is_refused_without_searching(
        self, context
    ):
        """No resolved scope: refuse, rather than invent a narrower one."""
        context.kb_scope_filter = None
        store = kb_store(_chunk("Kafka"))

        result = await _adapter(store).execute_with_context(
            {"question": "test"}, context
        )

        assert result.success is False
        assert "no retrieval scope" in result.error
        assert "draw no conclusion" in result.error
        store.hybrid_search.assert_not_awaited()

    @pytest.mark.parametrize("params", [{}, {"question": ""}, {"question": None}])
    async def test_no_question_is_an_error(self, params, context):
        store = kb_store()
        result = await _adapter(store).execute_with_context(params, context)
        assert result.success is False
        assert "No question" in result.error
        store.hybrid_search.assert_not_awaited()

    async def test_a_listed_section_is_read_by_its_id_without_a_search(self, context):
        store = kb_store(_chunk("Kafka"), _chunk("Redis", 0.45, "Raise maxmemory."))
        adapter = _adapter(store)
        first = await adapter.execute_with_context({"question": "lag?"}, context)
        assert "Raise maxmemory." not in str(first.data)

        second = await adapter.execute_with_context({"section": "[kb2]"}, context)

        assert second.success is True
        assert second.data["sections"].endswith("Raise maxmemory.")
        assert store.hybrid_search.await_count == 1

    async def test_an_id_no_search_of_the_turn_found_is_an_error(self, context):
        store = kb_store()
        result = await _adapter(store).execute_with_context({"section": "kb7"}, context)
        assert result.success is False
        assert "lists no section with that id" in result.error
        store.hybrid_search.assert_not_awaited()

    @pytest.mark.parametrize("section", [None, "", "none", "kb7"])
    async def test_a_question_is_searched_whatever_fills_section(
        self, context, section
    ):
        """Both parameters are optional, and a model fills the one it does not
        use with null or a word."""
        store = kb_store(_chunk("Kafka"))
        adapter = _adapter(store)
        params = {"question": "lag?", "section": section}
        assert adapter.validate_params(params) is None
        result = await adapter.execute_with_context(params, context)
        assert result.success is True and "[kb1]" in result.data["sections"]

    async def test_a_null_question_beside_an_id_reads_the_section(self, context):
        adapter = _adapter(kb_store(_chunk("Kafka")))
        await adapter.execute_with_context({"question": "lag?"}, context)
        params = {"question": None, "section": "kb1"}
        assert adapter.validate_params(params) is None
        result = await adapter.execute_with_context(params, context)
        assert result.success is True and "[kb1]" in result.data["sections"]

    async def test_ids_are_the_turns_and_a_section_keeps_its_own(self, context):
        kafka, redis = _chunk("Kafka"), _chunk("Redis")
        store = kb_store()
        store.hybrid_search.side_effect = [[kafka], [redis, kafka]]
        adapter = _adapter(store)

        await adapter.execute_with_context({"question": "lag?"}, context)
        second = await adapter.execute_with_context({"question": "cache?"}, context)

        labels = [
            line
            for line in second.data["sections"].splitlines()
            if line.startswith("[")
        ]
        assert [line.split("]")[0] for line in labels] == ["[kb2", "[kb1"]


class TestCaseEvidenceQAAdapter:
    """Tests for case evidence Q&A adapter."""

    @pytest.mark.asyncio
    async def test_passes_case_id_from_context(self, mock_case_evidence_tool, context):
        adapter = CaseEvidenceQAAdapter(wrapped_tool=mock_case_evidence_tool)

        result = await adapter.execute_with_context(
            {"question": "Any OOM errors?"}, context
        )

        assert result.success is True
        mock_case_evidence_tool._arun.assert_called_once_with(
            case_id="case_123",
            question="Any OOM errors?",
            k=5,
            redaction_ctx=context.redaction_ctx,
            # A context that gives no tools gets the text that names none (#1977).
            empty_result=CaseEvidenceConfig().empty_result_message,
        )

    def test_adapter_name(self, mock_case_evidence_tool):
        adapter = CaseEvidenceQAAdapter(wrapped_tool=mock_case_evidence_tool)
        assert adapter.name == "case_evidence_search"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_cls, guidance, event",
    [
        (KBToolAdapter, "draw no conclusion about what it holds", "KB query failed"),
        (
            CaseEvidenceQAAdapter,
            "draw no conclusion about the case's evidence",
            "Case evidence search failed",
        ),
    ],
)
async def test_a_failed_search_names_its_class_and_keeps_its_guidance(
    adapter_cls, guidance, event, context, caplog
):
    """#2332: the class and the #943 guidance reach the model; the log names
    the class (#2889)."""
    if adapter_cls is KBToolAdapter:
        adapter = _adapter(kb_store(error=leaky_error()))
    else:
        wrapped = AsyncMock()
        wrapped._arun = AsyncMock(side_effect=leaky_error())
        adapter = adapter_cls(wrapped_tool=wrapped)
    result = await adapter.execute_with_context({"question": "test"}, context)

    assert result.success is False
    assert guidance in result.error
    assert_reported_by_class(result.error, caplog.records, event)
