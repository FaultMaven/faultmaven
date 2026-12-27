"""A marked case or knowledge item takes no write (revision 027, #3566).

On SQLite migrated to head, and on PostgreSQL (CI's postgres job) as a role with
the deployed grants, bound to its enterprise, so the triggers' lookups run under
row security as the application's do. The guarded tables and their columns come
from the models, so a new table with case data, or a new column on one of these,
fails here until a revision creates its triggers.
"""

from __future__ import annotations

import gc
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import Insert, event, insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from faultmaven.cli.backfill_case_outcome import backfill_case_outcome
from faultmaven.cli.reassign_cases import _apply, _swept_case_ids
from faultmaven.exceptions import CaseBeingDeletedError
from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.persistence.db_errors import refused_as
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository.repository import (
    PostgreSQLHybridCaseRepository,
)
from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
    SessionlessCaseRepository,
)
from faultmaven.modules.case.infrastructure.sqlite_case_repository.repository import (
    SQLiteCaseRepository,
)
from tests.case_builders import make_case
from tests.integration.security.conftest import (
    alembic_on,
    create_limited_role,
    drop_limited_role,
    limited_url,
)
from tests.unit.modules.case.test_case_driver_1898 import _Accounts, _Shares, _Teams

pytestmark = [pytest.mark.integration]

_PG = os.environ.get("DATABASE_URL", "").startswith("postgresql")
_TABLES = Base.metadata.tables


def _cascades_from(table) -> dict[str, str]:
    """``{column: parent table}`` for the table's ``ON DELETE CASCADE`` keys."""
    return {
        c.name: f.column.table.name
        for c in table.columns
        for f in c.foreign_keys
        if f.ondelete == "CASCADE"
    }


#: Every table a case's rows are in: by ``case_id``, or by a row of one of those.
_BY_CASE_ID = {
    n for n, t in _TABLES.items() if _cascades_from(t).get("case_id") == "cases"
}
_JOINS = {
    name
    for name, table in _TABLES.items()
    if "case_id" not in table.columns
    and _BY_CASE_ID & set(_cascades_from(table).values())
}
#: The tables whose own rows are marked.
_MARKED = [n for n, t in _TABLES.items() if "deleting_since" in t.columns]
_GUARDED = sorted(_BY_CASE_ID | _JOINS | set(_MARKED))


def _set_null_keys(name: str) -> set[str]:
    return {
        c.name
        for c in _TABLES[name].columns
        if any(f.ondelete == "SET NULL" for f in c.foreign_keys)
    }


#: A value each table's CHECKs admit, where the column's type does not decide it.
_ADMITTED = {
    ("knowledge_items", "scope"): "personal",
    ("knowledge_items", "item_type"): "runbook",
    ("evidence", "source_type"): "engine_inference",
    ("deletion_records", "ids"): "{}",
    ("evidence_needs", "purpose"): "symptom_verification",
    ("causal_nodes", "node_type"): "root",
    ("hypothesis_evidence", "relationship_type"): "supports",
    ("causal_node_evidence", "stance"): "supports",
    ("case_messages", "role"): "user",
    ("reports", "report_type"): "closure_summary",
    ("reports", "generation_status"): "completed",
    ("llm_turn_spend", "billing_subject_kind"): "account",
    ("llm_turn_spend", "billing_subject_id"): "someone",
}


class _World:
    """One enterprise with a user, an organization and two full cases."""

    def __init__(self, engine):
        self.engine = engine
        self.people = {}

    async def run(self, statement, params=None) -> None:
        async with self.engine.begin() as conn:
            try:
                await conn.execute(
                    text(statement) if isinstance(statement, str) else statement,
                    *([params] if params else []),
                )
            except IntegrityError as exc:
                if "FOREIGN KEY constraint failed" in str(exc.orig):  # SQLite's text
                    exc.add_note(await self._facts(conn, statement, params))
                raise

    async def _facts(self, conn, statement, params) -> str:
        """What tells the causes of #3579 apart. The gc and cursor numbers come
        first: the queries below change them."""
        facts = [f"gc.get_count()={gc.get_count()}"]
        try:
            cursors = sum(type(o) is sqlite3.Cursor for o in gc.get_objects())
            facts += [f"live cursors={cursors}", f"threads={threading.active_count()}"]
            facts += [f"SQLite {sqlite3.sqlite_version}", self.engine.pool.status()]
            if isinstance(statement, Insert):
                row = {**statement.compile().params, **(params or {})}
                with closing(sqlite3.connect(self.engine.url.database)) as new:
                    for key in statement.table.foreign_keys:
                        name, parent = key.parent.name, key.column
                        if (value := row.get(name)) is None:
                            continue
                        sql = f"SELECT count(*) FROM {parent.table} WHERE {parent} = ?"  # noqa: S608
                        here = (await conn.exec_driver_sql(sql, (value,))).scalar()
                        (there,) = new.execute(sql, (value,)).fetchone()
                        found = f"{here} parent rows here, {there} on a new connection"
                        facts.append(f"{name}={value!r}: {found}")
            for pragma in ("foreign_keys", "foreign_key_check"):
                rows = await conn.exec_driver_sql(f"PRAGMA {pragma}")
                facts.append(f"{pragma}: {rows.fetchmany(5)}")
        except Exception as error:
            facts.append(f"the other facts could not be collected: {error!r}")
        return "\n".join(facts)

    async def refusal(self, statement, params=None) -> str | None:
        """The mark's refusal, ``None`` when it was not what stopped it."""
        try:
            await self.run(statement, params)
        except DBAPIError as exc:
            for name in ("case_being_deleted", "knowledge_item_being_deleted"):
                if refused_as(exc, name):
                    return name
        return None

    def row(self, name: str, ids: dict, **fixed) -> dict:
        """A row of ``name`` whose keys are filled from ``ids``, by the column
        they reference; its own new primary key is added to ``ids``."""
        values = dict(fixed)
        for c in _TABLES[name].columns:
            if c.name in fixed:
                continue
            target = next(iter(c.foreign_keys), None)
            known = ids.get(target.column.name if target else c.name)
            if known is not None:
                values[c.name] = known
            elif (name, c.name) in _ADMITTED:
                values[c.name] = _ADMITTED[name, c.name]
            elif (
                c.nullable
                or c.server_default is not None
                or c is _TABLES[name].autoincrement_column
            ):
                continue
            else:
                kind = c.type.python_type
                values[c.name] = {
                    str: uuid4().hex[:12],
                    datetime: datetime.now(timezone.utc),
                }.get(kind, 1)
            if c.primary_key and target is None:
                ids[c.name] = values[c.name]
        return values

    async def seed(self, ids: dict) -> None:
        """A knowledge item, and a case with a row in every guarded table."""
        ids["effect"] = uuid4().hex[:12]
        for table in Base.metadata.sorted_tables:
            name = table.name
            if name not in _GUARDED:
                continue
            fixed = {}
            if name == "causal_nodes":
                other = self.row(name, dict(ids), node_id=ids["effect"])
                await self.run(insert(table).values(other))
            if name == "causal_edges":
                fixed = {"effect_node_id": ids["effect"]}
            await self.run(insert(table).values(self.row(name, ids, **fixed)))

    def where(self, name: str, ids: dict) -> str:
        """The rows of ``name`` that ``seed(ids)`` wrote."""
        if name in _MARKED:
            key = _TABLES[name].primary_key.columns.keys()[0]
        else:
            key = "case_id" if name in _BY_CASE_ID else "evidence_id"
        return f"{key} = '{ids[key]}'"


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgresql",
            marks=[
                pytest.mark.postgres,
                pytest.mark.skipif(
                    not _PG, reason="PostgreSQL arm: set DATABASE_URL to a PG instance"
                ),
            ],
        ),
    ]
)
async def world(request, tmp_path):
    enterprise = f"ent_{uuid4().hex[:8]}"
    role = f"fm_mark_{uuid4().hex[:8]}"
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'mark.db'}"
        result = alembic_on(url, "upgrade head")
        assert result.returncode == 0, result.stderr
        owner = create_async_engine(make_url(url).set(drivername="sqlite+aiosqlite"))
        engine = owner

        @event.listens_for(engine.sync_engine, "connect")
        def _fk_on(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

    else:
        url = os.environ["DATABASE_URL"]
        owner = create_async_engine(url)
        await create_limited_role(url, role, "fm_mark_pw")
        engine = create_async_engine(
            limited_url(url, role, "fm_mark_pw"),
            connect_args={"server_settings": {"app.current_enterprise_id": enterprise}},
        )
    world = _World(engine)
    world.owner = _World(owner)
    ids = {"enterprise_id": enterprise}
    try:
        for name in ("enterprises", "organizations", "users"):
            values = world.row(name, ids)
            await world.owner.run(insert(_TABLES[name]).values(values))
        world.marked = dict(ids)
        await world.seed(world.marked)
        for name in _MARKED:
            await world.run(
                f"UPDATE {name} SET deleting_since = :now "  # noqa: S608
                f"WHERE enterprise_id = :e",
                {"now": datetime.now(timezone.utc), "e": enterprise},
            )
        # Every row of a case that is not marked, written beside the marked one.
        world.other = dict(ids)
        await world.seed(world.other)
        yield world
    finally:
        for name in ("conversion_jobs", "cases", "users", "enterprises"):
            await world.owner.run(
                f"DELETE FROM {name} WHERE enterprise_id = :e", {"e": enterprise}
            )
        await engine.dispose()
        if engine is not owner:
            await owner.dispose()
            await drop_limited_role(url, role)


def test_the_guarded_tables_are_the_ones_with_case_data():
    """The metadata walk finds the tables: an empty one would test nothing."""
    assert _MARKED == ["cases", "knowledge_items"]
    assert _JOINS == {
        "causal_node_evidence",
        "evidence_need_fulfillment",
        "hypothesis_evidence",
    }
    assert len(_BY_CASE_ID) == 14


async def test_every_write_to_a_marked_row_is_refused(world):
    """Per table: each column named by an UPDATE, each ``SET NULL`` key set to a
    value, and an INSERT. The same statements reach the unmarked rows."""
    wrong = []
    for name in _GUARDED:
        refusal = (
            f"{'knowledge_item' if name == 'knowledge_items' else 'case'}_being_deleted"
        )
        for column in _TABLES[name].columns:
            for ids, expected in ((world.marked, refusal), (world.other, None)):
                got = await world.refusal(
                    f'UPDATE {name} SET "{column.name}" = "{column.name}" '
                    f"WHERE {world.where(name, ids)}"
                )
                if got != expected:
                    wrong.append((name, column.name, expected, got))
            if column.name in _set_null_keys(name):
                got = await world.refusal(
                    f"UPDATE {name} SET {column.name} = NULL "
                    f"WHERE {world.where(name, world.marked)}"
                )
                if got is not None:
                    wrong.append((name, column.name, "nulled", got))
        if name not in _MARKED:
            row = world.row(name, dict(world.marked))
            got = await world.refusal(insert(_TABLES[name]).values(row))
            if got != refusal:
                wrong.append((name, "INSERT", refusal, got))
    assert wrong == []


async def test_a_row_is_not_moved_into_or_out_of_a_marked_case(world):
    marked, other = world.marked, world.other
    for name in sorted(_BY_CASE_ID | _JOINS):
        key = "case_id"
        if name in _JOINS:
            (key,) = (
                c
                for c, t in _cascades_from(_TABLES[name]).items()
                if t in _BY_CASE_ID - {"evidence"}
            )
        for source, target in ((marked, other), (other, marked)):
            assert await world.refusal(
                f"UPDATE {name} SET {key} = :to WHERE {world.where(name, source)}",
                {"to": target[key]},
            ), name


async def test_a_conversion_does_not_start_from_a_marked_case_or_link_a_marked_item(
    world,
):
    jobs, drafts = _TABLES["conversion_jobs"], _TABLES["conversion_drafts"]
    marked, other = world.marked, world.other
    fixed = {"scope": "personal", "source_type": "case", "live_case_id": None}
    assert (
        await world.refusal(insert(jobs).values(world.row(jobs.name, marked, **fixed)))
        == "case_being_deleted"
    )
    await world.run(insert(jobs).values(world.row(jobs.name, other, **fixed)))

    unlinked = world.row(drafts.name, other, knowledge_item_id=None)
    await world.run(insert(drafts).values(unlinked))
    item = {"item": marked["item_id"]}
    linked = world.row(drafts.name, dict(other), knowledge_item_id=item["item"])
    link = "UPDATE conversion_drafts SET knowledge_item_id = :item"
    for statement, params in ((insert(drafts).values(linked), None), (link, item)):
        refusal = await world.refusal(statement, params)
        assert refusal == "knowledge_item_being_deleted"
    await world.run(link, {"item": other["item_id"]})
    await world.run("UPDATE conversion_drafts SET knowledge_item_id = NULL")


@pytest.mark.parametrize("world", ["sqlite"], indirect=True)
async def test_a_missing_parent_row_is_named_in_the_error(world):
    fixed = {"scope": "personal", "source_type": "case", "source_file_id": "missing"}
    row = world.row("conversion_jobs", world.other, **fixed)
    with pytest.raises(IntegrityError) as refusal:
        await world.run(insert(_TABLES["conversion_jobs"]).values(row))
    (note,) = refusal.value.__notes__
    assert "source_file_id='missing': 0 parent rows here, 0 on a new" in note
    assert f"user_id='{row['user_id']}': 1 parent rows here, 1 on a new" in note


async def test_a_marked_case_blocks_no_other_delete_and_is_deleted_itself(world):
    """Each delete nulls ``SET NULL`` keys on the marked rows."""
    ids = world.marked
    for name, key in (
        ("uploaded_files", "file_id"),
        ("organizations", "organization_id"),
        ("evidence", "evidence_id"),
    ):
        await world.owner.run(f"DELETE FROM {name} WHERE {key} = :id", {"id": ids[key]})
    await world.run("DELETE FROM cases WHERE case_id = :c", {"c": ids["case_id"]})
    await world.run(
        "DELETE FROM knowledge_items WHERE item_id = :i", {"i": ids["item_id"]}
    )


async def test_a_deletion_record_is_never_rewritten(world):
    records = _TABLES["deletion_records"]
    row = world.row(records.name, dict(world.other))
    await world.run(insert(records).values(row))
    with pytest.raises(DBAPIError):
        await world.run("UPDATE deletion_records SET state = 'completed'")
    with pytest.raises(DBAPIError):
        await world.run(insert(records).values(row | {"record_id": "another"}))
    await world.run("DELETE FROM deletion_records")


async def test_a_marked_case_leaves_every_list_and_blocks_no_team_leave(
    world, monkeypatch
):
    """Through the dialect's repository, the service and ``get_db_session``."""
    enterprise = world.other["enterprise_id"]
    people = []
    for _ in range(2):
        user = world.row("users", {"enterprise_id": enterprise})
        await world.owner.run(insert(_TABLES["users"]).values(user))
        people.append(user["user_id"])
    creator, driver = people
    gone, kept = (
        make_case(
            user_id=creator,
            driver_id=driver,
            enterprise_id=enterprise,
            title="Checkout latency",
            source="slack",
        )
        for _ in range(2)
    )
    ids = [gone.case_id, kept.case_id]
    sessions = async_sessionmaker(world.engine, expire_on_commit=False)
    monkeypatch.setattr(database, "_session_factory", sessions)
    on_pg = world.engine.dialect.name == "postgresql"
    repository_class = PostgreSQLHybridCaseRepository if on_pg else SQLiteCaseRepository

    async def operator_rows(db) -> list:
        if not on_pg:
            return []
        page = "SELECT case_id FROM admin_case_metadata_page(NULL, 'slack', 1000, 0)"
        listed = [c for c in (await db.execute(text(page))).scalars() if c in ids]
        count = "SELECT admin_case_metadata_count(NULL, 'slack')"
        return [listed, (await db.execute(text(count))).scalar()]

    async with database.get_db_session() as db:
        repository = repository_class(db)
        for case in (gone, kept):
            await repository.save(case)
        before = await operator_rows(db)
    await world.run(
        "UPDATE cases SET deleting_since = :now WHERE case_id = :c",
        {"now": datetime.now(timezone.utc), "c": gone.case_id},
    )

    assert await _swept_case_ids(enterprise, creator) == {kept.case_id}
    going = await _swept_case_ids(enterprise, creator, deleting=True)
    assert going == {gone.case_id}
    with pytest.raises(CaseBeingDeletedError):
        await _apply(
            enterprise_id=enterprise,
            case_ids=[kept.case_id, gone.case_id],
            from_user_id=creator,
            to_user_id=driver,
            team_ids=[],
            revoke_team_ids=[],
            actor="tester@host",
        )
    assert await _swept_case_ids(enterprise, creator) == {kept.case_id}
    async with database.get_db_session() as db:
        repository = repository_class(db)
        for cases, total in (
            await repository.list(source="slack"),
            await repository.list(user_id=creator),
            await repository.list(
                user_id=driver, shared_case_ids=ids, driven_only=True
            ),
            await repository.search("latency", user_id=creator),
        ):
            assert ([c.case_id for c in cases], total) == ([kept.case_id], 1)
        if on_pg:
            assert sorted(before[0]) == sorted(ids)
            assert await operator_rows(db) == [[kept.case_id], before[1] - 1]
        assert (await repository.get(gone.case_id)).deleting_since is not None

        service = CaseService(
            repository,
            team_service=_Teams({"t1": {creator, driver}}),
            share_repository=_Shares({c: {"t1"} for c in ids}, []),
            account_reader=_Accounts(),
        )
        released = await service.release_drivers_for_team_leave(
            enterprise_id=enterprise, team_id="t1", user_id=driver
        )
        assert released == 1
        assert (await repository.get(kept.case_id)).driver_id is None

    with pytest.raises(CaseBeingDeletedError):
        async with database.get_db_session() as db:
            await repository_class(db).save(gone)


async def test_the_outcome_backfill_passes_over_a_marked_case(
    world, monkeypatch, capsys
):
    """Marked before its load, and between its load and its save, where the
    database refuses the save: neither written, failed nor skipped."""
    enterprise = world.other["enterprise_id"]
    sessions = async_sessionmaker(world.engine, expire_on_commit=False)
    monkeypatch.setattr(database, "_session_factory", sessions)
    before, between, kept = cases = [
        make_case(user_id=world.other["user_id"], enterprise_id=enterprise)
        for _ in range(3)
    ]

    async def mark(case):
        await world.run(
            "UPDATE cases SET deleting_since = :now WHERE case_id = :c",
            {"now": datetime.now(timezone.utc), "c": case.case_id},
        )

    class Repository(SessionlessCaseRepository):
        async def list_all_case_ids(self):
            return [c.case_id for c in cases]

        async def save_progress(self, case):
            if case.case_id == between.case_id:
                await mark(case)
            return await super().save_progress(case)

    repository = Repository()
    for case in cases:
        await repository.save(case)
    await mark(before)

    for dry_run, records in ((True, "would be written: 2"), (False, "written: 1")):
        code = await backfill_case_outcome(
            enterprise_id=None, dry_run=dry_run, repository=repository
        )
        out = capsys.readouterr().out
        assert code == 0, out
        assert f"Records {records} (" in out
        assert "Have one:     0" in out
        assert "Failed" not in out and "Skipped" not in out
    assert {
        c.case_id for c in cases if (await repository.get(c.case_id)).progress.outcome
    } == {kept.case_id}
