"""``POST /knowledge/search`` applies every narrowing and ordering field it
accepts from the ``knowledge_items`` row, as the full-text route does, and
reports the row's category and priority.

``category`` and ``tags`` narrow the vector query itself (to the matching rows'
ids), never its hits afterwards, so a small category whose chunks rank below
the store's deepening bound is still found. ``rank_by="priority"`` orders by the
row's priority. Everything is real but the embedder: an on-disk ChromaDB, an
FK-on SQLite, the production ``KnowledgeVectorStore`` and ``KnowledgeService``.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, MagicMock, patch

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import faultmaven.infrastructure.knowledge.knowledge_vector_store as kvs_module
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
    KnowledgeVectorStore,
)
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
    DatabaseKnowledgeItemRepository,
)
from faultmaven.utils.runbook_id import item_id_from_runbook_id
from tests.chroma_clients import closed_at_teardown
from tests.utils import regex_only_sanitizer, seed_enterprises, seed_users

pytestmark = [pytest.mark.integration, pytest.mark.knowledge_base]

OWNER = "user-search-narrows"
USER = SimpleNamespace(user_id=OWNER, enterprise_id=STANDALONE_ENTERPRISE_ID)
QUERY = "connection pool exhausted"
_DIM = 8


def _unit(*leading: float) -> List[float]:
    vector = list(leading) + [0.0] * (_DIM - len(leading))
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector]


Q = _unit(1.0)


def _vector(rank: int) -> List[float]:
    """Lower ``rank`` sits nearer ``Q``."""
    return _unit(1.0, 0.05 * (rank + 1))


#: Vector order A, B, C; the rows say otherwise.
ROWS = {
    "a": {"category": "network", "tags": ["dns"], "priority": "low"},
    "b": {"category": "database", "tags": ["postgres"], "priority": "high"},
    "c": {"category": "database", "tags": ["redis"], "priority": "medium"},
}


def _id(name: str) -> str:
    return item_id_from_runbook_id(f"narrow-{name}")


def _text(name: str) -> str:
    return f"# Runbook {name}\nConnection pool exhausted; queries time out under load."


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'kb.db'}", poolclass=NullPool
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as session:
        await seed_enterprises(session, [STANDALONE_ENTERPRISE_ID])
        await seed_users(session, [OWNER], enterprise_id=STANDALONE_ENTERPRISE_ID)
    yield sessions
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fixed_query_embedding():
    with patch.object(
        kvs_module, "embed_query_or_raise", new=AsyncMock(return_value=list(Q))
    ):
        yield


async def _ingest(service, factory, name: str, rank: int, row: dict) -> None:
    await service.ingest_runbook(
        document_id=_id(name),
        title=f"Runbook {name}",
        content=_text(name),
        enterprise_id=STANDALONE_ENTERPRISE_ID,
        scope="global",
        prechunked=[(_text(name), _vector(rank))],
        shipped=True,
    )
    async with factory() as session:
        repo = DatabaseKnowledgeItemRepository(session)
        stored = await repo.get_by_id(_id(name))
        await repo.update_fields(
            _id(name),
            {
                "category": row["category"],
                "tags": row["tags"],
                "metadata": {**(stored.metadata or {}), "priority": row["priority"]},
            },
        )


def _service(factory, store) -> KnowledgeService:
    return KnowledgeService(
        sanitizer=regex_only_sanitizer(),
        tracer=MagicMock(),
        vector_store=store,
        db_session_factory=factory,
    )


@pytest.fixture
async def kb(factory, tmp_path):
    chroma = closed_at_teardown(
        chromadb.PersistentClient(
            path=str(tmp_path / "chroma"),
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=False),
        )
    )
    service = _service(factory, KnowledgeVectorStore(chroma))
    for rank, (name, row) in enumerate(ROWS.items()):
        await _ingest(service, factory, name, rank, row)
    return service


def _names(answer: dict) -> List[str]:
    by_id = {_id(name): name for name in ROWS}
    return [by_id.get(r["document_id"], r["document_id"]) for r in answer["results"]]


async def test_unfiltered_the_vector_order_stands(kb):
    """The control: without a narrowing field, every row in vector order."""
    assert _names(await kb.search_documents(QUERY, user=USER)) == ["a", "b", "c"]


async def test_category_narrows_to_the_rows_in_it(kb):
    answer = await kb.search_documents(QUERY, category="database", user=USER)
    assert _names(answer) == ["b", "c"]


async def test_tags_narrow_to_the_rows_holding_one(kb):
    answer = await kb.search_documents(QUERY, tags=["redis"], user=USER)
    assert _names(answer) == ["c"]


async def test_a_category_no_row_holds_answers_nothing(kb):
    answer = await kb.search_documents(QUERY, category="storage", user=USER)
    assert answer["results"] == [] and "error" not in answer


async def test_rank_by_priority_orders_by_the_row(kb):
    answer = await kb.search_documents(QUERY, rank_by="priority", user=USER)
    assert _names(answer) == ["b", "c", "a"]


async def test_each_result_reports_its_row_s_category_tags_and_priority(kb):
    answer = await kb.search_documents(QUERY, user=USER)
    reported = {
        name: (
            r["metadata"]["category"],
            r["metadata"]["tags"],
            r["metadata"]["priority"],
        )
        for name, r in zip(_names(answer), answer["results"])
    }
    assert reported == {
        n: (row["category"], row["tags"], row["priority"]) for n, row in ROWS.items()
    }


async def test_without_a_vector_store_category_still_narrows(factory, kb):
    answer = await _service(factory, None).search_documents(
        QUERY, category="database", user=USER
    )
    assert sorted(_names(answer)) == ["b", "c"]


async def test_a_small_category_below_the_deepening_bound_is_found(factory, tmp_path):
    """Thirty runbooks of one category outrank the one runbook of another. At
    ``limit=1`` the store deepens to at most ``8 x k`` chunks, so a filter
    applied to its hits would find nothing; narrowing the query finds it."""
    chroma = closed_at_teardown(
        chromadb.PersistentClient(
            path=str(tmp_path / "deep"),
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=False),
        )
    )
    service = _service(factory, KnowledgeVectorStore(chroma))
    for rank in range(30):
        await _ingest(
            service,
            factory,
            f"crowd-{rank}",
            rank,
            {"category": "network", "tags": ["dns"], "priority": "low"},
        )
    await _ingest(
        service,
        factory,
        "rare",
        60,
        {"category": "database", "tags": ["postgres"], "priority": "low"},
    )

    answer = await service.search_documents(
        QUERY, category="database", limit=1, user=USER
    )

    assert [r["document_id"] for r in answer["results"]] == [_id("rare")]


async def test_an_unfiltered_search_reads_only_its_hits_rows(factory, kb, monkeypatch):
    """The labels need only the hits' rows: no read of every visible row. At
    ``limit=1`` the store recalls three chunks; three more rows rank below."""
    for rank, name in enumerate(("d", "e", "f"), start=3):
        await _ingest(
            kb,
            factory,
            name,
            rank,
            {"category": "network", "tags": ["dns"], "priority": "low"},
        )
    real = DatabaseKnowledgeItemRepository.list_search_attributes
    asked = []

    async def recording(self, *args, **kwargs):
        asked.append(kwargs.get("item_ids"))
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(
        DatabaseKnowledgeItemRepository, "list_search_attributes", recording
    )

    answer = await kb.search_documents(QUERY, limit=1, user=USER)

    assert _names(answer) == ["a"]
    assert len(asked) == 1 and _id("a") in asked[0]
    assert not set(asked[0]) & {_id(n) for n in ("d", "e", "f")}


async def test_the_fallback_narrows_before_its_scoring_cap(factory, kb, monkeypatch):
    """With room to score one row, each category still finds its rows: the
    filter runs over every visible row, then the cap."""
    import faultmaven.modules.knowledge.domain.services.knowledge_service as ks

    monkeypatch.setattr(ks, "_MAX_SCORED_DOCUMENTS", 1)
    fallback = _service(factory, None)

    for category in ("network", "database"):
        answer = await fallback.search_documents(QUERY, category=category, user=USER)
        found = {ROWS[n]["category"] for n in _names(answer)}
        assert found == {category}, (category, _names(answer))


async def test_a_narrowing_past_one_batch_answers_as_one_query(
    factory, kb, monkeypatch
):
    """One ``$in`` per batch of ids, the query embedded once: the merged
    answer is the unbatched one, its best hit in the second batch. ``b`` also
    holds ``dns`` now, so ``tags=["dns"]`` matches ``a`` and ``b``; batched one
    id at a time in id order, ``b`` comes first and ``a``, the nearer, second."""
    import faultmaven.infrastructure.embedding_guard as guard
    import faultmaven.modules.knowledge.domain.services.knowledge_service as ks

    async with factory() as session:
        await DatabaseKnowledgeItemRepository(session).update_fields(
            _id("b"), {"tags": ["postgres", "dns"]}
        )
    assert sorted([_id("a"), _id("b")]) == [_id("b"), _id("a")]
    whole = await kb.search_documents(QUERY, tags=["dns"], user=USER)
    embed = AsyncMock(return_value=list(Q))
    monkeypatch.setattr(guard, "embed_query_or_raise", embed)
    monkeypatch.setattr(ks, "_NARROW_BATCH_IDS", 1)

    batched = await kb.search_documents(QUERY, tags=["dns"], user=USER)
    best = await kb.search_documents(QUERY, tags=["dns"], limit=1, user=USER)

    assert _names(batched) == _names(whole) == ["a", "b"]
    assert _names(best) == ["a"]
    assert embed.await_count == 2


async def test_a_failed_record_read_says_unavailable_not_zero(kb, monkeypatch):
    async def failing(self, *args, **kwargs):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(
        DatabaseKnowledgeItemRepository, "list_search_attributes", failing
    )

    for kwargs in ({}, {"category": "database"}):
        answer = await kb.search_documents(QUERY, user=USER, **kwargs)
        assert answer["results"] == []
        assert "not a result of zero matches" in answer["error"].lower(), answer


async def test_both_routes_report_a_row_with_no_priority_as_normal(factory, kb):
    async with factory() as session:
        repo = DatabaseKnowledgeItemRepository(session)
        stored = await repo.get_by_id(_id("a"))
        await repo.update_fields(
            _id("a"), {"metadata": {**(stored.metadata or {}), "priority": None}}
        )

    semantic = await kb.search_documents(QUERY, user=USER)
    lexical = await _service(factory, None).search_documents(QUERY, user=USER)

    for answer in (semantic, lexical):
        by_name = dict(zip(_names(answer), answer["results"]))
        assert by_name["a"]["metadata"]["priority"] == "normal"
