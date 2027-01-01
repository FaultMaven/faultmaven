"""``fm-archive-cases`` archives a finished case whole or leaves it as it was (#3576).

One run over real databases: SQLite, and PostgreSQL (CI's postgres job) as a role
that row security applies to. Storage is a directory, the gate is the real one. A
test names a step of the archiving of a case and has something happen before it.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import logging
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import fakeredis.aioredis as fakeredis_aio
import pytest
from sqlalchemy import event, insert, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.util import await_only

from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.exceptions import (
    DatabaseTimeout,
    DatabaseUnavailable,
    RepositoryError,
    ServiceError,
)
from faultmaven.infrastructure.concurrency.inflight import (
    CaseArchiveInProgress,
    CaseDeleteGate,
    hold_case,
    tombstone_key,
)
from faultmaven.infrastructure.persistence.database import get_engine
from faultmaven.infrastructure.persistence.models import EnterpriseModel
from faultmaven.infrastructure.storage.filesystem import FilesystemStorageBackend
from faultmaven.infrastructure.tasks.archive_cases import archive_cases
from faultmaven.modules.case.contracts import MessageRowKind, append_message_row
from faultmaven.modules.case.domain.models.archiving import (
    archive_due_at,
    archive_notice,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.services import case_archiving
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving import archive as archives
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
    Archive,
    ArchiveCheck,
    verify_archive,
)
from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
    SessionlessCaseRepository,
)
from faultmaven.modules.evidence.domain.services.file_storage_service import (
    FileStorageService,
)
from tests.case_builders import make_case
from tests.integration.security.conftest import _execute
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.integration.test_deletion_records import db  # noqa: F401 - a fixture

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 10, 1, 9, 30, 0, 250_000, tzinfo=timezone.utc)
START = date(2026, 9, 1)
DAY, INSTANT = timedelta(days=1), timedelta(microseconds=1)
SECRET = "the vault's passwords.txt"

#: The first statement of each step that is one, or a part of it.
_STATEMENTS = {
    "closed_at IS NOT NULL AND c.case_id": "read",
    "SELECT case_id, created_at FROM case_messages": "user turns",
    "uploaded_files": "content",
    "FOR UPDATE": "lock",
    "BEGIN IMMEDIATE": "lock",
    "ORDER BY a.written_at": "marked",
    "LEFT JOIN case_archives": "case",
    "UPDATE case_archives SET checked_at": "checked",
    "UPDATE cases SET archived_at": "mark",
    "INSERT INTO case_archives": "record",
    "SET archived_at = NULL": "unmark",
    "DELETE FROM case_archives": "unname",
    "INSERT INTO user_audit_log": "audit",
}


#: Set while the archives that no row names are removed.
_REMOVING = contextvars.ContextVar("removing", default=False)


class _Steps(dict):
    """What happens before a step, once: an async function by the step's name. Every
    step that was come to is in ``seen``. The steps of the removal of archives that
    no row names begin with "unnamed"."""

    def __init__(self):
        super().__init__()
        self.seen = []

    async def come(self, name):
        name = f"unnamed {name}" if _REMOVING.get() else name
        self.seen.append(name)
        if happens := self.pop(name, None):
            await happens()

    def statement(self, conn, cursor, statement, *_):
        if statement == "SELECT 1":
            await_only(self.come("answer"))
        for part, name in _STATEMENTS.items():
            if part in statement:
                await_only(self.come(name))
                break


class _Storage(FilesystemStorageBackend):
    """A directory. A key that holds a text of ``broken`` cannot be used, and with
    "list" in it nothing is listed. ``also_lists``: keys that every listing has."""

    def __init__(self, root, steps):
        super().__init__(str(root))
        self.steps, self.broken, self.also_lists = steps, set(), []

    async def _use(self, key, step):
        await self.steps.come(step)
        if any(part in key for part in self.broken):
            raise ConnectionError(f"s3://secret-host/{key}")

    async def store_file(self, key, data, *args, **kwargs):
        await self._use(key, key.rsplit("/", 1)[1])
        return await super().store_file(key, data, *args, **kwargs)

    async def retrieve_file(self, key):
        name = key.rsplit("/", 1)[-1]
        step = f"read {name}" if "/archive/" in key else "upload"
        await self._use(key, step if "/" in key else "ask")
        return await super().retrieve_file(key)

    async def get_file_info(self, key):
        await self._use(key, "size " + key.rsplit("/", 1)[1])
        return await super().get_file_info(key)

    async def list_keys(self, prefix=""):
        await self._use("list", "list")
        return await super().list_keys(prefix) + self.also_lists

    async def delete_file(self, key):
        await self._use(key, "remove")
        return await super().delete_file(key)


class _Redis(fakeredis_aio.FakeRedis):
    steps, down = _Steps(), False

    async def get(self, name):
        await self.steps.come("gate")
        if self.down:
            raise ConnectionError("redis://secret-host")
        return await super().get(name)

    async def set(self, *args, **kwargs):
        if self.down:
            raise ConnectionError("redis://secret-host")
        return await super().set(*args, **kwargs)


class _Here:
    """Two enterprises on one database, storage, and the archiver of the service."""

    def __init__(self, db, root):  # noqa: F811
        self.db, self.steps, self.now = db, _Steps(), NOW
        self.world = _World(create_async_engine(make_url(db.owner)))
        self.enterprises = sorted([db.enterprise, f"ent_{uuid4().hex[:8]}"])
        self.creators = {}
        self.backend = _Storage(root, self.steps)
        self.files = FileStorageService(backend=self.backend)
        self.repository = SessionlessCaseRepository()
        self.redis = _Redis(decode_responses=True)
        self.redis.steps = self.steps
        self.archiver = self.another_job(self.redis)

    def another_job(self, redis):
        service = CaseService(
            self.repository,
            delete_gate=CaseDeleteGate(redis),
            archive_storage=self.files,
        )
        archiver = service.archiver
        archiver.clock = lambda: self.now
        remove = archiver.remove_unnamed_archives

        async def removing(*given):
            token = _REMOVING.set(True)
            try:
                return await remove(*given)
            finally:
                _REMOVING.reset(token)

        archiver.remove_unnamed_archives = removing
        return archiver

    async def rows(self, statement, **params):
        return await _execute(self.db.owner, statement, params=params)

    async def case(self, ended=100 * DAY, *, enterprise=0, turns=(), upload=True):
        """A case that ended so long ago, with an upload, and its id."""
        enterprise = self.enterprises[enterprise]
        ended = self.now - ended
        case = make_case(
            user_id=self.creators[enterprise],
            enterprise_id=enterprise,
            title=SECRET,
            state=CaseState.CLOSED,
            closure_reason="inquiry_only",
            created_at=ended - DAY,
            updated_at=ended,
            last_activity_at=ended,
            closed_at=ended,
        )
        for at in turns:
            row = append_message_row(
                case, MessageRowKind.USER_TURN, SECRET, turn_number=1
            )
            row["created_at"] = at.isoformat()
        set_current_enterprise_id(enterprise)
        await self.repository.save(case)
        set_current_enterprise_id(self.db.enterprise)
        if upload:
            await self.upload(enterprise, case.case_id)
        return case.case_id

    async def upload(self, enterprise, case_id):
        """An upload of the case, and the path it is stored at."""
        ids = {"enterprise_id": enterprise, "case_id": case_id}
        ids["user_id"] = self.creators[enterprise]
        stored = await self.files.store_file(
            b"evidence", SECRET, enterprise, case_id, "text/plain"
        )
        fixed = {"storage_ref": stored["storage_key"], "filename": SECRET}
        fixed["file_id"] = f"file_{uuid4().hex[:12]}"
        row = self.world.row("uploaded_files", ids, **fixed)
        await self.world.run(insert(_TABLES["uploaded_files"]).values(row))
        return self.backend.storage_root / stored["storage_key"]

    async def run(self, start=START, **options):
        limits = {"max_cases": 300, "max_seconds": 1800, "clock": lambda: self.now}
        archiver = options.pop("archiver", self.archiver)
        return await archive_cases(archiver, start, **limits | options)

    async def state(self, case_id):
        """Whether the case is marked, how many rows it has, and the names of the
        objects of its archives. What is marked is archived in full."""
        case = "SELECT archived_at, enterprise_id FROM cases WHERE case_id = :c"
        ((archived_at, enterprise),) = await self.rows(case, c=case_id)
        of_it = "SELECT archive_id, manifest_hash FROM case_archives WHERE case_id = :c"
        recorded = await self.rows(of_it, c=case_id)
        for archive_id, manifest_hash in recorded:
            archive = Archive(archive_id, enterprise, case_id, manifest_hash, NOW)
            found = await verify_archive(self.files, archive)
            assert found == ArchiveCheck({}, {})
        kept = self.backend.storage_root / enterprise / case_id / "archive"
        objects = sorted(p.name for p in kept.rglob("*") if p.is_file())
        return bool(archived_at), len(recorded), objects

    async def held(self, case_id, enterprise=0):
        key = tombstone_key((self.enterprises[enterprise], case_id))
        return bool(await self.redis.exists(key))


UNTOUCHED = (False, 0, [])
ARCHIVED = (True, 1, sorted([CONTENT, MANIFEST, TEXT]))


@pytest.fixture
async def here(db, tmp_path, monkeypatch):  # noqa: F811
    here = _Here(db, tmp_path / "files")
    for enterprise in here.enterprises:
        ids = {"enterprise_id": enterprise, "user_id": str(uuid4())}
        for name in ("enterprises", "users"):
            row = here.world.row(name, ids)
            await here.world.run(insert(_TABLES[name]).values(row))
        here.creators[enterprise] = ids["user_id"]

    @event.listens_for(Session, "do_orm_execute")
    def no_others(state):  # those of other tests on this database
        of_these = EnterpriseModel.enterprise_id.in_(here.enterprises)
        only = with_loader_criteria(EnterpriseModel, of_these)
        state.statement = state.statement.options(only)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", here.steps.statement)
    commit = engine.dialect.do_commit

    def do_commit(connection):
        last = here.steps.seen[-1:] in (["record"], ["audit"])
        if last:
            await_only(here.steps.come("commit"))
        commit(connection)
        if last:
            await_only(here.steps.come("committed"))

    monkeypatch.setattr(engine.dialect, "do_commit", do_commit)
    yield here
    event.remove(Session, "do_orm_execute", no_others)
    for name in "case_archives uploaded_files cases users enterprises".split():
        query = f"DELETE FROM {name} WHERE enterprise_id IN (:a, :b)"  # noqa: S608
        await here.rows(query, **_two(here))
    await here.world.engine.dispose()
    await here.redis.aclose()


def _two(here):
    return dict(zip("ab", here.enterprises, strict=True))


# ---------------------------------------------------------------- one case


async def test_a_due_case_is_marked_with_its_archive_and_nothing_else_changes(here):
    case = await here.case()
    columns = [c.name for c in _TABLES["cases"].columns]
    names = f"SELECT {', '.join(columns)} FROM cases WHERE case_id = :c"  # noqa: S608
    before = dict(zip(columns, (await here.rows(names, c=case))[0], strict=True))

    run = await here.run()

    assert (run.enterprises, run.due, dict(run.ends)) == (2, 1, {"archived": 1})
    assert not run.failed
    assert await here.state(case) == ARCHIVED
    after = dict(zip(columns, (await here.rows(names, c=case))[0], strict=True))
    changed = {name for name in columns if after[name] != before[name]}
    assert changed == {"archived_at", "version"}
    assert after["version"] == before["version"] + 1
    times = "SELECT c.archived_at, a.written_at FROM cases c JOIN case_archives a "
    times += "USING (case_id) WHERE case_id = :c"
    ((marked, written),) = await here.rows(times, c=case)
    assert _time(marked) == _time(written) == NOW
    assert not await here.held(case)
    # It is not due again.
    assert (await here.run()).due == 0


def _time(stored):
    at = datetime.fromisoformat(str(stored))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


#: The steps of the archiving of one case, and the objects of its archive that a
#: run which stops before the step leaves.
STEPS = {
    "unnamed lock": [],
    "unnamed case": [],
    "unnamed list": [],
    "read": [],
    "user turns": [],
    "content": [],
    "upload": [],
    CONTENT: [],
    TEXT: [CONTENT],
    MANIFEST: [CONTENT, TEXT],
    "lock": [CONTENT, TEXT, MANIFEST],
    "gate": [CONTENT, TEXT, MANIFEST],
    "mark": [CONTENT, TEXT, MANIFEST],
    "record": [CONTENT, TEXT, MANIFEST],
    "commit": [CONTENT, TEXT, MANIFEST],
}


async def test_the_steps_are_these(here):
    await here.case()
    here.steps.seen.clear()
    await here.run()
    seen = here.steps.seen
    seen = seen[seen.index("unnamed lock") : seen.index("committed")]
    assert list(dict.fromkeys(seen)) == [*STEPS]


async def test_a_run_stopped_before_a_step_leaves_the_case_whole(here):
    """Stopped as SIGTERM stops it. The next run archives what it left."""
    for step, left in (*STEPS.items(), ("committed", ARCHIVED[2])):
        case = await here.case()

        async def stop():
            run.cancel()
            await asyncio.sleep(0)

        here.steps[step] = stop
        run = asyncio.create_task(here.run())
        with pytest.raises(asyncio.CancelledError):
            await run

        done = step == "committed"
        assert await here.state(case) == (done, int(done), sorted(left)), step
        assert not await here.held(case)

        assert (await here.run()).ends["archived"] == (not done), step
        # What the stopped one wrote is gone: no row named it.
        assert await here.state(case) == ARCHIVED, step


async def _turn(here, case):
    row = {"case_id": case, "user_id": here.creators[here.enterprises[0]]}
    row["enterprise_id"] = here.enterprises[0]
    said = here.world.row("case_messages", row, role="user", created_at=here.now)
    await here.world.run(insert(_TABLES["case_messages"]).values(said))
    await here.rows("UPDATE cases SET version = version + 1 WHERE case_id = :c", c=case)


async def _delete(here, case):
    mark = "UPDATE cases SET deleting_since = :n WHERE case_id = :c"
    await here.rows(mark, n=here.now, c=case)


async def _gone(here, case):
    """A whole delete, which has the gate for itself."""
    await here.redis.delete(tombstone_key((here.enterprises[0], case)))
    for table in ("case_archives", "uploaded_files", "cases"):
        await here.rows(f"DELETE FROM {table} WHERE case_id = :c", c=case)  # noqa: S608


async def _hand_off(here, case):
    move = "UPDATE cases SET driver_id = :d, version = version + 1 WHERE case_id = :c"
    await here.rows(move, d=here.creators[here.enterprises[0]], c=case)


async def _title(here, case):
    """A write that raises no version, by a request that found the gate lapsed."""
    await here.redis.delete(tombstone_key((here.enterprises[0], case)))
    await here.rows("UPDATE cases SET title = 'new' WHERE case_id = :c", c=case)


async def _undo(here, case):
    undo = "UPDATE cases SET archive_undone_at = :n WHERE case_id = :c"
    await here.rows(undo, n=here.now, c=case)


async def _erasure(here, case):
    mark = "UPDATE enterprises SET deleting_since = :n WHERE enterprise_id = :e"
    await here.rows(mark, n=here.now, e=here.enterprises[0])


async def _second_job(here, case):
    other = here.another_job(_Redis(decode_responses=True))
    assert (await _alone(here, case, other)).kind == "archived"


@pytest.mark.parametrize(
    "happens",
    [_turn, _delete, _gone, _hand_off, _title, _undo, _erasure, _second_job],
)
async def test_what_comes_first_is_not_archived_over(here, happens):
    """As if the gate had lapsed: with it held, most of these cannot begin."""
    for step in ("unnamed list", "read", "content", "upload", TEXT, "lock"):
        case = await here.case()

        async def now():
            if (step, happens) == ("unnamed list", _second_job):  # the gate protects
                await here.redis.delete(tombstone_key((here.enterprises[0], case)))
            await happens(here, case)

        here.steps[step] = now
        end = await _alone(here, case)

        if happens is _hand_off and step in ("unnamed list", "read"):
            assert (end.kind, await here.state(case)) == ("archived", ARCHIVED)
            continue
        assert end.kind == "later", step
        if happens is _gone:
            folder = f"{here.enterprises[0]}/{case}/archive"
            kept = (here.backend.storage_root / folder).rglob("*.*")
            assert not list(kept), step
            continue
        left = ARCHIVED if happens is _second_job else UNTOUCHED
        assert await here.state(case) == left, step
        opened = "UPDATE enterprises SET deleting_since = NULL WHERE enterprise_id = :e"
        await here.rows(opened, e=here.enterprises[0])


@pytest.mark.parametrize("step", ["gate", "mark"])
async def test_no_writer_gets_between_the_gate_and_the_mark(here, step):
    """From the lock on, another connection's write waits, and is refused."""
    case = await here.case()
    refused = []

    async def turn():
        engine = create_async_engine(
            here.db.owner,
            connect_args=(
                {"timeout": 0}
                if here.db.kind == "sqlite"
                else {"server_settings": {"lock_timeout": "100"}}
            ),
        )
        try:
            await _World(engine).run(
                f"UPDATE cases SET version = 99 WHERE case_id = '{case}'"  # noqa: S608
            )
        except Exception as error:  # noqa: BLE001
            refused.append(str(error))
        await engine.dispose()

    here.steps[step] = turn
    assert (await here.run()).ends == {"archived": 1}
    assert "lock" in refused[0]
    assert await here.state(case) == ARCHIVED


async def test_a_gate_that_lapsed_leaves_the_case(here):
    """A delete can have begun since, and it does not look for an archive."""
    case = await here.case()

    async def lapse():
        await here.redis.delete(tombstone_key((here.enterprises[0], case)))

    here.steps["gate"] = lapse
    run = await here.run()
    assert (dict(run.ends), run.failed) == ({"later": 1}, False)
    assert await here.state(case) == UNTOUCHED


async def test_a_case_in_use_waits_for_the_next_run(here):
    case = await here.case()
    lease = await hold_case(here.redis, (here.enterprises[0], case))
    run = await here.run()
    await lease.release()
    assert (dict(run.ends), run.failed) == ({"later": 1}, False)
    assert here.steps.seen.count("content") == 0
    assert (await here.run()).ends == {"archived": 1}


# ------------------------------------------------------- when a case is due


def _spelled(at, kind, how):
    """A time as SQLite can hold it: the program's two spellings, and an offset."""
    if at is None or kind != "sqlite":
        return at
    if how == 0:
        return at.isoformat()
    if how == 1:
        return at.strftime("%Y-%m-%d %H:%M:%S.%f")
    return at.astimezone(timezone(timedelta(hours=-11))).isoformat()


async def test_every_case_that_is_due_is_listed_and_no_other(here, monkeypatch):
    """Over a grid of the three times, a few of them to a page."""
    monkeypatch.setattr(case_archiving, "PAGE", 7)
    since = NOW - 90 * DAY
    ends = [since + d for d in (-9 * DAY, -DAY, -INSTANT, 0 * DAY, INSTANT, DAY)]
    later = [None, since - DAY, since, since + INSTANT]
    enterprise, due, rows, said = here.enterprises[0], {}, [], []
    ids = {"enterprise_id": enterprise, "user_id": here.creators[enterprise]}
    for n, (end, turn, undone) in enumerate(itertools.product(ends, later, later)):
        case = f"case_{uuid4().hex[:12]}"
        fixed = {"case_id": case, "state": "resolved"}
        row = here.world.row("cases", dict(ids), description="d", **fixed)
        rows.append((row, _spelled(end, here.db.kind, n % 3), undone, n))
        if turn:
            values = here.world.row(
                "case_messages", {**ids, "case_id": case}, role="user"
            )
            said.append((values, _spelled(turn, here.db.kind, (n + 1) % 3)))
        at = archive_due_at(
            ended_at=end, last_user_turn_at=turn, undone_at=undone, start=START
        )
        if at <= NOW:
            due[case] = at
    async with here.world.engine.begin() as conn:
        for row, end, undone, n in rows:
            await conn.execute(insert(_TABLES["cases"]).values(row))
            await conn.exec_driver_sql(
                *_set(here, "cases", "closed_at", end, "case_id", row["case_id"])
            )
            undone = _spelled(undone, here.db.kind, (n + 2) % 3)
            column = "archive_undone_at"
            await conn.exec_driver_sql(
                *_set(here, "cases", column, undone, "case_id", row["case_id"])
            )
        for row, at in said:
            await conn.execute(insert(_TABLES["case_messages"]).values(row))
            key = ("message_id", row["message_id"])
            await conn.exec_driver_sql(
                *_set(here, "case_messages", "created_at", at, *key)
            )
    set_current_enterprise_id(enterprise)

    listed = [
        c async for c in here.archiver.due_cases(enterprise, now=NOW, start=START)
    ]

    assert dict(listed) == due and len(listed) == len(due)
    assert 0 < len(due) < len(rows)


def _set(here, table, column, value, key, id):
    marks = ("?", "?") if here.db.kind == "sqlite" else ("$1", "$2")
    query = f"UPDATE {table} SET {column} = {marks[0]} WHERE {key} = {marks[1]}"
    return query, (value, id)


async def test_the_job_and_the_notice_give_the_same_date(here):
    turns = [NOW - 95 * DAY + timedelta(microseconds=600_001), NOW - 97 * DAY]
    case = await here.case(turns=turns)
    set_current_enterprise_id(here.enterprises[0])
    for undone in (None, NOW - 92 * DAY):
        if undone:
            undo = "UPDATE cases SET archive_undone_at = :n WHERE case_id = :c"
            await here.rows(undo, n=undone, c=case)
        loaded = await here.repository.get(case)
        shown = archive_notice(loaded, start=START, now=NOW)
        listed = here.archiver.due_cases(here.enterprises[0], now=NOW, start=START)
        assert [c async for c in listed] == [(case, shown)]
        assert shown == (undone or turns[0]) + 90 * DAY


async def test_a_clock_set_back_marks_nothing_and_keeps_the_order_of_archives(here):
    case = await here.case(ended=90 * DAY)
    listed_at, here.now = here.now, here.now - INSTANT
    run = await here.run(clock=lambda: listed_at)
    assert dict(run.ends) == {"later": 1}
    assert await here.state(case) == UNTOUCHED

    # An archive from before an undo, that a clock ahead of this one wrote.
    here.now, ahead = listed_at, listed_at + DAY
    ids = {"enterprise_id": here.enterprises[0], "case_id": case}
    old = here.world.row("case_archives", ids, written_at=ahead)
    await here.world.run(insert(_TABLES["case_archives"]).values(old))
    assert (await here.run()).ends == {"archived": 1}
    times = "SELECT written_at FROM case_archives WHERE case_id = :c ORDER BY 1"
    written = [_time(at) for (at,) in await here.rows(times, c=case)]
    assert written == [ahead, ahead + INSTANT]


# ------------------------------------------------------------------ one run


async def test_without_a_start_or_before_it_nothing_is_touched(here):
    case, _ = await here.case(), await here.case(ended=80 * DAY)
    here.redis.down = True  # no gate is taken
    for start in (None, NOW.date() + DAY):
        run = await here.run(start)
        assert (run.counting, run.due, dict(run.ends)) == (True, 1, {})
        assert not run.failed
    assert await here.state(case) == UNTOUCHED
    await here.rows("UPDATE cases SET closed_at = NULL WHERE case_id = :c", c=case)
    run = await here.run(None)
    assert run.failed and run.wrong == {case: "finished, but without an end time"}


async def test_a_refused_case_neither_uses_the_limit_nor_holds_up_the_next(
    here, monkeypatch
):
    """Every day: the refused ones ended first, and are tried first."""
    lost, large = await here.case(120 * DAY), await here.case(110 * DAY, upload=False)
    path = await here.upload(here.enterprises[0], lost)
    path.unlink()
    text = archives.readable_text
    monkeypatch.setattr(
        archives,
        "readable_text",
        lambda data: "x" * 10**8 if large.encode() in data else text(data),
    )
    file_id = "SELECT file_id FROM uploaded_files WHERE storage_ref LIKE :p"
    ((file_id,),) = await here.rows(file_id, p=f"%{path.name}")
    for day in range(2):
        good = [await here.case((105 - n) * DAY, upload=False) for n in range(3)]
        run = await here.run(max_cases=2)
        assert dict(run.ends) == {"refused": 2, "archived": 2, "left": 1 + day}
        assert run.wrong == {
            lost: f"refused, uploads that are not in storage: {file_id}",
            large: "refused, its content cannot be archived",
        }
        assert run.failed
        assert await here.state(lost) == await here.state(large) == UNTOUCHED
        assert (await here.state(good[0]))[0] or day
        here.now += DAY

    # An operator can accept the loss, for that case alone.
    run = await here.run(only=lost, accept_missing=True)
    assert (run.due, dict(run.ends), run.failed) == (1, {"archived": 1}, False)


async def test_the_limits_leave_the_rest_and_say_how_old_it_is(here):
    first, second = await here.case(105 * DAY), await here.case(104 * DAY)
    run = await here.run(max_cases=1)
    assert dict(run.ends) == {"archived": 1, "left": 1}
    assert run.oldest_due == NOW - 14 * DAY
    assert not run.failed  # it is late after more than 14 days
    assert (await here.state(first), await here.state(second)) == (ARCHIVED, UNTOUCHED)

    here.now += INSTANT
    seconds = iter([0, 60])  # none is begun once the time is over
    run = await here.run(max_seconds=60, timer=lambda: next(seconds))
    assert (dict(run.ends), run.failed) == ({"left": 1}, True)


async def test_each_enterprise_is_read_bound_and_another_is_first_each_day(here):
    cases = [await here.case(enterprise=n) for n in (0, 1)]
    marked = []
    for _ in range(2):
        set_current_enterprise_id("ent_of_the_caller")
        assert (await here.run(max_cases=1)).ends["archived"] == 1
        assert get_current_enterprise_id() == "ent_of_the_caller"
        marked.append([(await here.state(case))[0] for case in cases])
        for case in cases:
            await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)
            undo = "UPDATE cases SET archived_at = NULL WHERE case_id = :c"
            await here.rows(undo, c=case)
        here.now += DAY
    assert sorted(marked) == [[False, True], [True, False]]

    # One that is closed, or being erased, is passed over.
    for column, enterprise in zip(
        ("deleted_at", "deleting_since"), here.enterprises, strict=True
    ):
        mark = f"UPDATE enterprises SET {column} = :n WHERE enterprise_id = :e"
        await here.rows(mark, n=NOW, e=enterprise)  # noqa: S608
    run = await here.run()
    assert (run.enterprises, run.due, run.failed) == (0, 0, True)


# ----------------------------------------------------------------- failures


async def test_storage_errors_are_their_cases_alone_however_many(here):
    cases = [await here.case((120 - n) * DAY) for n in range(7)]
    here.backend.broken = {cases[n] for n in (0, 1, 3, 4, 5)}

    run = await here.run()

    assert dict(run.ends) == {"failed": 5, "archived": 2}
    assert (run.stopped, run.failed, run.due) == ("", True, 7)
    assert here.steps.seen.count("ask") == 5
    # What it wrote could not be removed either, which is said with the case.
    left = "failed, a storage error; objects of its archive may be left there"
    assert run.wrong == {cases[n]: left for n in (0, 1, 3, 4, 5)}
    for n, case in enumerate(cases):
        assert await here.state(case) == (ARCHIVED if n in (2, 6) else UNTOUCHED)

    # One object that can never be read holds up nothing.
    here.backend.broken = {cases[0] + "/2"}
    run = await here.run()
    assert (dict(run.ends), run.stopped) == ({"failed": 1, "archived": 4}, "")
    assert run.wrong == {cases[0]: "failed, a storage error"}


async def test_a_write_that_failed_half_way_is_removed(here, caplog):
    case = await here.case()
    here.backend.broken = {MANIFEST}

    async def mended():
        here.backend.broken = set()

    here.steps["remove"] = mended
    run = await here.run()
    assert run.wrong == {case: "failed, a storage error"}
    assert await here.state(case) == UNTOUCHED
    assert "may be left" not in caplog.text


async def test_an_upload_is_never_removed_as_an_archives_object(here):
    enterprise = here.enterprises[0]
    path = await here.upload(enterprise, await here.case(upload=False))
    key = str(path.relative_to(here.backend.storage_root))
    with pytest.raises(ServiceError):
        await here.files.delete_archive_object(enterprise, key.split("/")[1], key)
    assert path.exists()


@pytest.mark.parametrize("step", ["set", "gate"])
async def test_redis_down_ends_the_run(here, step):
    cases = [await here.case(), await here.case()]
    here.redis.down = step == "set"

    async def down():
        here.redis.down = True

    here.steps["gate"] = down
    run = await here.run()
    assert (run.stopped, run.failed, run.due) == ("Redis", True, 1)
    assert [await here.state(case) for case in cases] == [UNTOUCHED] * 2


def _refused(text="canceling statement due to statement timeout"):
    return OperationalError("SELECT 1", {}, Exception(f"{text}: {SECRET}"))


@pytest.mark.parametrize(
    "step", ["user turns", "content", "lock", "mark", "record", "commit"]
)
async def test_an_error_of_the_database_at_one_case_is_that_cases(here, step):
    """A statement that it refuses for one very large case, say. ``RepositoryError``
    is a ``ServiceError`` as storage's is, and is not taken for one: storage is not
    asked whether it answers."""
    errors = [_refused(), RepositoryError(SECRET), TimeoutError(), ValueError(SECRET)]
    cases = [await here.case((120 - n) * DAY) for n in range(5)]
    left = iter(errors)

    async def arm():  # as each case is read, and not when this looks at the commit
        here.steps["read"] = arm
        here.steps[step] = fail

    async def fail():
        if error := next(left, None):
            raise error

    here.steps["read"] = arm
    run = await here.run()
    assert (dict(run.ends), run.stopped) == ({"failed": 4, "archived": 1}, "")
    assert run.wrong == dict.fromkeys(cases[:4], "failed, an error, which the log has")
    assert "answer" in here.steps.seen and "ask" not in here.steps.seen
    states = [await here.state(case) for case in cases]
    assert states == [UNTOUCHED] * 4 + [ARCHIVED]


async def _alone(here, case, archiver=None):
    enterprise, archiver = here.enterprises[0], archiver or here.archiver
    set_current_enterprise_id(enterprise)
    return await archiver.archive(case, enterprise, START, accept_missing=False)


def test_a_named_error_of_the_database_is_no_service_error():
    for error in (DatabaseTimeout, DatabaseUnavailable):
        assert not issubclass(error, ServiceError)


@pytest.mark.parametrize("store", ["Redis", "the database"])
async def test_storage_down_too_is_logged_and_not_told_instead(here, caplog, store):
    """The run ends by the store that ended it, and its objects are not forgotten."""
    case, other = await here.case(101 * DAY), await here.case()

    async def down():
        here.backend.broken = {CONTENT, TEXT, MANIFEST}
        if store == "Redis":
            here.redis.down = True
            return
        here.steps["read"] = here.steps["lock"] = here.steps["answer"] = down
        raise _refused("the database is gone")

    here.steps["gate" if store == "Redis" else "mark"] = down
    with caplog.at_level(logging.ERROR):
        run = await here.run()
    here.steps.clear()
    assert (dict(run.ends), run.stopped, run.due, run.failed) == ({}, store, 1, True)
    assert run.wrong == {case: "the run ended at this case"}
    lines = [r for r in caplog.records if r.name == case_archiving.__name__]
    said = [(line.getMessage(), line.exc_info) for line in lines]
    assert said == [(f"Objects of an archive of case {case} may be left", None)]
    assert await here.state(case) == (False, 0, ARCHIVED[2])
    assert await here.state(other) == UNTOUCHED


@pytest.mark.parametrize(
    "step", ["unnamed lock", "read", "content", "lock", "mark", CONTENT]
)
async def test_a_database_that_is_down_ends_the_run_at_that_case(here, step):
    """Before the commit nothing was committed, so the objects are removed first."""
    cases = [await here.case(101 * DAY), await here.case()]

    async def down():
        here.steps["read"] = here.steps["lock"] = here.steps["answer"] = down
        if step == CONTENT:  # storage is down too, and that is not told instead
            here.backend.broken = {cases[0]}
        raise _refused("the database is gone")

    here.steps[step] = down
    run = await here.run()
    assert (dict(run.ends), run.stopped, run.due) == ({}, "the database", 1)
    assert run.wrong == {cases[0]: "the run ended at this case"}
    assert not await here.held(cases[0])
    here.steps.clear()
    assert [await here.state(case) for case in cases] == [UNTOUCHED] * 2


@pytest.mark.parametrize("lost", [False, True])
async def test_a_case_that_another_connection_locks_is_that_cases(here, lost):
    """Locked once its archives without a row are gone. It costs one wait for the
    row, and the run goes on."""
    if here.db.kind == "sqlite":
        pytest.skip("SQLite locks no row")
    cases = [await here.case((120 - n) * DAY) for n in range(4)]
    if lost:
        (await here.upload(here.enterprises[0], cases[0])).unlink()

    def wait_briefly(conn):
        conn.exec_driver_sql("SET LOCAL lock_timeout = '100ms'")

    engine = get_engine().sync_engine
    event.listen(engine, "begin", wait_briefly)
    try:
        async with here.world.engine.connect() as other:
            lock = "SELECT 1 FROM cases WHERE case_id = $1 FOR UPDATE"

            async def locked():
                await other.exec_driver_sql(lock, (cases[0],))

            here.steps["read"] = locked
            here.steps.seen.clear()
            run = await here.run()
            await other.rollback()
    finally:
        event.remove(engine, "begin", wait_briefly)

    kind = "refused" if lost else "failed"
    assert (dict(run.ends), run.stopped) == ({kind: 1, "archived": 3}, "")
    assert run.wrong[cases[0]].startswith(kind)
    assert here.steps.seen.count("lock") == (3 if lost else 4)
    states = [await here.state(case) for case in cases]
    assert states == [UNTOUCHED] + [ARCHIVED] * 3


async def test_a_commit_that_was_not_answered_is_looked_up(here):
    case = await here.case()

    async def lost():
        raise _refused("server closed the connection")

    here.steps["committed"] = lost
    run = await here.run()
    assert (dict(run.ends), run.failed) == ({"archived": 1}, False)
    assert await here.state(case) == ARCHIVED


@pytest.mark.parametrize("landed", [False, True])
async def test_a_commit_that_cannot_be_looked_up_ends_the_run(here, landed, caplog):
    """Nothing is removed: a row may name it. The commit can still land, so the gate
    is not let go. It is no longer renewed either, and so it lapses by itself."""
    case, other = await here.case(101 * DAY), await here.case()
    renewals = []
    begin = here.archiver.gate.begin_archiving

    async def seen(key):
        gate = await begin(key)
        renewals.append(gate._claim.renewal)
        return gate

    here.archiver.gate.begin_archiving = seen

    async def lost():
        async def down():
            raise _refused("the database is gone")

        here.steps["lock"] = down
        raise _refused("server closed the connection")

    here.steps["committed" if landed else "commit"] = lost
    with caplog.at_level(logging.ERROR):
        run = await here.run()
    assert (run.stopped, run.failed, run.due) == ("the database", True, 1)
    assert await here.state(case) == (landed, int(landed), ARCHIVED[2])
    assert await here.state(other) == UNTOUCHED
    assert run.wrong == {case: "the run ended at this case"}
    await asyncio.sleep(0)
    assert [task.cancelled() for task in renewals] == [True]
    with pytest.raises(CaseArchiveInProgress):  # what a content write begins with
        await hold_case(here.redis, (here.enterprises[0], case))
    assert f"Whether case {case} was archived could not be read" in caplog.text


async def test_no_line_holds_a_text_of_the_case(here, caplog):
    cases = [await here.case((120 - n) * DAY) for n in range(3)]
    here.backend.broken = {cases[0]}
    (await here.upload(here.enterprises[0], cases[1])).unlink()

    async def fail():
        raise _refused()

    async def later():
        here.steps["content"] = fail

    here.steps["gate"] = later
    with caplog.at_level(logging.DEBUG, logger="faultmaven"):
        run = await here.run()
    assert run.ends["failed"] and run.ends["refused"]
    ours = [r for r in caplog.records if "archiv" in r.name]
    assert {r.getMessage() for r in ours} >= {
        f"Case {cases[0]} was not archived",
        f"Case {cases[1]} was not archived",
    }
    for text in [r.getMessage() for r in ours] + list(run.wrong.values()):
        assert "secret-host" not in text and "passwords" not in text
