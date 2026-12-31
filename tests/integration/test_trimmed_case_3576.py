"""What the database refuses for a trimmed case (revision 031, #3576): one with a
row in ``case_archives`` whose ``trimmed_at`` is set.

On SQLite and on PostgreSQL (CI's postgres job), there as a role with the deployed
grants that row security applies to. Nothing in the product trims a case yet, so
:func:`_trim` does here what the job will do, in its order.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from faultmaven.cli.reassign_cases import _apply
from faultmaven.exceptions import (
    CaseArchivedError,
    CaseBeingDeletedError,
    walk_cause_chain,
)
from faultmaven.infrastructure.deletion_records.database import (
    DatabaseDeletionRecords,
)
from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.persistence.db_errors import sqlstate
from faultmaven.infrastructure.persistence.user_repository import (
    SessionlessUserRepository,
)
from faultmaven.modules.agent.jobs import storage_cleanup
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.archiving.emptied_row import (
    emptied_case_row,
)
from tests.integration.security.conftest import database_of_its_own
from tests.integration.test_archived_case_3576 import _in_sql
from tests.integration.test_case_archives_schema_3576 import steps_down_and_up
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401 - world: fixture
    _BY_CASE_ID,
    _JOINS,
    _TABLES,
    _cascades_from,
    world,
)

pytestmark = [pytest.mark.integration]

REVISION = "d63c5593fee4"  # pragma: allowlist secret
PARENT = "b2c832d96f73"  # pragma: allowlist secret
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
_ON_PG = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
        reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
    ),
]
on_postgresql = pytest.mark.parametrize(
    "world", [pytest.param("postgresql", marks=_ON_PG)], indirect=True
)
on_sqlite = pytest.mark.parametrize("world", ["sqlite"], indirect=True)

_SET_TRIMMED = "UPDATE case_archives SET trimmed_at = :now WHERE case_id = :c"
_MESSAGES = "SELECT count(*) FROM case_messages WHERE case_id = :c"


async def _trim(conn, case_id: str) -> None:
    """The trim's one transaction, which the caller commits: lock the case's row,
    delete its rows, empty its own, and last say that it is trimmed. As the design
    page has it, *The trim*, but for the locks on the other rows, the check of the
    case and the comparison."""
    of_case = {"c": case_id}
    if conn.dialect.name == "sqlite":
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        lock = "SELECT 1 FROM cases WHERE case_id = :c FOR UPDATE"
        await conn.execute(text(lock), of_case)
    for name in sorted(_JOINS):
        ((key, parent),) = (
            (c, t)
            for c, t in _cascades_from(_TABLES[name]).items()
            if t in _BY_CASE_ID - {"evidence"}
        )
        of_parent = f"SELECT {key} FROM {parent} WHERE case_id = :c"
        await conn.execute(
            text(f"DELETE FROM {name} WHERE {key} IN ({of_parent})"), of_case
        )
    for name in sorted(_BY_CASE_ID - {"case_archives"}):
        await conn.execute(text(f"DELETE FROM {name} WHERE case_id = :c"), of_case)
    cases = _TABLES["cases"]
    of_row = cases.c.case_id == case_id
    row = (await conn.execute(select(cases).where(of_row))).mappings().one()
    values = emptied_case_row(row) | {"version": cases.c.version + 1}
    await conn.execute(update(cases).where(of_row).values(values))
    await conn.execute(text(_SET_TRIMMED), of_case | {"now": NOW})


async def _trimmed(world, case_id: str) -> None:  # noqa: F811
    async with world.engine.begin() as conn:
        await _trim(conn, case_id)


async def _archived_and_trimmed(world, case_id: str) -> None:  # noqa: F811
    own = {"archive_id": uuid4().hex, "case_id": case_id}
    archive = world.row("case_archives", dict(world.other), **own)
    await world.run(insert(_TABLES["case_archives"]).values(archive))
    await _trimmed(world, case_id)


@pytest.fixture
async def case(world, monkeypatch):  # noqa: F811
    """The ids of a case with a row in every table, not trimmed; and the
    application's sessions on this database."""
    sessions = async_sessionmaker(world.engine, expire_on_commit=False)
    monkeypatch.setattr(database, "_session_factory", sessions)
    ids = {k: world.other[k] for k in ("enterprise_id", "organization_id", "user_id")}
    await world.seed(ids)
    return ids


async def _refused(statement, params=None) -> bool:
    """Whether a caller of ``get_db_session`` is told that the case is archived;
    any failure but that one is raised."""
    try:
        async with database.get_db_session() as db:
            await db.execute(
                text(statement) if isinstance(statement, str) else statement,
                *([params] if params else []),
            )
    except CaseArchivedError:
        return True
    return False


def test_each_table_that_names_a_case_is_decided():
    """A new one with a key that goes with the case gets the insert trigger, or
    fails below; one with another key is decided here."""
    with_a_key = {
        name
        for name, table in _TABLES.items()
        if any(f.column.table.name == "cases" for f in table.foreign_keys)
    }
    assert with_a_key == _BY_CASE_ID | {"conversion_jobs"}


async def test_the_transaction_that_trims_passes_and_then_no_row_is_taken(
    world, case  # noqa: F811
):
    """The same rows were taken before it, by the same role, and a case that is not
    trimmed still takes them."""
    await _trimmed(world, case["case_id"])

    async with world.engine.connect() as conn:
        for name in _BY_CASE_ID - {"case_archives"}:
            left = f"SELECT count(*) FROM {name} WHERE case_id = :c"
            assert (
                await conn.execute(text(left), {"c": case["case_id"]})
            ).scalar() == 0
    taken = [
        name
        for name in sorted(_BY_CASE_ID)
        if not await _refused(insert(_TABLES[name]).values(world.row(name, dict(case))))
    ]
    assert taken == []
    await world.seed({k: case[k] for k in ("enterprise_id", "user_id")})


async def test_only_the_columns_an_archive_holds_are_refused(world, case):  # noqa: F811
    """And the two marks, so a trimmed case cannot be un-archived."""
    held = {*CASE_CONTENT["tables"]["cases"]["columns"]}
    held |= {"archived_at", "archive_undone_at"}

    async def refused() -> set:
        set_to_itself = 'UPDATE cases SET "{0}" = "{0}" WHERE case_id = :c'
        return {
            column.name
            for column in _TABLES["cases"].columns
            if await _refused(set_to_itself.format(column.name), {"c": case["case_id"]})
        }

    assert await refused() == set()
    await _trimmed(world, case["case_id"])
    assert await refused() == held

    for column in _TABLES["case_archives"].columns.keys():
        write = f"UPDATE case_archives SET {column} = {column} WHERE case_id = :c"
        assert not await _refused(write, {"c": case["case_id"]}), column


async def test_a_late_title_is_refused_through_the_repository(
    world, monkeypatch  # noqa: F811
):
    """Past the repository's own check of the mark, as a write that waited is."""
    stored = await _in_sql(world, monkeypatch)
    late = stored.archived
    await stored.repository.save(late)
    await _archived_and_trimmed(world, late.case_id)

    with pytest.raises(CaseArchivedError):
        await stored.repository.update_metadata_fields(late.case_id, title="Renamed")
    assert (await stored.load(late)).title == "Checkout latency"


async def test_what_stays_allowed_works_on_a_trimmed_case(
    world, monkeypatch  # noqa: F811
):
    """Through the code that does each."""
    stored = await _in_sql(world, monkeypatch)
    case, service = stored.archived, stored.service
    service.deletion_records = DatabaseDeletionRecords()
    of_case = {"c": case.case_id}
    await stored.repository.save(case)
    await stored.mark(case)
    await _archived_and_trimmed(world, case.case_id)
    emptied = await stored.load(case)

    async def driven_again() -> None:
        assert (await stored.load(case)).driver_id is None
        await world.run(
            "UPDATE cases SET driver_id = :d WHERE case_id = :c",
            of_case | {"d": stored.driver},
        )

    assert await service.unshare_case_from_team(case.case_id, "t1", stored.creator)
    await driven_again()
    assert 1 == await service.release_drivers_for_deactivation(
        user_id=stored.driver, actor_user_id=None
    )
    await driven_again()
    assert await SessionlessUserRepository().delete(stored.driver)
    assert (await stored.load(case)).driver_id is None
    await _apply(
        enterprise_id=stored.enterprise,
        case_ids=[case.case_id],
        from_user_id=stored.creator,
        to_user_id=world.other["user_id"],
        team_ids=[],
        revoke_team_ids=[],
        actor="tester@host",
    )
    moved = await stored.load(case)
    assert moved.user_id == world.other["user_id"]
    changed = {"user_id", "driver_id", "version", "updated_at"}
    assert moved.model_dump(exclude=changed) == emptied.model_dump(exclude=changed)

    assert (
        await service.replay_delete(case.case_id, stored.enterprise, {}) == "finished"
    )
    assert await stored.load(case) is None
    async with world.engine.connect() as conn:
        rows = "SELECT count(*) FROM case_archives WHERE case_id = :c"
        assert (await conn.execute(text(rows), of_case)).scalar() == 0
    records = "DELETE FROM deletion_records WHERE enterprise_id = :e"
    await world.run(records, {"e": stored.enterprise})


async def test_a_trimmed_case_that_is_being_deleted_answers_as_the_delete(
    world, case  # noqa: F811
):
    await _trimmed(world, case["case_id"])
    mark = "UPDATE cases SET deleting_since = :now WHERE case_id = :c"
    await world.run(mark, {"now": NOW, "c": case["case_id"]})
    message = world.row("case_messages", dict(case))
    for write in (
        insert(_TABLES["case_messages"]).values(message),
        text("UPDATE cases SET title = 'Late'"),
    ):
        with pytest.raises(CaseBeingDeletedError):
            async with database.get_db_session() as db:
                await db.execute(write)


@asynccontextmanager
async def _waits_for(world, conn, writer=None):  # noqa: F811
    """Ends once another connection waits for a lock that ``conn`` holds, or
    ``writer`` failed without waiting."""
    pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar()
    yield
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE :p = ANY(pg_blocking_pids(pid))"
    )
    async with asyncio.timeout(60), world.owner.engine.connect() as look:
        while not (await look.execute(waiting, {"p": pid})).scalar():
            if writer and writer.done():
                break
            await asyncio.sleep(0.01)


def _late_writes(world, case: dict) -> dict:  # noqa: F811
    message = world.row("case_messages", dict(case), message_id=uuid4().hex)
    return {
        "insert": insert(_TABLES["case_messages"]).values(message),
        "title": text("UPDATE cases SET title = 'Late' WHERE case_id = :c").bindparams(
            c=case["case_id"]
        ),
    }


@on_postgresql
@pytest.mark.parametrize("isolation", ["READ COMMITTED", "REPEATABLE READ"])
@pytest.mark.parametrize("waits", [True, False], ids=["waits", "read_before"])
@pytest.mark.parametrize("write", ["insert", "title"])
@pytest.mark.parametrize("updated", [False, True], ids=["unchanged", "updated"])
async def test_a_write_beside_the_trim_leaves_nothing(
    world, case, isolation, waits, write, updated  # noqa: F811
):
    """One that waits for the trim, and one whose transaction read before it and
    writes after it; also where the case's row was updated between that read and
    the trim, as the mark does."""
    has_read, may_write = asyncio.Event(), asyncio.Event()

    async def writer():
        async with database.get_db_session() as db:
            await db.connection(execution_options={"isolation_level": isolation})
            await db.execute(text(_MESSAGES), {"c": case["case_id"]})
            has_read.set()
            await may_write.wait()
            await db.execute(_late_writes(world, case)[write])

    late = asyncio.create_task(writer())
    await has_read.wait()
    if updated:
        mark = "UPDATE cases SET archived_at = :now, version = version + 1"
        await world.run(
            f"{mark} WHERE case_id = :c", {"now": NOW, "c": case["case_id"]}
        )
    async with world.engine.begin() as conn:
        await _trim(conn, case["case_id"])
        if waits:
            async with _waits_for(world, conn, late):
                may_write.set()
    may_write.set()

    with pytest.raises((CaseArchivedError, DBAPIError)) as failure:
        await late
    if isolation == "READ COMMITTED":
        assert failure.type is CaseArchivedError
    else:
        assert "40001" in map(sqlstate, walk_cause_chain(failure.value))
    async with world.engine.connect() as conn:
        of_case = {"c": case["case_id"]}
        assert (await conn.execute(text(_MESSAGES), of_case)).scalar() == 0
        title = "SELECT title FROM cases WHERE case_id = :c"
        assert (await conn.execute(text(title), of_case)).scalar() != "Late"


@on_postgresql
async def test_a_row_committed_before_the_lock_is_seen_by_the_trim(
    world, case  # noqa: F811
):
    async def rows_under_the_lock() -> int:
        async with world.engine.begin() as conn:
            lock = "SELECT 1 FROM cases WHERE case_id = :c FOR UPDATE"
            await conn.execute(text(lock), {"c": case["case_id"]})
            return (
                await conn.execute(text(_MESSAGES), {"c": case["case_id"]})
            ).scalar()

    async with world.engine.begin() as conn:
        await conn.execute(_late_writes(world, case)["insert"])
        async with _waits_for(world, conn):
            trim = asyncio.create_task(rows_under_the_lock())
    assert await trim == 2


@on_sqlite
@pytest.mark.parametrize("write", ["insert", "title"])
async def test_a_write_that_waited_for_the_trim_is_refused_on_sqlite(
    world, case, write  # noqa: F811
):
    late = _late_writes(world, case)[write]
    async with world.engine.connect() as conn, world.engine.connect() as other:
        await _trim(conn, case["case_id"])
        # On a connection of its own: the refused attempt leaves a cursor, and freeing
        # it while the same connection waits would stop the loop.
        async with world.engine.connect() as first:
            await first.exec_driver_sql("PRAGMA busy_timeout = 0")
            with pytest.raises(DBAPIError, match="database is locked"):
                await first.execute(late)
            await first.invalidate()
        await other.exec_driver_sql("PRAGMA busy_timeout = 60000")
        waiting = asyncio.create_task(other.execute(late))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        await conn.commit()
        with pytest.raises(DBAPIError) as refusal:
            await waiting
    assert isinstance(refusal.value.orig, sqlite3.IntegrityError)
    assert str(refusal.value.orig) == "case_trimmed"


async def test_the_cleanup_reads_which_cases_are_archived(
    world, case, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(storage_cleanup, "_IDS_PER_STATEMENT", 1)
    asked = {case["case_id"], world.other["case_id"], f"case_{uuid4().hex[:8]}"}
    assert await storage_cleanup.load_archived_case_ids(asked) == set()
    mark = "UPDATE cases SET archived_at = :now WHERE case_id = :c"
    await world.run(mark, {"now": NOW, "c": case["case_id"]})
    assert await storage_cleanup.load_archived_case_ids(asked) == {case["case_id"]}


async def _adds_its_own_triggers(url: str, dialect: str) -> None:
    replaced, added = await steps_down_and_up(url, dialect, PARENT, REVISION)
    again = [entry for entry in replaced if "deleting_case_archives_update" in entry]
    assert replaced == again and len(again) == 1
    triggers = [entry for entry in added if "CREATE TRIGGER trimmed_" in entry]
    assert len(triggers) == len(_BY_CASE_ID) + 1


async def test_the_revision_steps_down_to_what_it_found(tmp_path):
    await _adds_its_own_triggers(f"sqlite:///{tmp_path / 'steps.db'}", "sqlite")


@pytest.mark.postgres
@_ON_PG[1]
async def test_the_revision_steps_down_to_what_it_found_on_postgresql():
    async with database_of_its_own(os.environ["DATABASE_URL"], "fm_031") as url:
        await _adds_its_own_triggers(url, "postgresql")
