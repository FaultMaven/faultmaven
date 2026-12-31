"""The columns and the table that record a case's archiving (revision 030, #3576).

On SQLite, and on PostgreSQL (CI's postgres job) as a role that row security
applies to. That a case being deleted refuses them is walked, with every other
column and table of case rows, by ``test_deletion_mark_triggers.py``.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.case_builders import make_case
from tests.integration.security.conftest import (
    _execute,
    alembic_on,
    database_of_its_own,
)
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401 - world: fixture
    _TABLES,
    PostgreSQLHybridCaseRepository,
    SQLiteCaseRepository,
    world,
)

pytestmark = [pytest.mark.integration]

REVISION = "b2c832d96f73"  # pragma: allowlist secret
PARENT = "c7d41e9a52b8"  # pragma: allowlist secret
_CASES, _ARCHIVES = _TABLES["cases"], _TABLES["case_archives"]
_WHEN = datetime(2026, 12, 1, tzinfo=timezone.utc)

#: Every table, column, index, trigger, function and policy, as the database
#: spells it.
_CATALOG = {
    "sqlite": ("SELECT type, name, sql FROM sqlite_master",),
    "postgresql": (
        "SELECT table_name, ordinal_position, column_name, data_type, is_nullable "
        "FROM information_schema.columns WHERE table_schema = 'public'",
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
        "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal",
        "SELECT pg_get_functiondef(oid) FROM pg_proc "
        "WHERE pronamespace = 'public'::regnamespace AND prokind = 'f'",
        "SELECT tablename, policyname, qual, with_check FROM pg_policies",
    ),
}


async def steps_down_and_up(
    url: str, dialect: str, parent: str, revision: str
) -> tuple[list, list]:
    """Up, down and up again: the parent's entries that the revision replaced, and
    its own, both without the tables SQLite spells out."""
    driver_url = url.replace("sqlite:", "sqlite+aiosqlite:")

    async def catalog() -> set:
        found = set()
        for query in _CATALOG[dialect]:
            rows = await _execute(driver_url, query)
            # A dropped PostgreSQL column keeps its position.
            found |= {str([v for v in r if not isinstance(v, int)]) for r in rows}
        return found

    snapshots = []
    for command in (
        f"upgrade {parent}",
        f"upgrade {revision}",
        f"downgrade {parent}",
        f"upgrade {revision}",
    ):
        result = alembic_on(url, command)
        assert result.returncode == 0, result.stderr[-2000:]
        snapshots.append(await catalog())
    before, after, down, again = snapshots
    assert down == before
    assert again == after
    return tuple(
        [entry for entry in entries if "CREATE TABLE" not in entry]
        for entries in (before - after, after - before)
    )


async def _replaces_one_trigger(url: str, dialect: str) -> None:
    """Every trigger, function and policy stays but the one trigger on ``cases``."""
    replaced, _ = await steps_down_and_up(url, dialect, PARENT, REVISION)
    assert len(replaced) == 1 and "deleting_cases_update" in replaced[0]


async def test_the_revision_steps_down_to_what_it_found(tmp_path):
    await _replaces_one_trigger(f"sqlite:///{tmp_path / 'steps.db'}", "sqlite")


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
    reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
)
async def test_the_revision_steps_down_to_what_it_found_on_postgresql():
    async with database_of_its_own(os.environ["DATABASE_URL"], "fm_030") as url:
        await _replaces_one_trigger(url, "postgresql")


async def test_no_save_of_a_case_writes_the_archive_columns(world):  # noqa: F811
    """A created case has both NULL, and a save leaves what the row holds."""
    on_pg = world.engine.dialect.name == "postgresql"
    repository_class = PostgreSQLHybridCaseRepository if on_pg else SQLiteCaseRepository
    case = make_case(
        user_id=world.other["user_id"], enterprise_id=world.other["enterprise_id"]
    )
    of_case = _CASES.c.case_id == case.case_id
    stored = select(_CASES.c.archived_at, _CASES.c.archive_undone_at).where(of_case)
    async with async_sessionmaker(world.engine, expire_on_commit=False)() as db:
        repository = repository_class(db)
        await repository.save(case)
        assert (await db.execute(stored)).one() == (None, None)
        loaded = await repository.get(case.case_id)
        await db.commit()
        # Marked after the load, so that this save is not refused. As SQL:
        # ``update(_CASES)`` would stamp ``updated_at`` too.
        await world.run(
            "UPDATE cases SET archived_at = :at, archive_undone_at = :at "
            "WHERE case_id = :c",
            {"at": _WHEN, "c": case.case_id},
        )

        loaded.title = "Renamed"
        await repository.save(loaded)
        await db.commit()
        assert (await repository.get(case.case_id)).title == "Renamed"
        row = (await db.execute(stored)).one()
    assert [str(value)[:19] for value in row] == ["2026-12-01 00:00:00"] * 2


async def test_an_archive_row_goes_with_its_case(world):  # noqa: F811
    async def cases_with_a_row() -> set:
        async with world.engine.connect() as conn:
            return set((await conn.execute(select(_ARCHIVES.c.case_id))).scalars())

    marked, other = world.marked["case_id"], world.other["case_id"]
    assert await cases_with_a_row() == {marked, other}
    await world.run("DELETE FROM cases WHERE case_id = :c", {"c": marked})
    assert await cases_with_a_row() == {other}


@pytest.mark.security
@pytest.mark.parametrize(
    "world",
    [
        pytest.param(
            "postgresql",
            marks=[
                pytest.mark.postgres,
                pytest.mark.skipif(
                    not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
                    reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
                ),
            ],
        )
    ],
    indirect=True,
)
async def test_an_enterprise_reaches_no_other_ones_archives(world):  # noqa: F811
    """Neither read, changed, removed nor planted, beside its own, which are."""
    theirs = {"enterprise_id": f"ent_{uuid4().hex[:8]}"}
    try:
        for name in ("enterprises", "users", "cases", "case_archives"):
            row = world.row(name, theirs)
            await world.owner.run(insert(_TABLES[name]).values(row))

        async def touched(ids: dict) -> list[int]:
            counts = []
            for statement in (
                "SELECT archive_id FROM case_archives WHERE archive_id = :a",
                "UPDATE case_archives SET trimmed_at = now() WHERE archive_id = :a",
                "DELETE FROM case_archives WHERE archive_id = :a",
            ):
                async with world.engine.begin() as conn:
                    result = await conn.execute(
                        text(statement), {"a": ids["archive_id"]}
                    )
                    counts.append(result.rowcount)
            return counts

        assert await touched(theirs) == [0, 0, 0]
        assert await touched(world.other) == [1, 1, 1]

        planted = world.row("case_archives", dict(theirs), archive_id="planted")
        with pytest.raises(DBAPIError, match="row-level security"):
            await world.run(insert(_ARCHIVES).values(planted))
        own = world.row("case_archives", dict(world.other), archive_id=uuid4().hex)
        await world.run(insert(_ARCHIVES).values(own))
    finally:
        for name in ("cases", "users", "enterprises"):
            await world.owner.run(
                f"DELETE FROM {name} WHERE enterprise_id = :e",  # noqa: S608
                {"e": theirs["enterprise_id"]},
            )
