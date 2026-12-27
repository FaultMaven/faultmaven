"""A pass finishes every marked case delete that stopped, and nothing else (#3566).

The case service and its repository on SQLite, and on PostgreSQL (CI's postgres
job) as a role row security applies to, each with the records in the table and
in the object store (the loopback bucket of ``test_deletion_records.py``).
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis.aioredis as fakeredis_aio
import pytest
from sqlalchemy import insert, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.config.settings import reset_settings
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.exceptions import ServiceException
from faultmaven.infrastructure.concurrency.inflight import CaseDeleteGate, hold_case
from faultmaven.infrastructure.deletion_records.database import DatabaseDeletionRecords
from faultmaven.infrastructure.redis_client import (
    RedisClientFactory,
    get_fakeredis_client,
)
from faultmaven.infrastructure.tasks.finish_deletes import Pass, finish_deletes
from faultmaven.modules.case.contracts import CaseDeletion
from faultmaven.modules.case.domain.services import case_service
from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
    SessionlessCaseRepository,
)
from faultmaven.utils.exception_name import exception_log_name
from tests.case_builders import make_case
from tests.integration.security.conftest import _execute
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.integration.test_deletion_records import (  # noqa: F401 - bucket, db: fixtures
    _REQUIRES_BOTO3,
    _object_store,
    _record,
    bucket,
    db,
)

pytestmark = [pytest.mark.integration]


class _Eraser:
    """One store: the cases it cleared, and the ones it cannot clear."""

    store_name = "uploads"

    def __init__(self):
        self.cleared, self.broken = [], set()

    async def erase_case(self, case_id, enterprise_id):
        if case_id in self.broken:
            raise ConnectionError(f"s3://secret-host/{case_id}")
        self.cleared.append(case_id)
        return 2


class _Deployment:
    """Two enterprises on one database, and the service over it."""

    def __init__(self, db, records):  # noqa: F811
        self.db, self.records = db, records
        self.world = _World(create_async_engine(make_url(db.owner)))
        self.enterprises = [db.enterprise, f"ent_{uuid4().hex[:8]}"]
        self.creators, self.eraser = {}, _Eraser()
        self.redis = fakeredis_aio.FakeRedis()
        self.repository = SessionlessCaseRepository()
        self.service = case_service.CaseService(
            self.repository,
            store_erasers=[self.eraser],
            delete_gate=CaseDeleteGate(self.redis),
            deletion_records=records,
        )

    async def case(self, enterprise=None, marked=True, records=("requested",)):
        """A stored case with a team share, and the records of its delete."""
        enterprise = enterprise or self.enterprises[0]
        before = get_current_enterprise_id()
        set_current_enterprise_id(enterprise)
        case = make_case(user_id=self.creators[enterprise], enterprise_id=enterprise)
        await self.repository.save(case)
        for state in records:
            await self.records.write(_record(enterprise, case.case_id, state=state))
        set_current_enterprise_id(before)
        await self.rows(
            "INSERT INTO resource_shares (share_id, resource_type, resource_id, "
            "scope_type, scope_id, enterprise_id) VALUES (:c, 'case', :c, 'team', "
            "'t1', :e)",
            c=case.case_id,
            e=enterprise,
        )
        if marked:
            await self.mark(case.case_id)
        return case.case_id

    async def mark(self, case_id):
        now = datetime.now(timezone.utc)
        mark = "UPDATE cases SET deleting_since = :now WHERE case_id = :c"
        await self.world.run(mark, {"now": now, "c": case_id})

    async def upload_and_conversion(self, files, case_id):
        """Give the case a stored upload and a runbook conversion."""
        enterprise = self.enterprises[0]
        stored = await files.store_file(
            b"evidence", "a.log", enterprise, case_id, "text/plain"
        )
        ids = {"enterprise_id": enterprise, "user_id": self.creators[enterprise]}
        for name, fixed in (
            ("uploaded_files", {"upload_source": "conversion_source"}),
            (
                "conversion_jobs",
                {"case_id": case_id, "source_type": "case", "scope": "personal"},
            ),
        ):
            row = self.world.row(name, ids, **fixed)
            await self.world.run(insert(_TABLES[name]).values(row))
        return stored["storage_key"]

    async def rows(self, statement, **params):
        return await _execute(self.db.owner, statement, params=params)

    async def left(self, case_id):
        """How many of the case's row, its share and its audit row there are."""
        query = (
            "SELECT (SELECT count(*) FROM cases WHERE case_id = :c), "
            "(SELECT count(*) FROM resource_shares WHERE resource_id = :c), "
            "(SELECT count(*) FROM user_audit_log WHERE resource_id = :c)"
        )
        return tuple((await self.rows(query, c=case_id))[0])

    async def run(self):
        return await finish_deletes(self.records, {"case": self.service})


KEPT, GONE = (1, 1, 0), (0, 0, 1)


@pytest.fixture(params=["table", pytest.param("object", marks=_REQUIRES_BOTO3)])
async def here(request, db, bucket):  # noqa: F811
    table = request.param == "table"
    records = DatabaseDeletionRecords() if table else _object_store(bucket)
    here = _Deployment(db, records)
    here.table = table
    for enterprise in here.enterprises:
        ids = {"enterprise_id": enterprise}
        for name in ("enterprises", "users"):
            row = here.world.row(name, ids)
            await here.world.run(insert(_TABLES[name]).values(row))
        here.creators[enterprise] = ids["user_id"]

    async def bodies():
        """Every record stored in the first enterprise."""
        if table:
            query = "SELECT ids FROM deletion_records WHERE enterprise_id = :e"
            stored = [b for (b,) in await here.rows(query, e=db.enterprise)]
        else:
            stored = list(bucket.objects.values())
        return [json.loads(b) if isinstance(b, str) else b for b in stored]

    async def completed():
        """The ``completed`` records stored, as ``(case, counts)``."""
        return [
            (b["subject"]["id"], b["counts"])
            for b in await bodies()
            if b["state"] == "completed"
        ]

    here.bodies, here.completed = bodies, completed
    yield here
    for enterprise in here.enterprises:
        written = "deletion_records resource_shares user_audit_log conversion_jobs"
        rest = "uploaded_files cases users enterprises"
        for name in (*written.split(), *rest.split()):
            query = f"DELETE FROM {name} WHERE enterprise_id = :e"  # noqa: S608
            await here.rows(query, e=enterprise)
    await here.world.engine.dispose()
    await here.redis.aclose()


@pytest.mark.parametrize("states", [("requested",), ("requested", "completed")])
async def test_a_marked_case_is_gone_after_one_pass(here, states):
    """Also with a ``completed``: the commit after that one had failed."""
    case = await here.case(records=states)

    assert await here.run() == Pass(finished=1)

    assert await here.left(case) == GONE
    audit = "SELECT user_id, details FROM user_audit_log WHERE resource_id = :c"
    ((actor, details),) = await here.rows(audit, c=case)
    assert actor is None
    assert json.loads(details)["cleared"] == {"uploads": 2, "resource_shares": 1}
    assert (case, {"uploads": 2}) in await here.completed()
    assert await here.run() == Pass(nothing=1)
    assert here.eraser.cleared == [case]


async def test_a_case_that_is_not_marked_or_is_gone_is_left_alone(here):
    unmarked = await here.case(marked=False, records=("requested", "completed"))
    await here.records.write(_record(here.enterprises[0], "case_gone"))
    await here.records.write(_record(here.enterprises[0], "doc_1", kind="document"))

    assert await here.run() == Pass(nothing=2)
    # The finisher reads the mark itself: the pass read it earlier.
    for id in (unmarked, "case_gone"):
        outcome = await here.service.finish_delete(id, here.enterprises[0])
        assert outcome == "nothing"
    deletion, step = CaseDeletion("case_gone", here.enterprises[0], None), AsyncMock()
    assert not await here.repository.delete(
        "case_gone", deletion=deletion, before_commit=step
    )
    step.assert_not_awaited()

    assert await here.left(unmarked) == KEPT
    assert here.eraser.cleared == []


async def test_a_case_in_use_is_left_for_the_next_pass(here):
    case = await here.case()
    key = (here.enterprises[0], case)
    lease = await hold_case(here.redis, key)
    assert await here.run() == Pass(later=1)
    await lease.release()
    other_delete = await CaseDeleteGate(here.redis).begin(key)
    assert await here.run() == Pass(later=1)
    assert here.eraser.cleared == [] and await here.left(case) == KEPT

    await other_delete.end(deleted=False)
    assert await here.run() == Pass(finished=1)


async def test_one_failure_does_not_stop_the_others(here, caplog):
    """A store that cannot clear one case, and no Redis for a second pass."""
    broken, *others = [await here.case() for _ in range(3)]
    here.eraser.broken.add(broken)

    assert await here.run() == Pass(finished=2, failed=1)
    assert await here.left(broken) == KEPT
    assert [await here.left(c) for c in others] == [GONE, GONE]
    assert f"case {broken} was not finished: ConnectionError" in caplog.text
    assert "secret-host" not in caplog.text

    here.eraser.broken.clear()
    here.service.delete_gate = CaseDeleteGate(None)
    assert await here.run() == Pass(nothing=2, failed=1)
    here.service.delete_gate = CaseDeleteGate(here.redis)
    assert await here.run() == Pass(finished=1, nothing=2)
    assert await here.left(broken) == GONE


@pytest.mark.parametrize("fault", ["refused", "hangs", "lands, then fails"])
async def test_a_completed_that_is_not_confirmed_keeps_the_row(
    here, monkeypatch, fault
):
    case, write = await here.case(), here.records.write

    async def failing(record, *, session=None):
        if fault == "hangs":
            await asyncio.Event().wait()
        if fault == "lands, then fails":
            await write(record, session=session)
        raise RuntimeError("not confirmed")

    monkeypatch.setattr(here.records, "write", failing)
    if fault == "hangs":
        assert case_service.RECORD_WRITE_SECONDS == 30
        monkeypatch.setattr(case_service, "RECORD_WRITE_SECONDS", 0.05)
    with pytest.raises(Exception) as failure:  # noqa: B017
        await here.service.finish_delete(case, here.enterprises[0])

    named = {"hangs": "DeletionRecordsError"}.get(fault, "RuntimeError")
    # Not DatabaseTimeout, which would blame the database for the store.
    assert exception_log_name(failure.value) == f"RepositoryException <- {named}"
    assert await here.left(case) == KEPT
    landed = fault == "lands, then fails" and not here.table
    assert len(await here.completed()) == landed  # the table's was undone

    monkeypatch.setattr(here.records, "write", write)
    assert await here.run() == Pass(finished=1)
    assert await here.left(case) == GONE


async def test_a_record_of_another_enterprise_finishes_nothing(here):
    first, second = here.enterprises
    case = await here.case(second, records=())
    await here.records.write(_record(first, case))

    assert await here.run() == Pass(nothing=1)
    set_current_enterprise_id(second)  # where the row can be read
    assert await here.service.finish_delete(case, first) == "nothing"
    assert here.eraser.cleared == [] and await here.left(case) == KEPT


@_REQUIRES_BOTO3
@pytest.mark.parametrize("here", ["object"], indirect=True)
async def test_a_pass_covers_every_enterprise_and_ends_in_its_own(here, monkeypatch):
    """Under row security each enterprise's rows are read as that enterprise."""
    first, second = here.enterprises
    a, b = await here.case(first), await here.case(second)
    unread, marks = first, here.repository.list_marked_case_ids

    async def failing_for_one(enterprise_id):
        if enterprise_id == unread:
            raise OSError("the database")
        return await marks(enterprise_id)

    monkeypatch.setattr(here.repository, "list_marked_case_ids", failing_for_one)
    set_current_enterprise_id("ent_elsewhere")
    assert await here.run() == Pass(finished=1, failed=1)
    assert (await here.left(a), await here.left(b)) == (KEPT, GONE)
    unread = None
    assert await here.run() == Pass(finished=1, nothing=1)
    assert await here.left(a) == GONE
    assert get_current_enterprise_id() == "ent_elsewhere"


async def test_more_ids_than_a_statement_has_parameters_for(here):
    """PostgreSQL takes 32,767 through asyncpg, SQLite 32,766 by default."""
    case, enterprise = await here.case(), here.enterprises[0]
    subject = _record(enterprise).subject
    many = [subject.model_copy(update={"id": f"case_{n}"}) for n in range(40_000)]
    listed = [*many, subject.model_copy(update={"id": case})]

    async def list_requested():
        return listed

    records = SimpleNamespace(list_requested=list_requested)
    done = await finish_deletes(records, {"case": here.service})
    assert done == Pass(finished=1, nothing=40_000)


async def test_marked_cases_that_no_longer_load_are_finished(here):
    """An unknown enum value, and JSON cut short, which JSONB would refuse."""
    damaged = ['{"cause_state": "abandoned"}']
    if here.db.kind == "sqlite":
        damaged.append('{"cau')
    cases = [await here.case(marked=False) for _ in damaged]
    mark = "UPDATE cases SET deleting_since = :now, progress = :p WHERE case_id = :c"
    now = datetime.now(timezone.utc)
    for case, progress in zip(cases, damaged):
        await here.world.run(mark, {"now": now, "p": progress, "c": case})
        with pytest.raises(Exception):  # noqa: B017 - what a load of it does
            await here.repository.get(case)

    assert await here.run() == Pass(finished=len(cases))

    assert [await here.left(case) for case in cases] == [GONE] * len(cases)
    assert dict(await here.completed()) == {case: {"uploads": 2} for case in cases}


@pytest.fixture
async def composed(here, reset_container, monkeypatch, tmp_path):
    """Composes the container over ``here``'s database, service checks on; returns
    the case service and one pass over what was composed."""

    async def compose(**environment):
        values = {
            "SKIP_SERVICE_CHECKS": "false",
            "DEPLOYMENT_MODE": "standalone",
            "VECTOR_STORAGE_TYPE": "chromadb",
            "PROTECTION_ENABLED": "false",
            "SANITIZE_PII": "false",
            "CHROMADB_KB_PERSIST_DIR": str(tmp_path / "kb"),
            "CHROMADB_EVIDENCE_PERSIST_DIR": str(tmp_path / "evidence"),
            **environment,
        }
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        reset_settings()
        await reset_container.initialize()
        service = reset_container.get_case_service()
        records = reset_container.get_service("deletion_records")
        return service, lambda: finish_deletes(records, {"case": service})

    return compose


_COMPOSED = pytest.mark.parametrize("here", ["table"], indirect=True)


@_COMPOSED
@pytest.mark.parametrize(
    "named, stores",
    [
        ({"REDIS_HOST": "127.0.0.1", "REDIS_PORT": "{port}"}, "session_pointers"),
        ({"REDIS_URL": "redis://:hunter2@127.0.0.1:{port}"}, "session_pointers"),
        ({"CHROMADB_URL": "http://127.0.0.1:{port}"}, "case_vectors"),
    ],
    ids=["REDIS_HOST", "REDIS_URL", "CHROMADB_URL"],
)
async def test_a_named_server_that_was_down_at_startup_keeps_every_case(
    here, composed, reset_container, named, stores
):
    """Composed for real: a stand-in took the server's place, and is empty. The
    delete that must fail leaves the uploads and the runbook conversions too."""
    marked, users = [await here.case(marked=False) for _ in range(2)]
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    environment = {name: value.format(port=port) for name, value in named.items()}
    service, run = await composed(**environment)
    files = reset_container.get_service("file_storage_service")
    creator = here.creators[here.enterprises[0]]
    keys = {c: await here.upload_and_conversion(files, c) for c in (marked, users)}
    await here.mark(marked)

    assert await run() == Pass(nothing=1, failed=1)
    with pytest.raises(ServiceException) as refused:
        await service.hard_delete_case(users, creator)

    assert await here.left(marked) == await here.left(users) == KEPT
    assert await here.completed() == []
    jobs = "SELECT count(*) FROM conversion_jobs WHERE case_id = :c"
    for case, key in keys.items():
        assert await files.retrieve_file(key) == b"evidence"
        assert await here.rows(jobs, c=case) == [(1,)]
    variable = next(iter(named))
    assert f"Cannot clear {stores} for case {users}" in str(refused.value)
    assert variable in str(refused.value) and "hunter2" not in str(refused.value)


@_COMPOSED
async def test_a_plain_install_on_the_stand_ins_deletes(
    here, composed, monkeypatch, reset_container
):
    """The default ``REDIS_HOST``, which no one set, names no server."""
    marked, users = await here.case(), await here.case(marked=False, records=())
    monkeypatch.delenv("REDIS_HOST", raising=False)
    # Where the failed lookup of the default's name ends.
    stand_in = staticmethod(lambda **_: get_fakeredis_client())
    monkeypatch.setattr(RedisClientFactory, "create_client", stand_in)
    service, run = await composed()
    files = reset_container.get_service("file_storage_service")
    await here.upload_and_conversion(files, users)
    jobs = "SELECT id, source_file_id FROM conversion_jobs WHERE case_id = :c"
    ((job, source),) = await here.rows(jobs, c=users)

    assert await run() == Pass(finished=1)
    outcome = await service.hard_delete_case(users, here.creators[here.enterprises[0]])
    assert outcome == "deleted"
    # As composed, the record names what the delete clears outside the case.
    (ids,) = [
        b["ids"]
        for b in await here.bodies()
        if (b["subject"]["id"], b["state"]) == (users, "requested")
    ]
    assert ids == {"conversions": [job], "drafts": [], "source_files": [source]}
    assert await here.left(marked) == await here.left(users) == GONE
