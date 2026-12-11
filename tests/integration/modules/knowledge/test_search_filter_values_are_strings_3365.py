"""A knowledge search's ``filters`` values are strings, so no caller-built structure reaches the vector query (#3365).

``POST /knowledge/search`` reads ``filters["document_type"]`` into the vector
store's ``where`` clause. The request model types every filter value as ``str``,
so a list, an operator dict or a number is a 422 at the boundary, on both search
routes, before the service runs. A string still narrows the search as before.

Everything is real but the store: the routes, the request model and the
``KnowledgeService``; the store records the ``where`` it is handed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.modules.knowledge.api.routes import (
    get_current_user_optional,
    get_knowledge_service,
)
from faultmaven.modules.knowledge.api.routes import router as knowledge_router
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
    build_kb_scope_filter,
)

pytestmark = pytest.mark.integration

USER = "user-3365"
NON_STRING_VALUES = [
    {"$in": ["runbook", "guide"]},
    ["runbook"],
    7,
]


class _RecordingStore:
    """The KB vector store, reduced to recording each ``where`` it is handed."""

    def __init__(self) -> None:
        self.wheres: List[Dict[str, Any]] = []

    async def search(self, collection_name, query, k=5, where=None, **_kwargs):
        self.wheres.append(where)
        return []


def _client(service: KnowledgeService) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(knowledge_router)
    app.state.team_service = None
    app.dependency_overrides[get_knowledge_service] = lambda: service
    app.dependency_overrides[get_current_user_optional] = lambda: SimpleNamespace(
        user_id=USER, enterprise_id=STANDALONE_ENTERPRISE_ID
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    )


@pytest.fixture
def store() -> _RecordingStore:
    return _RecordingStore()


@pytest.fixture
def service(store) -> KnowledgeService:
    return KnowledgeService(
        sanitizer=MagicMock(),
        tracer=MagicMock(),
        vector_store=store,
        db_session_factory=MagicMock(),
    )


@pytest.mark.parametrize("value", NON_STRING_VALUES, ids=["dict", "list", "int"])
async def test_a_non_string_filter_value_is_refused_before_the_vector_query(
    service, store, value
):
    async with _client(service) as client:
        answered = await client.post(
            "/knowledge/search",
            json={"query": "disk full", "filters": {"document_type": value}},
        )

    assert answered.status_code == 422
    assert store.wheres == []


@pytest.mark.parametrize("value", NON_STRING_VALUES, ids=["dict", "list", "int"])
async def test_a_non_string_filter_value_is_refused_by_the_full_text_search(
    service, value
):
    service.fulltext_search_documents = AsyncMock(return_value={"results": []})
    async with _client(service) as client:
        answered = await client.post(
            "/knowledge/documents/search",
            json={"query": "disk full", "filters": {"document_type": value}},
        )

    assert answered.status_code == 422
    service.fulltext_search_documents.assert_not_awaited()


async def test_a_string_filter_value_narrows_the_vector_query(service, store):
    async with _client(service) as client:
        answered = await client.post(
            "/knowledge/search",
            json={"query": "disk full", "filters": {"document_type": "runbook"}},
        )

    assert answered.status_code == 200
    scope = build_kb_scope_filter(USER, [], enterprise_id=STANDALONE_ENTERPRISE_ID)
    assert store.wheres == [{"$and": [scope, {"document_type": "runbook"}]}]
