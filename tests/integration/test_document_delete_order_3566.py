"""The order of an authored document's delete, and what each stop in it answers
and leaves (#3566).

The delete route over the knowledge service, on the databases and record stores
of ``test_finish_deletes_3566.py``. Every answer is also checked to be declared.
At the end: what ``fm-reset-kb`` deletes, keeps and records.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, text

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.bootstrap.kb_init import _read_rows
from faultmaven.cli import reset_kb
from faultmaven.config.settings import reset_settings
from faultmaven.container.providers import services
from faultmaven.exceptions import ConflictError, DatabaseUnavailable
from faultmaven.infrastructure import index_slot
from faultmaven.infrastructure.deletion_records import base
from faultmaven.infrastructure.deletion_records.database import DatabaseDeletionRecords
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.tasks.finish_deletes import Pass, finish_deletes
from faultmaven.modules.auth.contracts import DevUser
from faultmaven.modules.knowledge.api.routes import get_knowledge_service, router
from faultmaven.modules.knowledge.domain.models.conversion import (
    ConversionStatus,
    SourceFileInfo,
)
from faultmaven.modules.knowledge.domain.services import document_deletion, kb_reset
from faultmaven.modules.knowledge.domain.services.conversion_service import (
    draft_retirement,
)
from faultmaven.modules.knowledge.domain.services.conversion_service import (
    service as conversion_service,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
    RunbookConversionEraser,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.job_persistence import (
    _persist_job,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.runbook_scan import (
    _scan_for_runbooks_impl,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
    ConversionService,
)
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (
    DatabaseKnowledgeItemRepository,
)
from tests.integration.modules.knowledge.test_upload_writes_rows_after_ingest_2365 import (
    _drafts,
)
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import bucket, db  # noqa: F401 - fixtures
from tests.integration.test_finish_deletes_3566 import here  # noqa: F401
from tests.runbook_samples import valid_runbook
from tests.unit.modules.knowledge.test_conversion_service import (
    _case_analysis,
    _make_case_draft,
)
from tests.utils import arrived, regex_only_sanitizer

pytestmark = [pytest.mark.integration, pytest.mark.knowledge_base]

DELETED, WILL_FINISH, FAILED = (204, None), (202, None), (500, None)
UNKNOWN = (500, "KNOWLEDGE_DELETE_OUTCOME_UNKNOWN")
UNAVAILABLE = (503, "KNOWLEDGE_DELETE_UNAVAILABLE")
#: The enterprise's items, their shares, drafts, conversions and source files.
KEPT, GONE = (1, 1, 1, 1, 1), (0, 0, 0, 0, 0)
#: ``order.draft_now()`` before the mark, and from it on.
PUBLISHED, DISCARDED = ("verified", True, True), ("discarded", True, False)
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

    async def search(self, *, admit, **_):
        """A hit for each document that has chunks and that the row check admits."""
        return [
            {"id": f"{id}#0", "metadata": {"parent_document_id": id}, "content": "c"}
            for id in await admit(list(self.held))
        ]


def _app():
    app = FastAPI()
    app.include_router(router)
    return app


@functools.cache
def _declared():
    """The answers the route declares: one schema for every test."""
    path = "/knowledge/documents/{document_id}"
    return _app().openapi()["paths"][path]["delete"]["responses"]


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

    async def draft(job, item=None, status=None):
        """Another draft of ``job``: pending, or published as ``item``."""
        status = status or ("verified" if item else "draft")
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
            made |= {"source_type": "case", "live_case_id": f"case_{uuid4().hex[:8]}"}
            job = (await add("conversion_jobs", scope="personal", **made))["id"]
        here.job, here.draft_id = job, await draft(job, id)
        here.store.held[id] = 3
        return id

    now = datetime.now(timezone.utc)
    user = DevUser(owner, owner, "o@e", "o", now, roles=["user"])
    user.enterprise_id = here.enterprise
    app, declared = _app(), _declared()
    for exc_type, handler in get_exception_handlers().items():
        app.add_exception_handler(exc_type, handler)
    app.dependency_overrides[get_knowledge_service] = lambda: here.knowledge
    app.dependency_overrides[require_authentication] = lambda: user

    async def delete(id=None):
        answer = await here.client.delete(f"/knowledge/documents/{id or here.id}")
        code = answer.headers.get("x-error-code")
        if answer.status_code != 404:
            said = declared[str(answer.status_code)]
            if code:
                assert code in said["headers"]["x-error-code"]["schema"]["enum"]
                assert code in said["description"]
        assert ("retry-after" in answer.headers) == (
            (answer.status_code, code) == UNAVAILABLE
        )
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

    async def found():
        """Whether a search returns the document."""
        said = await here.knowledge.search_documents("redis", user=user)
        return here.id in [hit["document_id"] for hit in said["results"]]

    async def draft_now():
        """The draft's status, whether it names the document, and whether its
        conversion holds its case's key."""
        query = (
            "SELECT d.status, d.knowledge_item_id, j.live_case_id FROM "
            "conversion_drafts d JOIN conversion_jobs j ON j.id = d.conversion_id "
            "WHERE d.id = :d"
        )
        ((status, item, key),) = await here.rows(query, d=here.draft_id)
        return status, item == here.id, key is not None

    async def written(state="requested"):
        return [b for b in await here.bodies() if b["state"] == state]

    async def waiting(sessions):
        """Until so many sessions wait for a lock (PostgreSQL)."""
        query = (
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND datname = current_database()"
        )
        while (await here.rows(query))[0][0] < sessions:
            await asyncio.sleep(0.02)

    async def mark(id):
        now = datetime.now(timezone.utc)
        query = "UPDATE knowledge_items SET deleting_since = :now WHERE item_id = :i"
        await here.world.run(query, {"now": now, "i": id})

    async def run():
        return await finish_deletes(here.records, {"document": here.knowledge})

    here.left_of_case = here.left
    here.document, here.draft, here.delete, here.left = document, draft, delete, left
    here.add, here.waiting = add, waiting
    here.marked, here.written, here.mark, here.run = marked, written, mark, run
    here.found, here.draft_now = found, draft_now
    here.id = await document()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as here.client:
        yield here
    for name in ("conversion_drafts", "conversion_jobs", "knowledge_items"):
        query = f"DELETE FROM {name} WHERE enterprise_id = :e"  # noqa: S608
        await here.rows(query, e=here.enterprise)


async def test_a_healthy_delete(order):
    """The vectors are cleared once, after the record, the traces and the mark."""
    seen = []

    async def look(_run):
        traced = order.traces.erase_conversion.await_count
        seen.append((traced, len(await order.written()), await order.marked()))
        assert await order.draft_now() == DISCARDED

    order.store.fault = look
    assert await order.found()
    assert await order.delete() == DELETED

    assert seen == [(1, 1, True)]
    order.traces.erase_conversion.assert_awaited_once_with(order.job, order.enterprise)
    assert await order.left() == GONE and order.store.held == {}
    (requested,), (completed,) = await order.written(), await order.written("completed")
    assert requested["attempt_id"] == completed["attempt_id"]
    assert requested["requested_by"] == order.creators[order.enterprise]
    assert requested["subject"]["enterprise_id"] == order.enterprise
    assert requested["ids"] == {}
    assert completed["counts"] == {"llm_traces": 5, "knowledge_vectors": 3}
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
    assert await order.found() and await order.draft_now() == PUBLISHED
    assert await order.delete() == DELETED


async def test_a_document_that_cannot_be_read_is_not_deleted(order, monkeypatch):
    down = MagicMock(side_effect=DatabaseUnavailable("postgresql://secret-host"))
    with monkeypatch.context() as patch:
        patch.setattr(order.knowledge, "_db_session_factory", down)
        assert await order.delete() == (503, "DATABASE_UNAVAILABLE")

    assert await order.bodies() == [] and not order.store.runs
    order.traces.erase_conversion.assert_not_awaited()
    assert await order.left() == KEPT and await order.draft_now() == PUBLISHED


async def test_a_deployment_with_no_vector_store_deletes(order):
    order.knowledge._vector_store = None
    order.knowledge._has_vector_store = False
    assert await order.delete() == DELETED
    (completed,) = await order.written("completed")
    assert completed["counts"] == {"llm_traces": 5}


def _stop(order, patch, step, error):
    """Make ``step`` of the delete raise ``error``."""
    write = order.records.write

    async def completed(record, *args, **kwargs):
        if record.state == "completed":
            hangs = step == "completed hangs" and error is not asyncio.CancelledError
            await (_hang if hangs else _raising(error))()
        await write(record, *args, **kwargs)
        # Only the hung write gets the short bound: on a busy runner a real one
        # can outlast it.
        patch.setattr(base, "RECORD_WRITE_SECONDS", 0.5)

    if step == "traces":
        patch.setattr(order.traces, "erase_conversion", _raising(error))
    elif step == "vectors":
        patch.setattr(order.store, "fault", _raising(error))
    elif step == "requested":
        patch.setattr(order.records, "_write", _raising(error))
    elif step == "discard":
        patch.setattr(document_deletion, "discard_drafts_naming_item", _raising(error))
    elif step == "drafts":
        patch.setattr(document_deletion, "delete_drafts_naming_item", _raising(error))
    elif step.startswith("completed"):
        patch.setattr(order.records, "write", completed)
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
@pytest.mark.parametrize("step", ["requested", "traces", "discard", "mark"])
async def test_a_stop_before_the_mark_keeps_the_document(
    order, monkeypatch, step, dies
):
    """Search still finds it, and the vector store was not called."""
    with monkeypatch.context() as patch:
        if dies:
            _stop(order, patch, step, asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await order.knowledge.delete_document(order.id)
        else:
            _stop(order, patch, step, ConnectionError)
            said = {"requested": UNAVAILABLE}
            if order.db.kind == "postgresql":
                said["mark"] = UNKNOWN
            assert await order.delete() == said.get(step, FAILED)

    assert await order.left() == KEPT and not await order.marked()
    assert await order.draft_now() == PUBLISHED
    assert not order.store.runs and await order.found()
    recorded = int(step != "requested")
    assert len(await order.written()) == recorded
    # A ``requested`` for a document that is not marked does nothing.
    assert await order.run() == Pass(nothing=recorded)
    assert await order.left() == KEPT and not order.store.runs
    assert await order.delete() == DELETED


@DIES
@pytest.mark.parametrize(
    "step", ["vectors", "drafts", "completed", "completed hangs", "commit"]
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
    assert await order.draft_now() == DISCARDED and not await order.found()
    order.store.held[order.id] = 1
    assert await order.run() == Pass(finished=1)
    assert await order.left() == GONE and order.store.held == {}
    assert (await order.written("completed"))[-1]["requested_by"] is None
    assert await order.run() == Pass(nothing=1)


@pytest.mark.parametrize("fault", [None, "records", "no vector store"])
async def test_a_retry_on_a_marked_document(order, monkeypatch, fault):
    """It starts at the vectors, and asks for no ``requested``."""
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
    """Read again, the document is marked."""
    with monkeypatch.context() as patch:
        _failing_commit(order, patch, "_mark_deleting", failure, landed=True)
        assert await order.delete() == WILL_FINISH

    assert await order.marked() and await order.left() == KEPT
    assert not order.store.runs
    assert await order.run() == Pass(finished=1)
    assert await order.left() == GONE


@pytest.mark.parametrize("bulk", [False, True], ids=["one", "bulk"])
@pytest.mark.parametrize("found", ["gone", "unmarked", "unreadable"])
async def test_an_unanswered_mark(order, monkeypatch, found, bulk):
    """Gone when read again, the document is deleted. Otherwise that COMMIT can
    still land, and the delete is not known to have failed. SQLite answers its
    COMMIT in-process, so there it is an ordinary failure."""
    gone = found == "gone"
    with monkeypatch.context() as patch:
        _failing_commit(order, patch, "_mark_deleting", TimeoutError(), landed=gone)
        marking = order.knowledge._mark_deleting

        async def then(document_id):
            try:
                await marking(document_id)
            finally:
                if gone:  # the finisher of another server
                    assert await order.run() == Pass(finished=1)
                if found == "unreadable":
                    down = MagicMock(side_effect=ConnectionError("s3://secret-host"))
                    patch.setattr(order.knowledge, "_db_session_factory", down)

        patch.setattr(order.knowledge, "_mark_deleting", then)
        if bulk:
            body = {"document_ids": [order.id]}
            answer = await order.client.post(
                "/knowledge/documents/bulk-delete", json=body
            )
            said = answer.json()
            assert (said["deleted_count"], said["finishing_count"]) == (int(gone), 0)
            failed = [f"Document {order.id}: delete failed"]
            assert said["errors"] == ([] if gone else failed)
        else:
            in_doubt = UNKNOWN if order.db.kind == "postgresql" else FAILED
            assert await order.delete() == (DELETED if gone else in_doubt)
    assert await order.left() == (GONE if gone else KEPT)


@pytest.mark.parametrize("found", ["marked", "gone", "unreadable"])
@pytest.mark.parametrize("fails", ["gate", "requested", "traces", "mark"])
async def test_a_failure_while_another_delete_runs(order, monkeypatch, fails, found):
    """The answer is what the document, read again, shows; and what was known
    before when it cannot be read."""
    names = {
        "gate": (order.knowledge, "_db_session_factory"),
        "requested": (order.records, "_write"),
        "traces": (order.traces, "erase_conversion"),
        "mark": (order.knowledge, "_mark_deleting"),
    }
    owner, name = names[fails]
    broken, opened = [], []

    @asynccontextmanager
    async def sessions():
        """The delete's first, after the route's own read, fails at the gate; the
        ones after a failure do when the document is unreadable."""
        opened.append(1)
        if fails == "gate" and len(opened) == 2:
            await overtaken()
        if broken and found == "unreadable":
            raise ConnectionError("postgresql://secret-host")
        async with get_db_session() as session:
            yield session

    async def overtaken(*args, **kwargs):
        with pytest.MonkeyPatch.context() as inner:
            for whose, what in names.values():
                inner.setattr(whose, what, real[what])
            if found == "marked":
                inner.setattr(order.store, "fault", _raising())
            if found != "unreadable":
                expected = WILL_FINISH if found == "marked" else DELETED
                assert await order.delete() == expected
        broken.append(fails)
        raise ConnectionError("s3://secret-host")

    real = {what: getattr(whose, what) for whose, what in names.values()}
    with monkeypatch.context() as patch:
        if fails != "gate":
            patch.setattr(owner, name, overtaken)
        patch.setattr(order.knowledge, "_db_session_factory", sessions)
        said = {"marked": WILL_FINISH, "gone": DELETED}.get(found)
        if fails == "gate" and found == "gone":
            said = (404, None)
        known = UNAVAILABLE if fails == "requested" else FAILED
        assert await order.delete() == (said or known)

    assert broken == [fails]
    assert await order.left() == (GONE if found == "gone" else KEPT)
    assert await order.marked() == (found == "marked")


async def test_a_mark_lost_to_another_delete_discards_nothing(order, monkeypatch):
    async def marked_meanwhile(*_):
        await order.mark(order.id)
        return 5

    monkeypatch.setattr(order.traces, "erase_conversion", marked_meanwhile)
    order.store.fault = _raising()
    assert await order.delete() == WILL_FINISH
    assert await order.draft_now() == PUBLISHED
    order.store.fault = None
    assert await order.delete() == DELETED and await order.left() == GONE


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


async def test_a_verified_draft_that_names_no_item_keeps_its_conversion(order):
    """An older version left such drafts (#2369)."""
    await order.draft(order.job, status="verified")
    assert await order.delete() == DELETED
    assert await order.left() == (0, 0, 1, 1, 1)


async def test_two_siblings_deleted_at_once_take_their_conversion_once(order):
    second = await order.document(job=order.job)
    both = asyncio.Barrier(2)

    async def together(_run):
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


async def test_from_the_mark_on_nothing_shows_the_documents_draft(order):
    """While the vector store is down: not the drafts list, not the statistics; and
    the draft holds neither its ``runbook_id`` nor its case."""
    owner = order.creators[order.enterprise]
    held = "SELECT runbook_id FROM conversion_drafts WHERE id = :d"
    ((runbook_id,),) = await order.rows(held, d=order.draft_id)
    case = await order.case(marked=False, records=())
    owns = "UPDATE conversion_jobs SET case_id = :c, live_case_id = :c WHERE id = :j"
    await order.world.run(owns, {"c": case, "j": order.job})

    async def shown():
        listed = await _drafts(get_db_session, owner)
        stats = await order.knowledge.get_knowledge_stats()
        return order.draft_id in [d["draft_id"] for d in listed], (
            stats["total_documents"]
        )

    async def convert_again():
        draft = _make_case_draft()
        draft.runbook_id = runbook_id
        await _persist_job(
            get_db_session,
            None,
            conversion_id=f"conv_{uuid4().hex[:8]}",
            user_id=owner,
            enterprise_id=order.enterprise,
            scope="personal",
            team_id=None,
            status=ConversionStatus.COMPLETED,
            source_file=SourceFileInfo(filename="c", size_bytes=1, content_type="x"),
            analysis=_case_analysis(),
            drafts=[draft],
            created_at=datetime.now(timezone.utc),
            source_type="case",
            case_id=case,
            sanitizer=regex_only_sanitizer(),
        )

    listed, counted = await shown()
    assert listed and counted
    with pytest.raises(ConflictError):
        await convert_again()

    order.store.fault = _raising()
    assert await order.delete() == WILL_FINISH
    assert await order.draft_now() == DISCARDED
    assert await shown() == (False, counted - 1)
    await convert_again()

    order.store.fault = None
    assert await order.run() == Pass(finished=1)
    # The new conversion, and the case's share.
    assert await order.left() == (0, 1, 1, 1, 1)


@pytest.mark.parametrize("discard", ["draft route", "scan", "reset"])
async def test_a_discard_a_case_erase_and_a_document_delete_do_not_deadlock(
    order, monkeypatch, tmp_path, discard
):
    """The discard has written the draft and is about to release its case's key,
    or the reset has its locks, and the other two wait for it (#3566)."""
    if order.db.kind != "postgresql":
        pytest.skip("SQLite has no row locks")
    owner = order.creators[order.enterprise]
    case = await order.case(marked=False, records=())
    owns = "UPDATE conversion_jobs SET case_id = :c WHERE id = :j"
    await order.world.run(owns, {"c": case, "j": order.job})
    if discard == "scan":
        pending = "UPDATE conversion_drafts SET status = 'draft' WHERE id = :d"
        await order.world.run(pending, {"d": order.draft_id})
    written, go_on = asyncio.Event(), asyncio.Event()
    release = draft_retirement.release_live_case_key_if_drained

    async def paused(session, *args):
        if not written.is_set():
            await session.flush()
            written.set()
            await go_on.wait()
        return await release(session, *args)

    for module in (draft_retirement, conversion_service):
        monkeypatch.setattr(module, "release_live_case_key_if_drained", paused)
    release = kb_reset.delete_what_hangs_on if discard == "reset" else release
    monkeypatch.setattr(kb_reset, "delete_what_hangs_on", paused)

    async def discarding():
        if discard == "draft route":
            conversions = ConversionService(
                sanitizer=regex_only_sanitizer(),
                llm_router=AsyncMock(),
                db_session_factory=get_db_session,
                trace_eraser=None,
            )
            return await conversions.delete_draft(order.job, order.draft_id, owner)
        if discard == "scan":
            return await _scan_for_runbooks_impl(
                tmp_path,
                get_db_session,
                None,
                owner,
                order.enterprise,
                sanitizer=regex_only_sanitizer(),
            )
        async with get_db_session() as session:
            await kb_reset.delete_knowledge_base(
                session, order.records, purged=None, all_drafts=False, counts={}
            )
            await session.commit()

    first = asyncio.create_task(discarding())
    await arrived(written.wait(), first, "the discard")
    eraser = RunbookConversionEraser(get_db_session)
    erase = asyncio.create_task(eraser.erase_case(case, order.enterprise))
    try:
        await arrived(order.waiting(1), erase, "the case erase's wait")
        delete = asyncio.create_task(order.delete())
        await arrived(order.waiting(2), delete, "the document delete's wait")
    finally:
        go_on.set()  # its locks would block the clean-up after a failure

    _, erased, answer = await asyncio.gather(first, erase, delete)
    left_to_them = (0, (404, None)) if discard == "reset" else (3, DELETED)
    assert (erased, answer) == left_to_them
    # The case's share is left.
    assert await order.left() == (0, 1, 0, 0, 0)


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


async def test_a_bulk_delete_while_the_vector_store_is_down(order):
    ids = [order.id, await order.document()]
    order.store.fault = _raising()
    answer = await order.client.post(
        "/knowledge/documents/bulk-delete", json={"document_ids": ids}
    )
    said = answer.json()
    assert (said["deleted_count"], said["finishing_count"]) == (2, 2)
    assert not said["errors"]
    order.store.fault = None
    assert await order.run() == Pass(finished=2) and await order.left() == GONE


async def test_a_record_of_another_enterprise_finishes_nothing(order):
    await order.mark(order.id)
    outcome = await order.knowledge.finish_delete(order.id, order.enterprises[1])
    assert outcome == "nothing" and not order.store.runs
    assert await order.left() == KEPT


#: A reset runs in a single-tenant install only, whose records are a table.
A_RESET = pytest.mark.parametrize("here", ["table"], indirect=True)


@pytest.fixture
def reset(order, monkeypatch, tmp_path):
    """Run ``fm-reset-kb`` over the database of ``order``, whose vector store is a
    directory of the test's own."""
    store = tmp_path / "chroma"
    store.mkdir()
    (store / "chroma.sqlite3").write_bytes(b"vectors")
    monkeypatch.setenv("CHROMADB_KB_PERSIST_DIR", str(store))
    monkeypatch.delenv("CHROMADB_URL", raising=False)
    reset_settings()
    monkeypatch.setattr(services, "llm_trace_eraser", lambda settings: order.traces)

    async def run(keep_chroma=False, all_drafts=False):
        return await reset_kb.reset_kb(
            dry_run=False,
            all_drafts=all_drafts,
            rebuild=False,
            keep_chroma=keep_chroma,
        )

    run.store = store
    return run


async def _shared_job(order):
    """Give the document's conversion a team share too."""
    shared = {"resource_type": "conversion_job", "resource_id": order.job}
    await order.add("resource_shares", scope_type="team", scope_id="t1", **shared)


@A_RESET
@pytest.mark.parametrize("keep_chroma", [False, True])
async def test_a_reset_deletes_and_records_each_document(
    order, reset, capsys, keep_chroma
):
    """Two documents share a conversion, which goes with the last. A shipped runbook
    goes too, and has no record. A conversion with a pending draft, and one that
    published nothing, stay whole."""
    await _shared_job(order)
    first_job = order.job
    second = await order.document(job=first_job)
    shipped = "kb_0123456789ab"
    await order.add("knowledge_items", item_id=shipped, owner_id=None)
    third = await order.document()
    pending = await order.draft(order.job)
    source = await order.add("uploaded_files", upload_source="conversion_source")
    named = {"source_file_id": source["file_id"], "scope": "personal"}
    await order.add("conversion_jobs", source_type="document", **named)

    assert await reset(keep_chroma=keep_chroma) == 0

    # The pending draft with its conversion, and the one that published nothing.
    assert await order.left() == (0, 0, 1, 2, 2)
    drafts = await order.rows(
        "SELECT id FROM conversion_drafts WHERE enterprise_id = :e", e=order.enterprise
    )
    assert [d for (d,) in drafts] == [pending]
    assert await order.written() == []
    completed = await order.written("completed")
    assert sorted(b["subject"]["id"] for b in completed) == sorted(
        [order.id, second, third]
    )
    assert len({b["attempt_id"] for b in completed}) == 1
    assert {b["requested_by"] for b in completed} == {None}
    counts = {"vector_store_kept": 1} if keep_chroma else {}
    assert [b["counts"] for b in completed] == [counts] * 3
    ids = [b["ids"] for b in completed]
    assert [len(i["drafts"]) for i in ids] == [1, 1, 1]
    assert [c for i in ids for c in i["conversions"]] == [first_job]
    assert sum(len(i["source_files"]) for i in ids) == 1
    assert reset.store.exists() is keep_chroma
    out = capsys.readouterr().out
    assert "Deleted 4 knowledge_items rows." in out
    assert "Deleted the 3 conversion_drafts rows" in out
    assert "the 1 conversion_jobs rows nothing else uses" in out


@A_RESET
async def test_a_reset_of_every_draft_leaves_no_conversion(order, reset):
    await _shared_job(order)
    await order.draft(order.job)
    await order.document()
    await order.draft(order.job, status="discarded")

    assert await reset(all_drafts=True) == 0
    assert await order.left() == GONE


@A_RESET
@pytest.mark.parametrize("all_drafts", [False, True])
async def test_a_reset_finishes_a_delete_that_stopped(
    order, reset, monkeypatch, all_drafts
):
    """Its document is marked, and its draft is discarded and still names it."""
    with monkeypatch.context() as patch:
        _stop(order, patch, "vectors", ConnectionError)
        assert await order.delete() == WILL_FINISH
    assert await order.left() == KEPT and await order.draft_now() == DISCARDED

    assert await reset(all_drafts=all_drafts) == 0

    assert await order.left() == GONE
    (completed,) = await order.written("completed")
    assert completed["ids"]["drafts"] == [order.draft_id]
    assert await order.run() == Pass(nothing=1)


@A_RESET
@pytest.mark.parametrize("all_drafts", [False, True])
async def test_a_reset_that_cannot_record_deletes_nothing(
    order, reset, monkeypatch, capsys, all_drafts
):
    """The second record fails: the first document and its record come back."""
    await order.document()
    before = await order.left()
    insert_record, records = DatabaseDeletionRecords._insert, []

    async def second_fails(self, record, session):
        records.append(record)
        if len(records) == 2:
            raise ConnectionError("s3://secret-host")
        await insert_record(self, record, session)

    with monkeypatch.context() as patch:
        patch.setattr(DatabaseDeletionRecords, "_insert", second_fails)
        assert await reset(all_drafts=all_drafts) == 1

    assert await order.left() == before == (2, 2, 2, 2, 2)
    assert await order.draft_now() == ("verified", False, True)
    assert await order.bodies() == [] and reset.store.exists()
    out = capsys.readouterr().out
    assert "Nothing was written" in out and "ConnectionError" in out
    assert "secret-host" not in out and "Deleted" not in out
    assert await reset(all_drafts=all_drafts) == 0


@pytest.fixture
async def publish(order, monkeypatch):
    """Publish a pending draft of the document's conversion, as its verify does."""
    pending = await order.add(
        "conversion_drafts",
        conversion_id=order.job,
        content=valid_runbook("Kafka Consumer Lag"),
        runbook_id="rb-kafka-lag",
        validation_passed=True,
        status="draft",
    )
    order.draft_id = pending["id"]
    monkeypatch.setattr(
        order.knowledge, "_index_document_in_vector_store", AsyncMock(return_value=3)
    )
    conversions = ConversionService(
        sanitizer=regex_only_sanitizer(),
        llm_router=AsyncMock(),
        db_session_factory=get_db_session,
        knowledge_service=order.knowledge,
        trace_eraser=order.traces,
    )

    async def run():
        owner = order.creators[order.enterprise]
        verified = await conversions.verify_draft(order.job, order.draft_id, owner)
        order.id = verified.knowledge_item_id

    return run


@A_RESET
@pytest.mark.parametrize("all_drafts", [False, True])
async def test_a_publish_that_commits_while_a_reset_waits_stays_whole(
    order, reset, publish, monkeypatch, capsys, all_drafts
):
    """Its runbook is written once the reset has locked the documents, and its
    COMMIT comes once the reset has the conversions too."""
    if order.db.kind != "postgresql":
        pytest.skip("SQLite has no row locks")
    at_commit, go_on = asyncio.Event(), asyncio.Event()
    commit = DatabaseKnowledgeItemRepository.commit

    async def held(repo):
        at_commit.set()
        await go_on.wait()
        await commit(repo)

    monkeypatch.setattr(DatabaseKnowledgeItemRepository, "commit", held)
    lock = text("SELECT id FROM conversion_jobs WHERE id = :j FOR UPDATE")
    try:
        async with get_db_session() as other:
            await other.execute(lock, {"j": order.job})
            resetting = asyncio.create_task(reset(all_drafts=all_drafts))
            await arrived(order.waiting(1), resetting, "the reset's wait for the job")
            publishing = asyncio.create_task(publish())
            await arrived(at_commit.wait(), publishing, "the publish's COMMIT")
            await other.rollback()
        if all_drafts:
            await arrived(order.waiting(1), resetting, "the reset's wait for the draft")
        else:
            await asyncio.wait({resetting}, timeout=1)
    finally:
        go_on.set()
    await publishing
    assert await resetting == 0

    assert await order.draft_now() == ("verified", True, True)
    assert await order.left() == (1, 0, 1, 1, 1)
    out = capsys.readouterr().out
    assert "Deleted 1 knowledge_items rows." in out
    assert "Kept 1 knowledge_items rows" in out
    if all_drafts:
        assert "Deleted 1 conversion_drafts rows" in out
        assert "Deleted 0 conversion_jobs rows" in out
        assert "Kept 1 conversion_drafts rows and 1 conversion_jobs rows" in out
    else:
        assert "Deleted the 1 conversion_drafts rows" in out
        assert "the 0 conversion_jobs rows nothing else uses" in out


@A_RESET
async def test_a_publish_that_comes_after_a_resets_locks_publishes_nothing(
    order, reset, publish, monkeypatch
):
    """The reset has read which conversions a document that stays uses. No
    document is deleted first, whose delete would lock SQLite's writers out."""
    assert await order.delete() == DELETED
    began, publishing = asyncio.Event(), []
    create, real = DatabaseKnowledgeItemRepository.create, kb_reset.delete_conversions

    async def creating(repo, item):
        began.set()
        return await create(repo, item)

    async def meanwhile(*args):
        publishing.append(asyncio.create_task(publish()))
        await arrived(began.wait(), publishing[0], "the publish's first write")
        await asyncio.wait(publishing, timeout=1)
        return await real(*args)

    monkeypatch.setattr(DatabaseKnowledgeItemRepository, "create", creating)
    monkeypatch.setattr(kb_reset, "delete_conversions", meanwhile)
    assert await reset(all_drafts=True) == 0

    with pytest.raises(ConflictError):
        await publishing[0]
    assert await order.left() == GONE


@A_RESET
async def test_a_reset_run_again_after_it_stopped_before_the_vector_store(
    order, reset, monkeypatch
):
    with monkeypatch.context() as patch:

        def dies(path):
            raise asyncio.CancelledError

        patch.setattr(shutil, "rmtree", dies)
        with pytest.raises(asyncio.CancelledError):
            await reset()
    assert await order.left() == GONE and reset.store.exists()

    assert await reset() == 0
    assert not reset.store.exists()
    assert len(await order.written("completed")) == 1
