"""The order of a case delete, and what each stop in it answers and leaves (#3566).

The delete route over the case service, on the databases and record stores of
``test_finish_deletes_3566.py``. Every answer is also checked to be declared.
"""

from __future__ import annotations

import asyncio
import functools
from types import SimpleNamespace

import fakeredis
import fakeredis.aioredis as fakeredis_aio
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert
from sqlalchemy.exc import DBAPIError

from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.infrastructure.concurrency.inflight import (
    CaseDeleteGate,
    hold_case,
    tombstone_key,
)
from faultmaven.infrastructure.deletion_records import base
from faultmaven.infrastructure.deletion_records.base import DeletionRecordsError
from faultmaven.infrastructure.tasks.finish_deletes import Pass
from faultmaven.modules.case.api.routes.dependencies import (
    _di_get_case_service_dependency,
)
from faultmaven.modules.case.api.routes.router import router
from faultmaven.modules.case.contracts import CaseDeletion
from faultmaven.modules.case.infrastructure import case_driver_sql
from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository.repository import (
    PostgreSQLHybridCaseRepository,
)
from faultmaven.modules.case.infrastructure.sqlite_case_repository.repository import (
    SQLiteCaseRepository,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
    RunbookConversionEraser,
)
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import bucket, db  # noqa: F401 - fixtures
from tests.integration.test_finish_deletes_3566 import GONE, KEPT, here  # noqa: F401
from tests.unit.modules.case.test_turn_receipt_1888 import _user

pytestmark = [pytest.mark.integration]

DELETED, WILL_FINISH = (204, None), (202, None)
FAILED = (500, "DELETE_CASE_ERROR")
UNKNOWN = (500, "CASE_DELETE_OUTCOME_UNKNOWN")
UNAVAILABLE = (503, "CASE_DELETE_UNAVAILABLE")
IN_PROGRESS = (409, "CASE_WORK_IN_PROGRESS")


class _Store:
    """One store of case data. ``fault(run)`` runs before each clearing."""

    store_name = "uploads"

    def __init__(self):
        self.held, self.runs, self.fault = {}, 0, None

    async def erase_case(self, case_id, enterprise_id):
        self.runs += 1
        if self.fault:
            await self.fault(self.runs)
        return self.held.pop(case_id, 0)


def _app():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app


@functools.cache
def _declared():
    """The answers the route declares. The schema is the same for every test, and
    building it takes longer than most of them."""
    path = "/api/v1/cases/{case_id}"
    return _app().openapi()["paths"][path]["delete"]["responses"]


@pytest.fixture
async def order(here):  # noqa: F811
    """``here`` with one case holding data, and its creator's DELETE."""
    here.store = _Store()
    here.service.store_erasers = [here.store]
    here.enterprise = here.enterprises[0]
    creator = here.creators[here.enterprise]
    here.id = await here.case(marked=False, records=())
    here.key = (here.enterprise, here.id)
    here.store.held[here.id] = 3

    app, declared = _app(), _declared()
    app.dependency_overrides[_di_get_case_service_dependency] = lambda: here.service
    app.dependency_overrides[require_authentication] = lambda: _user(creator)

    async def delete():
        answer = await here.client.delete(f"/api/v1/cases/{here.id}")
        said, header = declared[str(answer.status_code)], answer.headers
        code = header.get("x-error-code")
        if code:
            assert code in said["headers"]["x-error-code"]["schema"]["enum"]
        assert ("retry-after" in header) == (answer.status_code in (409, 503))
        if answer.status_code < 300:
            assert answer.content == b""
            return answer.status_code, None
        in_body = answer.json()["detail"]["error"]["code"]
        assert code in (None, in_body) and in_body in said["description"]
        return answer.status_code, in_body

    async def marked():
        return here.id in await here.repository.list_marked_case_ids(here.enterprise)

    async def written(state="requested"):
        return [b for b in await here.bodies() if b["state"] == state]

    here.delete, here.marked, here.written = delete, marked, written
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as here.client:
        yield here


async def test_a_healthy_delete(order):
    """Each store is cleared twice: once the record is stored, and once marked."""
    seen = []

    async def look(run):
        seen.append((len(await order.written()), await order.marked()))
        if run == 1:
            return
        order.store.held[order.id] = 1  # landed after the first clearing

    order.store.fault = look
    assert await order.delete() == DELETED

    assert seen == [(1, False), (1, True)]
    assert await order.left(order.id) == GONE and order.store.held == {}
    (requested,), (completed,) = await order.written(), await order.written("completed")
    assert requested["attempt_id"] == completed["attempt_id"]
    assert requested["requested_by"] == order.creators[order.enterprise]
    assert completed["counts"] == {"uploads": 4}
    assert await order.delete() == DELETED
    assert await order.run() == Pass(nothing=1)


def _raising(error=ConnectionError):
    async def fail(*args, **kwargs):
        raise error("s3://secret-host")

    return fail


async def _hang(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.mark.parametrize("fault", ["down", "hangs", "none composed", "no lease store"])
async def test_nothing_is_cleared_when_the_delete_cannot_start(
    order, monkeypatch, fault
):
    write = {"down": _raising(), "hangs": _hang}.get(fault)
    with monkeypatch.context() as patch:
        if write:
            patch.setattr(order.records, "_write", write)
            patch.setattr(base, "RECORD_WRITE_SECONDS", 0.05)
        elif fault == "none composed":
            patch.setattr(order.service, "deletion_records", None)
        else:
            patch.setattr(order.service, "delete_gate", CaseDeleteGate(None))
        assert await order.delete() == UNAVAILABLE

    assert order.store.runs == 0 and order.store.held == {order.id: 3}
    assert not await order.redis.exists(tombstone_key(order.key))
    assert await order.left(order.id) == KEPT and not await order.marked()
    assert await order.delete() == DELETED


@pytest.mark.parametrize("step", ["ids", "first clearing", "mark"])
async def test_a_failure_before_the_mark_keeps_the_case(order, monkeypatch, step):
    async def first(run):
        await _raising()()

    with monkeypatch.context() as patch:
        if step == "ids":
            patch.setattr(order.service, "record_ids", _raising())
        elif step == "mark":
            patch.setattr(case_driver_sql, "mark_deleting", _raising())
        else:
            patch.setattr(order.store, "fault", first)
        assert await order.delete() == FAILED

    assert order.store.runs == (step != "ids")
    assert len(await order.written()) == (step != "ids")
    assert await order.left(order.id) == KEPT and not await order.marked()
    assert not await order.redis.exists(tombstone_key(order.key))
    # A ``requested`` for a case that is not marked does nothing.
    assert await order.run() == Pass(nothing=int(step != "ids"))
    assert await order.left(order.id) == KEPT
    assert await order.delete() == DELETED


@pytest.mark.parametrize(
    "step",
    ["second clearing", "the process dies", "row", "completed", "completed hangs"],
)
async def test_a_failure_after_the_mark_ends_in_a_deleted_case(
    order, monkeypatch, step
):
    write = order.records.write
    dies = step == "the process dies"

    async def second(run):
        order.store.held[order.id] = 1
        if run == 2:
            await _raising(asyncio.CancelledError if dies else ConnectionError)()

    async def completed(record, *args, **kwargs):
        if record.state == "completed":
            await (_hang if step == "completed hangs" else _raising())()
        await write(record, *args, **kwargs)
        # Only the hung write gets the short bound: on a busy runner a real one
        # can outlast it.
        patch.setattr(base, "RECORD_WRITE_SECONDS", 0.5)

    with monkeypatch.context() as patch:
        if step == "row":
            patch.setattr(order.repository, "delete", _raising())
        elif step.startswith("completed"):
            patch.setattr(order.records, "write", completed)
        else:
            patch.setattr(order.store, "fault", second)
        if dies:
            with pytest.raises(asyncio.CancelledError):
                await order.service.hard_delete_case(order.id)
        else:
            assert await order.delete() == WILL_FINISH

    assert await order.left(order.id) == KEPT and await order.marked()
    # The mark outlasts the lease store: a write is refused, and a read says so.
    await order.redis.flushall()
    url = f"/api/v1/cases/{order.id}"
    refused = await order.client.put(url, json={"title": "Renamed"})
    assert refused.status_code == 409
    assert refused.headers["x-error-code"] == "CASE_DELETE_IN_PROGRESS"
    assert (await order.client.get(url)).json()["deleting"] is True

    assert await order.run() == Pass(finished=1)
    assert await order.left(order.id) == GONE and order.store.held == {}


@pytest.mark.parametrize(
    "fault",
    [None, "records", "no records", "lease store", "in use", "other delete", "store"],
)
async def test_a_retry_on_a_marked_case_answers_that_it_will_be_deleted(
    order, monkeypatch, fault
):
    order.id = await order.case()
    key = (order.enterprise, order.id)

    async def broken(run):
        await _raising()()

    with monkeypatch.context() as patch:
        if fault == "records":
            patch.setattr(order.records, "write", _raising())
        elif fault == "no records":
            patch.setattr(order.service, "deletion_records", None)
        elif fault == "lease store":
            patch.setattr(order.service, "delete_gate", CaseDeleteGate(None))
        elif fault == "store":
            patch.setattr(order.store, "fault", broken)
        lease = await hold_case(order.redis, key) if fault == "in use" else None
        other = None
        if fault == "other delete":
            other = await CaseDeleteGate(order.redis).begin(key)
        assert await order.delete() == (WILL_FINISH if fault else DELETED)
        if lease:
            await lease.release()
        if other:
            await other.end(deleted=False)

    assert len(await order.written()) == 1  # none of its own
    assert await order.run() == (Pass(finished=1) if fault else Pass(nothing=1))
    assert await order.left(order.id) == GONE


async def _ends(order, marked=False):
    """Another delete of the case ends; ``marked``: the case is already."""
    if not marked:
        await order.mark(order.id)
    order.store.held.clear()
    deletion = CaseDeletion(order.id, order.enterprise, None)
    assert await order.repository.delete(order.id, deletion=deletion)


_AFTER_A_REFUSAL = {
    "marked": WILL_FINISH,
    "gone before the refusal": DELETED,
    "gone after the refusal": DELETED,
    "not marked": None,
    "cannot be read": None,
    "marked when loaded, cannot be read": WILL_FINISH,
    "marked when loaded, gone after the refusal": DELETED,
}


@pytest.mark.parametrize(
    "refusal, state",
    [
        (refusal, state)
        for refusal in ("held", "Redis", "record")
        for state in _AFTER_A_REFUSAL
        # A delete of a case marked when loaded writes no ``requested``.
        if not (refusal == "record" and "loaded" in state)
    ],
)
async def test_a_refusal_reads_again_whether_the_case_is_marked(
    order, monkeypatch, refusal, state
):
    """Another delete marks the case, or ends, after this one read it, and this
    one is refused: the other's tombstone, Redis or the record. ``None``: the
    refusal is the answer."""
    answer = _AFTER_A_REFUSAL[state]
    target, name, held = CaseDeleteGate, "begin", None
    refuse = CaseDeleteGate.begin
    if refusal == "held":
        held = await refuse(CaseDeleteGate(order.redis), order.key)
    elif refusal == "record":
        target, name = order.records, "write"
        refuse = _raising(DeletionRecordsError)
    else:
        server = fakeredis.FakeServer()
        server.connected = False
        order.service.delete_gate = CaseDeleteGate(
            fakeredis_aio.FakeRedis(server=server)
        )

    if "loaded" in state:
        await order.mark(order.id)

    async def refused(*args, **kwargs):
        if state == "gone before the refusal":
            await _ends(order)
        elif state in ("marked", "cannot be read"):
            await order.mark(order.id)
        if "cannot be read" in state:
            monkeypatch.setattr(order.repository, "get", _raising())
        try:
            return await refuse(*args, **kwargs)
        finally:
            if "gone after the refusal" in state:
                await _ends(order, marked="loaded" in state)

    monkeypatch.setattr(target, name, refused)
    refusal = IN_PROGRESS if held else UNAVAILABLE
    assert await order.delete() == (answer or refusal)
    assert await order.left(order.id) == (GONE if answer == DELETED else KEPT)
    assert order.store.runs == 0 and await order.written() == []
    if held:
        await held.end(deleted=False)


async def test_a_case_that_goes_while_this_delete_holds_the_gate(order, monkeypatch):
    marks = order.repository.list_marked_case_ids

    async def after_it_went(enterprise_id):
        await _ends(order)
        return await marks(enterprise_id)

    with monkeypatch.context() as patch:
        patch.setattr(order.repository, "list_marked_case_ids", after_it_went)
        assert await order.delete() == DELETED
    assert await order.left(order.id) == GONE
    assert await order.run() == Pass(nothing=1)


async def test_a_case_another_delete_marked_after_it_was_read(order, monkeypatch):
    """That delete stopped between this one's read of the case and its gate."""
    begin = CaseDeleteGate.begin

    async def after_the_other(gate, key):
        await order.mark(order.id)
        return await begin(gate, key)

    monkeypatch.setattr(CaseDeleteGate, "begin", after_the_other)
    assert await order.delete() == DELETED
    assert order.store.runs == 1 and await order.written() == []


def _refused(code: str) -> DBAPIError:
    """As SQLAlchemy's asyncpg dialect raises a refusal."""
    orig = Exception("dbapi")
    orig.__cause__ = Exception(code)
    orig.__cause__.sqlstate = code
    return DBAPIError("COMMIT", {}, orig)


@pytest.fixture
def commit_of(monkeypatch):
    """Makes the COMMIT of ``step`` raise, landed or not, or, with ``first`` false,
    what follows it. The mark runs under the PostgreSQL repository's own
    ``mark_deleting`` on both databases."""
    on_pg = PostgreSQLHybridCaseRepository
    monkeypatch.setattr(SQLiteCaseRepository, "mark_deleting", on_pg.mark_deleting)
    monkeypatch.setattr(SQLiteCaseRepository, "_commit", on_pg._commit, raising=False)

    def fail(patch, step, failure, landed, rollback=None, first=True):
        real = getattr(case_driver_sql, step)

        async def failing_step(session, *args, **kwargs):
            commit, calls = session.commit, []

            async def failing():
                calls.append(1)
                if landed:
                    await commit()
                if first or len(calls) > 1:
                    raise failure

            session.commit = failing
            if rollback:
                session.rollback = rollback
            return await real(session, *args, **kwargs)

        patch.setattr(case_driver_sql, step, failing_step)

    return fail


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(
    "failure, rollback",
    [(TimeoutError(), None), (ConnectionResetError(), _raising())],
    ids=["times out", "connection lost"],
)
async def test_a_mark_whose_commit_is_not_answered(
    order, monkeypatch, commit_of, failure, rollback, landed
):
    with monkeypatch.context() as patch:
        commit_of(patch, "mark_deleting", failure, landed, rollback)
        assert await order.delete() == UNKNOWN

    assert await order.marked() is landed
    assert await order.left(order.id) == KEPT
    if landed:
        assert await order.run() == Pass(finished=1)
    else:
        assert await order.run() == Pass(nothing=1)
        assert await order.left(order.id) == KEPT
        assert await order.delete() == DELETED
    assert await order.left(order.id) == GONE


async def test_a_mark_the_database_refused_is_an_ordinary_failure(
    order, monkeypatch, commit_of
):
    with monkeypatch.context() as patch:
        commit_of(patch, "mark_deleting", _refused("40001"), landed=False)
        assert await order.delete() == FAILED
    assert not await order.marked()


async def test_a_session_that_fails_after_the_mark_landed(
    order, monkeypatch, commit_of
):
    """What closes the session raises, and the delete goes on."""
    failure = ConnectionResetError()
    commit_of(monkeypatch, "mark_deleting", failure, landed=True, first=False)
    assert await order.delete() == DELETED
    assert await order.left(order.id) == GONE


@pytest.mark.parametrize("first", [True, False], ids=["COMMIT", "session exit"])
async def test_a_202_for_a_case_that_is_gone_already(
    order, monkeypatch, commit_of, first
):
    """The row's COMMIT lands, and it or what closes the session raises."""
    with monkeypatch.context() as patch:
        commit_of(patch, "delete_case", TimeoutError(), landed=True, first=first)
        assert await order.delete() == WILL_FINISH

    assert await order.left(order.id) == GONE and order.store.held == {}
    assert await order.run() == Pass(nothing=1)
    assert await order.delete() == DELETED


async def test_a_case_with_more_conversions_than_a_statement_has_parameters_for(
    order,
):
    """PostgreSQL takes 32,767 through asyncpg, SQLite 32,766 by default."""
    from faultmaven.infrastructure.persistence.database import get_db_session

    ids = {
        "enterprise_id": order.enterprise,
        "user_id": order.creators[order.enterprise],
    }
    source = order.world.row("uploaded_files", ids, upload_source="conversion_source")
    await order.world.run(insert(_TABLES["uploaded_files"]).values(source))
    fixed = {"case_id": order.id, "source_type": "case", "scope": "personal"}
    row = order.world.row("conversion_jobs", ids, **fixed)
    jobs = [row | {"id": f"conv_{n:012x}"} for n in range(33_000)]
    await order.world.run(insert(_TABLES["conversion_jobs"]), jobs)

    eraser = RunbookConversionEraser(get_db_session)
    order.service.record_ids = eraser.ids_of_case
    order.service.store_erasers = [eraser]
    assert await order.delete() == DELETED

    (requested,) = await order.written()
    assert requested["ids"] == {
        "conversions": [job["id"] for job in jobs],
        "drafts": [],
        "source_files": [row["source_file_id"]],
    }
    (completed,) = await order.written("completed")
    assert completed["counts"] == {"runbook_conversion": 33_001}
