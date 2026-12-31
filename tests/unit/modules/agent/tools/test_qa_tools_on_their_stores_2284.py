"""Each search tool retrieves through the store production gives it (#2284).

``kb_qa`` is given an ``IKnowledgeVectorStore``, ``case_evidence_search``'s
answerer a ``CaseVectorStore``. ``create_autospec`` of each type proves the
retrieval call the tool makes binds on it; an empty result returns before any
synthesis, so no model is reached.
"""

from unittest.mock import create_autospec, sentinel

import pytest

from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.persistence.case_vector_store import CaseVectorStore
from faultmaven.models.interfaces import IKnowledgeVectorStore
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.case_evidence_qa import AnswerFromCaseEvidence
from faultmaven.modules.agent.tools.kb_sections import NO_SECTION_FOUND
from faultmaven.modules.agent.tools.kb_tool_adapter import KBToolAdapter
from tests.model_content import disabled_redaction
from tests.utils import admit_every_parent

pytestmark = pytest.mark.unit


async def test_the_kb_tool_runs_hybrid_search_on_the_kb_store_interface() -> None:
    store = create_autospec(IKnowledgeVectorStore, instance=True)
    store.hybrid_search.return_value = []
    context = ToolContext(
        session_id="case-1",
        case_id="case-1",
        enterprise_id="ent-1",
        user_id="user-1",
        kb_scope_filter={"scope": "global"},
        redaction_ctx=disabled_redaction(),
    )

    result = await KBToolAdapter(store, admit=admit_every_parent).execute_with_context(
        {"question": "pool exhausted"}, context
    )

    assert result.data == {"sections": NO_SECTION_FOUND}
    store.hybrid_search.assert_awaited_once_with(
        collection_name="faultmaven_kb",
        query="pool exhausted",
        k=5,
        where={"scope": "global"},
        admit=admit_every_parent,
    )
    store.search.assert_not_awaited()


async def test_the_case_tool_runs_search_on_the_case_store() -> None:
    store = create_autospec(CaseVectorStore, instance=True)
    store.search.return_value = []
    router = create_autospec(LLMRouter, instance=True)
    tool = AnswerFromCaseEvidence(vector_store=store, llm_router=router)

    result = await tool.answer_question(
        "first error?",
        "case-1",
        5,
        redaction_ctx=sentinel.redaction_ctx,
        empty_result="nothing",
    )

    assert result["answer"] == "nothing"
    store.search.assert_awaited_once_with(
        collection_name="case_case-1", query="first error?", k=5
    )
    assert router.mock_calls == []
