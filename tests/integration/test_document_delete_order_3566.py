"""The order of an authored document's delete, and what each stop in it answers
and leaves (#3566).

The delete route over the knowledge service, on the databases and record stores
of ``test_finish_deletes_3566.py``. Every answer is also checked to be declared.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert

from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.bootstrap.kb_init import _read_rows
from faultmaven.infrastructure import index_slot
from faultmaven.infrastructure.deletion_records import base
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.tasks.finish_deletes import Pass, finish_deletes
from faultmaven.modules.auth.contracts import DevUser
from faultmaven.modules.knowledge.api.routes import get_knowledge_service, router
from faultmaven.modules.knowledge.domain.services import document_deletion
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (
    DatabaseKnowledgeItemRepository,
)
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import bucket, db  # noqa: F401 - fixtures
from tests.integration.test_finish_deletes_3566 import here  # noqa: F401
from tests.utils import regex_only_sanitizer

pytestmark = [pytest.mark.integration, pytest.mark.knowledge_base]

DELETED, WILL_FINISH, FAILED = (204, None), (202, None), (500, None)
UNKNOWN = (500, "KNOWLEDGE_DELETE_OUTCOME_UNKNOWN")
UNAVAILABLE = (503, "KNOWLEDGE_DELETE_UNAVAILABLE")
#: The enterprise's items, their shares, drafts, conversions and source files.
KEPT, GONE = (1, 1, 1, 1, 1), (0, 0, 0, 0, 0)
_COUNTED = "knowledge_items resource_shares conversion_drafts conversion_jobs"


class _Vectors:
    """The chunks each document has. ``fault(run)`` runs before each clearing, with
    how many there were of that document."""

    def __init__(self):
        self.held, self.runs, self.fault = {}, Counter(), None
        self.delete_generation = AsyncMock()

    async def delete_documents_by_parent_id(self, document_id):
        self.runs[document_id] += 1
        if self.fault:
            await self.fault(self.runs[document_id])
        return self.held.pop(document_id, 0)


@pytest.fixture
async def order(here):  # noqa: F811
    """``here`` with one document published from a conversion, and its owner's
    DELETE."""
    here.enterprise = here.enterprises[0]
    owner = here.creators[here.enterprise]
    here.store = _Vectors()
    here.traces = SimpleNamespace(erase_conversion=AsyncMock(return_value=5))
    here.knowledge = KnowledgeService(
        sanitizer=regex_only_sanitizer(),
        tracer=MagicMock(),
        vector_store=here.store,
        db_session_factory=get_db_session,
        trace_eraser=here.traces,
        deletion_records=here.records,
    )

    async def add(name, **fixed):
        ids = {"enterprise_id": here.enterprise, "user_id": owner}
        row = here.world.row(name, ids, **fixed)
        await here.world.run(insert(_TABLES[name]).values(row))
        return row

    async def draft(job, item=None):
        """Another draft of ``job``: pending, or published as ``item``."""
        status = "verified" if item else "draft"
        named = {"conversion_id": job, "knowledge_item_id": item, "status": status}
        return (await add("conversion_drafts", **named))["id"]

    async def document(job=None):
        """A published document with a team share, from a conversion."""
        id = str(uuid4())
        kept = {"owner_id": owner, "tags": ["redis"], "helpful_count": 9}
        await add("knowledge_items", item_id=id, **kept)
        await add(
            "resource_shares",
            resource_type="knowledge_item",
            resource_id=id,
            scope_type="team",
            scope_id="t1",
        )
        if job is None:
            source = await add("uploaded_files", upload_source="conversion_source")
            made = {"source_file_id": source["file_id"], "failure_modes_detected": 1}
            job = (await add("conversion_jobs", scope="personal", **made))["id"]
        here.job, here.draft_id = job, await draft(job, id)
        here.store.held[id] = 3
        return id

    now = datetime.now(timezone.utc)
    user = DevUser(owner, owner, "o@e", "o", now, roles=["user"])
    user.enterprise_id = here.enterprise
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_knowledge_service] = lambda: here.knowledge
    app.dependency_overrides[require_authentication] = lambda: user
    path = "/knowledge/documents/{document_id}"
    declared = app.openapi()["paths"][path]["delete"]["responses"]

    async def delete(id=None):
        answer = await here.client.delete(f"/knowledge/documents/{id or here.id}")
        code = answer.headers.get("x-error-code")
        if answer.status_code != 404:
            said = declared[str(answer.status_code)]
            if code:
                assert code in said["headers"]["x-error-code"]["schema"]["enum"]
                assert code in said["description"]
        assert ("retry-after" in answer.headers) == (answer.status_code == 503)
        assert answer.status_code >= 300 or answer.content == b""
        return answer.status_code, code

    async def left():
        counts = [
            f"(SELECT count(*) FROM {name} WHERE enterprise_id = :e)"  # noqa: S608
            for name in (*_COUNTED.split(), "uploaded_files")
        ]
        query = f"SELECT {', '.join(counts)}"
        return tuple((await here.rows(query, e=here.enterprise))[0])

    async def marked():
        return here.id in await here.knowledge.marked_for_deletion(here.enterprise)

    async def written(state="requested"):
        return [b for b in await here.bodies() if b["state"] == state]

    async def mark(id):
        now = datetime.now(timezone.utc)
        query = "UPDATE knowledge_items SET deleting_since = :now WHERE item_id = :i"
        await here.world.run(query, {"now": now, "i": id})

    async def run():
        return await finish_deletes(here.records, {"document": here.knowledge})

    here.document, here.draft, here.delete, here.left = document, draft, delete, left
    here.marked, here.written, here.mark, here.run = marked, written, mark, run
    here.id = await document()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as here.client:
        yield here
    for name in ("conversion_drafts", "conversion_jobs", "knowledge_items"):
        query = f"DELETE FROM {name} WHERE enterprise_id = :e"  # noqa: S608
        await here.rows(query, e=here.enterprise)


async def test_a_healthy_delete(order):
    """The traces and the vectors are cleared once the record is stored, and the
    vectors again once the document is marked."""
    seen = []

    async def look(run):
        traced = order.traces.erase_conversion.await_count
        seen.append((traced, len(await order.written()), await order.marked()))
        if run == 2:
            order.store.held[order.id] = 1  # landed after the first clearing

    order.store.fault = look
    assert await order.delete() == DELETED

    assert seen == [(1, 1, False), (1, 1, True)]
    order.traces.erase_conversion.assert_awaited_once_with(order.job, order.enterprise)
    assert await order.left() == GONE and order.store.held == {}
    (requested,), (completed,) = await order.written(), await order.written("completed")
    assert requested["attempt_id"] == completed["attempt_id"]
    assert requested["requested_by"] == order.creators[order.enterprise]
    assert requested["subject"]["enterprise_id"] == order.enterprise
    assert requested["ids"] == {}
    assert completed["counts"] == {"llm_traces": 5, "knowledge_vectors": 4}
    assert completed["ids"]["drafts"] == [order.draft_id]
    assert completed["ids"]["conversions"] == [order.job]
    assert len(completed["ids"]["source_files"]) == 1
    assert await order.delete() == (404, None)
    assert await order.run() == Pass(nothing=1)


def _raising(error=ConnectionError):
    async def fail(*args, **kwargs):
        raise error("s3://secret-host")

    return fail


async def _hang(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.mark.parametrize("fault", ["down", "hangs", "none composed", "no vector store"])
async def test_nothing_is_cleared_when_the_delete_cannot_start(
    order, monkeypatch, fault
):
    with monkeypatch.context() as patch:
        if fault == "none composed":
            patch.setattr(order.knowledge, "_deletion_records", None)
        elif fault == "no vector store":  # its construction failed
            patch.setattr(order.knowledge, "_vector_store", None)
        else:
            write = _raising() if fault == "down" else _hang
            patch.setattr(order.records, "_write", write)
            patch.setattr(base, "RECORD_WRITE_SECONDS", 0.05)
        expected = FAILED if fault == "no vector store" else UNAVAILABLE
        assert await order.delete() == expected

    assert order.store.held == {order.id: 3} and not order.store.runs
    order.traces.erase_conversion.assert_not_awaited()
    assert await order.bodies() == []
    assert await order.left() == KEPT and not await order.marked()
    assert await order.delete() == DELETED


async def test_a_deployment_with_no_vector_store_deletes(order):
    order.knowledge._vector_store = None
    order.knowledge._has_vector_store = False
    assert await order.delete() == DELETED
    (completed,) = await order.written("completed")
    assert completed["counts"] == {"llm_traces": 5}


def _stop(order, patch, step, error):
    """Make ``step`` of the delete raise ``error``."""
    run = {"first clearing": 1, "second clearing": 2}.get(step)
    write = order.records.write

    async def clearing(n):
        if n == run:
            await _raising(error)()

    async def completed(record, *args, **kwargs):
        if record.state == "completed":
            hangs = step == "completed hangs" and error is not asyncio.CancelledError
            await (_hang if hangs else _raising(error))()
        return await write(record, *args, **kwargs)

    if step == "traces":
        patch.setattr(order.traces, "erase_conversion", _raising(error))
    elif run:
        patch.setattr(order.store, "fault", clearing)
    elif step == "drafts":
        patch.setattr(document_deletion, "delete_drafts_naming_item", _raising(error))
    elif step.startswith("completed"):
        patch.setattr(order.records, "write", completed)
        patch.setattr(base, "RECORD_WRITE_SECONDS", 0.5)
    else:
        name = {"mark": "_mark_deleting", "commit": "_clear_and_delete"}[step]
        _failing_commit(order, patch, name, error("s3://secret-host"))


def _failing_commit(order, patch, name, failure, landed=False, first=True):
    """Make the COMMIT of ``name`` raise, landed or not, or, with ``first`` false,
    what closes its session."""
    real = getattr(order.knowledge, name)

    @asynccontextmanager
    async def sessions():
        async with get_db_session() as session:
            commit = session.commit

            async def failing():
                if landed:
                    await commit()
                raise failure

            if first:
                session.commit = failing
            yield session
            if not first:
                raise failure

    async def step(*args):
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(order.knowledge, "_db_session_factory", sessions)
            return await real(*args)

    patch.setattr(order.knowledge, name, step)


DIES = pytest.mark.parametrize("dies", [False, True], ids=["fails", "process dies"])


@DIES
@pytest.mark.parametrize("step", ["traces", "first clearing", "mark"])
async def test_a_stop_before_the_mark_keeps_the_document(
    order, monkeypatch, step, dies
):
    with monkeypatch.context() as patch:
        if dies:
            _stop(order, patch, step, asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await order.knowledge.delete_document(order.id)
        else:
            _stop(order, patch, step, ConnectionError)
            in_doubt = step == "mark" and order.db.kind == "postgresql"
            assert await order.delete() == (UNKNOWN if in_doubt else FAILED)

    assert await order.left() == KEPT and not await order.marked()
    assert len(await order.written()) == 1
    # A ``requested`` for a document that is not marked does nothing.
    assert await order.run() == Pass(nothing=1)
    assert await order.left() == KEPT
    assert await order.delete() == DELETED


@DIES
@pytest.mark.parametrize(
    "step", ["second clearing", "drafts", "completed", "completed hangs", "commit"]
)
async def test_a_stop_after_the_mark_ends_in_a_deleted_document(
    order, monkeypatch, step, dies
):
    with monkeypatch.context() as patch:
        if dies:
            _stop(order, patch, step, asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await order.knowledge.delete_document(order.id)
        else:
            _stop(order, patch, step, ConnectionError)
            assert await order.delete() == WILL_FINISH

    assert await order.left() == KEPT and await order.marked()
    order.store.held[order.id] = 1
    assert await order.run() == Pass(finished=1)
    assert await order.left() == GONE and order.store.held == {}
    assert (await order.written("completed"))[-1]["requested_by"] is None
    assert await order.run() == Pass(nothing=1)


@pytest.mark.parametrize("fault", [None, "records", "no vector store"])
async def test_a_retry_on_a_marked_document(order, monkeypatch, fault):
    """It starts at the second clearing, and asks for no ``requested``."""
    await order.mark(order.id)
    with monkeypatch.context() as patch:
        if fault == "records":
            patch.setattr(order.records, "write", _raising())
        elif fault:
            patch.setattr(order.knowledge, "_vector_store", None)
        assert await order.delete() == (WILL_FINISH if fault else DELETED)

    assert await order.written() == []
    order.traces.erase_conversion.assert_not_awaited()
    assert await order.left() == (KEPT if fault else GONE)
    assert await order.delete() == ((204 if fault else 404), None)


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionResetError()], ids=repr)
async def test_a_mark_that_landed_with_no_answer(order, monkeypatch, failure):
    """SQLite answers its COMMIT in-process, so there it is an ordinary failure."""
    with monkeypatch.context() as patch:
        _failing_commit(order, patch, "_mark_deleting", failure, landed=True)
        on_pg = order.db.kind == "postgresql"
        assert await order.delete() == (UNKNOWN if on_pg else FAILED)

    assert await order.marked() and await order.left() == KEPT
    assert await order.run() == Pass(finished=1)
    assert await order.left() == GONE


async def test_a_session_that_fails_after_the_mark_landed(order, monkeypatch):
    failure = ConnectionResetError()
    _failing_commit(order, monkeypatch, "_mark_deleting", failure, first=False)
    assert await order.delete() == DELETED
    assert await order.left() == GONE


async def test_a_202_for_a_document_that_is_gone_already(order, monkeypatch):
    with monkeypatch.context() as patch:
        fails = TimeoutError()
        _failing_commit(order, patch, "_clear_and_delete", fails, landed=True)
        assert await order.delete() == WILL_FINISH
    assert await order.left() == GONE
    assert await order.run() == Pass(nothing=1)


async def test_the_second_of_two_siblings_takes_their_conversion(order):
    """A pending draft, or a sibling that is not marked, keeps it; and a marked
    sibling whose delete stopped does not."""
    second = await order.document(job=order.job)
    pending = await order.draft(order.job)

    assert await order.delete() == DELETED
    assert await order.left() == (1, 1, 2, 1, 1)
    assert await order.delete(second) == DELETED
    assert await order.left() == (0, 0, 1, 1, 1)  # the pending draft's

    drop = "DELETE FROM conversion_drafts WHERE id = :d"
    third = await order.document(job=order.job)
    fourth = await order.document(job=order.job)
    await order.rows(drop, d=pending)
    await order.mark(fourth)
    assert await order.delete(third) == DELETED
    assert await order.left() == (1, 1, 0, 0, 0)
    assert await order.delete(fourth) == DELETED
    assert await order.left() == GONE


async def test_two_siblings_deleted_at_once_take_their_conversion_once(order):
    second = await order.document(job=order.job)
    both = asyncio.Barrier(2)

    async def together(run):
        if run == 2:
            await both.wait()

    order.store.fault = together
    answers = await asyncio.gather(order.delete(), order.delete(second))
    order.store.fault = None

    # SQLite may refuse the second writer; the finisher then ends its delete.
    assert DELETED in answers and set(answers) <= {DELETED, WILL_FINISH}
    assert answers == [DELETED] * 2 or order.db.kind == "sqlite"
    await order.run()
    assert await order.left() == GONE
    taken = [b["ids"].get("conversions") for b in await order.written("completed")]
    assert sorted(taken) == [[], [order.job]]


async def test_a_marked_document_is_in_no_read_and_takes_no_edit(order, monkeypatch):
    owner, ent = order.creators[order.enterprise], order.enterprise

    async def readers():
        async with get_db_session() as session:
            repo = DatabaseKnowledgeItemRepository(session)
            found = [
                await repo.list_for_inventory(ent, user_id=owner),
                await repo.search_by_tags(ent, ["redis"]),
                await repo.get_items_without_embeddings(ent),
                await repo.get_most_helpful(ent),
            ]
            found = [[i.item_id for i in items] for items in found]
            found.append(list(await repo.admitted_generations([order.id])))
            found.append(await repo.visible_item_ids([order.id], ent, user_id=owner))
        found.append([r[0] for r in await _read_rows(get_db_session)])
        return [order.id in ids for ids in found]

    url = f"/knowledge/documents/{order.id}"
    assert await readers() == [True] * 7
    assert (await order.client.get(url)).status_code == 200

    await order.mark(order.id)

    assert await readers() == [False] * 7
    assert (await order.client.get(url)).status_code == 404
    assert order.id not in (await order.client.get("/knowledge/documents")).text
    assert (await order.client.put(url, json={"title": "x"})).status_code == 404
    assert await order.knowledge.reindex_missing_vectors([order.id]) == {order.id: 0}


@pytest.mark.parametrize("when", ["embedding", "before its write"])
async def test_an_edit_in_flight_when_the_mark_lands(order, monkeypatch, when):
    """It is abandoned, and takes the chunks it wrote with it."""
    wrote = []

    async def index(document, generation=None, **_):
        wrote.append(generation)
        if when == "embedding":
            await order.mark(order.id)
        return 3

    write = DatabaseKnowledgeItemRepository.update_fields

    async def late(repo, *args, **kwargs):
        if when == "before its write":
            await order.mark(order.id)
        return await write(repo, *args, **kwargs)

    monkeypatch.setattr(order.knowledge, "_index_document_in_vector_store", index)
    monkeypatch.setattr(
        index_slot, "encode_in_worker", lambda _t, texts, _g: [[0.1]] * len(texts)
    )
    monkeypatch.setattr(DatabaseKnowledgeItemRepository, "update_fields", late)
    edited = await order.knowledge.update_document_metadata(
        order.id, principal=order.creators[order.enterprise], content="# New\nbody"
    )

    assert edited is None and len(wrote) == 1
    order.store.delete_generation.assert_awaited_once_with(order.id, wrote[0])


async def test_a_bulk_delete_after_a_record_is_refused(order, monkeypatch):
    """The rest fail with no other call to the store; what is marked is counted,
    and finished later."""
    ids = [order.id, await order.document(), marked := await order.document()]
    await order.mark(marked)
    calls = []

    async def refuse(*args, **kwargs):
        calls.append(args)
        raise ConnectionError("s3://secret-host")

    with monkeypatch.context() as patch:
        patch.setattr(order.records, "_write", refuse)
        answer = await order.client.post(
            "/knowledge/documents/bulk-delete", json={"document_ids": ids}
        )
    said = answer.json()
    assert (said["deleted_count"], said["finishing_count"]) == (1, 1)
    assert said["errors"] == [f"Document {id}: delete failed" for id in ids[:2]]
    assert len(calls) == 1 and order.store.held == {id: 3 for id in ids[:2]}

    answer = await order.client.post(
        "/knowledge/documents/bulk-delete", json={"document_ids": ids}
    )
    said = answer.json()
    assert (said["deleted_count"], said["finishing_count"]) == (3, 0)
    assert await order.left() == GONE


async def test_a_record_of_another_enterprise_finishes_nothing(order):
    await order.mark(order.id)
    outcome = await order.knowledge.finish_delete(order.id, order.enterprises[1])
    assert outcome == "nothing" and not order.store.runs
    assert await order.left() == KEPT
