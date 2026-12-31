"""The canonical bytes of a case's content, and the check for account ids (#3576).

On SQLite, and on PostgreSQL (CI's postgres job). ``stored`` holds three small
tables with every kind of column and a list of their own, so its pinned bytes
move only if the form does. ``world`` holds full cases in the real tables, on
PostgreSQL as a role that row security applies to.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.modules.case.infrastructure.archiving.content import (
    ArchiveContentError,
    build_case_content,
    refuse_account_ids,
)
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401 - world: fixture
    _TABLES,
    Base,
    world,
)

pytestmark = [pytest.mark.integration]

_POSTGRES = pytest.param(
    "postgresql",
    marks=[
        pytest.mark.postgres,
        pytest.mark.skipif(
            not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
            reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
        ),
    ],
)
both = pytest.mark.parametrize("stored", ["sqlite", _POSTGRES], indirect=True)
on_postgresql = pytest.mark.parametrize("stored", [_POSTGRES], indirect=True)


@asynccontextmanager
async def snapshot(engine):
    async with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            await conn.exec_driver_sql("BEGIN")
        else:
            await conn.execution_options(isolation_level="REPEATABLE READ")
        yield conn


# ------------------------------------------------------------ the form, pinned

LIST = {
    "tables": {
        "links": {
            "reached_by": "entity_id",
            "parent": "entities",
            "sort": ["n"],
            "columns": {"entity_id": "text", "n": "integer"},
        },
        "cases": {
            "reached_by": "case_id",
            "sort": ["case_id"],
            "columns": {
                "case_id": "text",
                "note": "text",
                "n": "integer",
                "ok": "boolean",
                "ratio": "float",
                "share": "decimal",
                "at": "time",
                "doc": "json",
                "tags": "tags",
            },
            "left_out_paths": {"doc": {"by[].id": "account"}},
        },
        "entities": {
            "reached_by": "case_id",
            "sort": ["kind", "value"],
            "columns": {"kind": "text", "value": "text"},
        },
    }
}
CASE = {
    "case_id": "c1",
    "note": 'é " \\ \t\x7f\u2028',
    "n": "7",
    "ok": "1",
    "ratio": "1.0",
    "share": "0.50",
    "at": "2026-01-02 05:04:05.6+02:00",
    "doc": '{"é": "\\u0001\\n/", "Z": 1.50, "by": [{"n": 1e22, "id": "x"}], "a": null}',
    "tags": ["b", "a"],
}
#: In code point order, which is no language's.
ENTITIES = [("host", "B"), ("host", "_"), ("host", "a"), ("host", "é"), ("ip", "A")]
GOLDEN = (
    '{"format":1,"tables":{"cases":[{"at":"2026-01-02T03:04:05.600000Z",'
    '"case_id":"c1","doc":{"Z":1.5,"a":null,"by":[{"n":10000000000000000000000}],'
    '"é":"\\u0001\\n/"},"n":7,"note":"é \\" \\\\ \\t\x7f\u2028","ok":true,"ratio":1,'
    '"share":0.5,"tags":["b","a"]}],"entities":[{"kind":"host","value":"B"},'
    '{"kind":"host","value":"_"},{"kind":"host","value":"a"},'
    '{"kind":"host","value":"é"},{"kind":"ip","value":"A"}],'
    '"links":[{"entity_id":"hostB","n":2},{"entity_id":"hostB","n":10}]}}'
)
GOLDEN_SHA256 = "0f42c7580a96cd2e5c38c5b8971ec5661f4ce2e9bd877fee4bcc778cbb680722"


class _Stored:
    def __init__(self, conn):
        self.conn = conn
        self.on_postgresql = conn.dialect.name == "postgresql"

    async def add(self, table: str, enterprise_id: str = "e1", **cells) -> None:
        """A row whose values are literals, which each database reads by type."""
        literals = [f"'{enterprise_id}'"]
        for value in cells.values():
            if isinstance(value, list):
                value = ",".join(value)
                value = f"{{{value}}}" if self.on_postgresql else value
            literals.append("NULL" if value is None else f"'{value}'")
        await self.run(
            f"INSERT INTO {table} (enterprise_id, {', '.join(cells)}) "  # noqa: S608
            f"VALUES ({', '.join(literals)})"
        )

    async def run(self, statement: str) -> None:
        await self.conn.exec_driver_sql(statement)

    async def build(self, listed: dict = LIST):
        return await build_case_content(self.conn, "c1", "e1", listed)


@pytest.fixture
async def stored(request):
    on_pg = request.param == "postgresql"
    url = os.environ["DATABASE_URL"] if on_pg else "sqlite+aiosqlite://"
    # No statement cache: a test changes a column's type between two builds.
    args = {"statement_cache_size": 0, "prepared_statement_cache_size": 0}
    engine = create_async_engine(url, connect_args=args if on_pg else {})
    try:
        async with snapshot(engine) as conn:
            it = _Stored(conn)
            doc, tags = ("jsonb", "text[]") if on_pg else ("text", "text")
            for columns in (
                "cases (enterprise_id text, case_id text, note text, n integer, "
                "ok boolean, ratio double precision, share numeric(3,2), "
                f"at timestamptz, doc {doc}, tags {tags})",
                "entities (enterprise_id text, case_id text, entity_id text, "
                "kind text, value text)",
                "links (enterprise_id text, entity_id text, n integer)",
            ):
                await it.run(f"CREATE TEMP TABLE {columns}")
            yield it
    finally:
        await engine.dispose()


async def _refusal(it: _Stored) -> str:
    with pytest.raises(ArchiveContentError) as refused:
        await it.build()
    # Nothing a handler would print beside it, which could hold the value.
    assert refused.value.__suppress_context__ or not refused.value.__context__
    return str(refused.value)


@both
@pytest.mark.parametrize("step", [1, -1])
async def test_the_bytes_are_the_pinned_ones_in_any_row_order(stored, step):
    """Rows of another case and of another enterprise are not in them."""
    await stored.add("cases", **CASE)
    await stored.add("cases", **CASE | {"case_id": "c2"})
    for kind, value in ENTITIES[::step]:
        keys = {"entity_id": kind + value, "kind": kind, "value": value}
        await stored.add("entities", case_id="c1", **keys)
        await stored.add("entities", case_id="c2", **keys | {"entity_id": "other"})
        await stored.add("entities", "e2", case_id="c1", **keys)
    for n in ("10", "2")[::step]:
        await stored.add("links", entity_id="hostB", n=n)
        await stored.add("links", "e2", entity_id="hostB", n=n)
        await stored.add("links", entity_id="other", n=n)

    built = await stored.build()
    assert built.data.decode() == GOLDEN
    assert built.sha256 == GOLDEN_SHA256

    if stored.on_postgresql:
        # A driver that parses JSON itself, as asyncpg can be set to.
        driver = (await stored.conn.get_raw_connection()).driver_connection
        await driver.set_type_codec(
            "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads
        )
        assert await stored.build() == built


@both
async def test_each_value_has_one_form(stored):
    digits = "9" * 400
    numbers = {
        "1e22": "1" + "0" * 22,
        "1.0": "1",
        "0.50": "0.5",
        "-0.0": "0",
        "0e5": "0",
        "-1.250E-7": "-0.000000125",
        digits: digits,
        f"0.{digits}": f"0.{digits}",
    }
    await stored.add("cases", **CASE)

    async def written(column: str, literal: str) -> str:
        await stored.run(f"UPDATE cases SET {column} = {literal}")  # noqa: S608
        (row,) = json.loads(
            (await stored.build()).data, parse_int=str, parse_float=str
        )["tables"]["cases"]
        return row[column]

    for number, form in numbers.items():
        assert await written("doc", f"'[{number}]'") == [form]
    for number, form in {"1e22": numbers["1e22"], "0.1": "0.1", "-0.0": "0"}.items():
        assert await written("ratio", number) == form
    assert await written("share", "0.10") == "0.1"
    assert await written("ok", "'0'") is False
    assert await written("tags", "NULL") is None
    for time in ("2026-01-02T03:04:05.6Z", "2026-01-02 03:04:05.600000"):
        assert await written("at", f"'{time}'") == "2026-01-02T03:04:05.600000Z"


@both
async def test_a_value_with_no_form_fails_and_is_not_named(stored):
    bad = {"ratio": "'NaN'", "share": "'NaN'"}
    if not stored.on_postgresql:
        bad = {"ratio": "9e999", "ok": "2", "at": "'yesterday'"}
        # Not storable as jsonb. ``\\u0000`` is, on SQLite and in a json column.
        for doc in ("[NaN]", "[-Infinity]", '["\\ud800"]', '{"secret":', "[" * 99999):
            await stored.add("cases", **CASE | {"doc": doc})
            assert await _refusal(stored) == "cases.doc has no canonical form"
            await stored.run("DELETE FROM cases")
        await stored.add("cases", **CASE | {"doc": '["\\u0000"]'})
        assert b'"doc":["\\u0000"]' in (await stored.build()).data
        await stored.run("DELETE FROM cases")
    await stored.add("cases", **CASE)
    for column, literal in bad.items():
        await stored.run(f"UPDATE cases SET {column} = {literal}")  # noqa: S608
        assert await _refusal(stored) == f"cases.{column} has no canonical form"
        await stored.run(f"UPDATE cases SET {column} = NULL")  # noqa: S608
    await stored.run("DELETE FROM cases")
    assert await _refusal(stored) == "the enterprise has no such case"


@both
async def test_only_a_listed_table_or_column_that_is_gone_is_a_difference(stored):
    await stored.add("cases", **CASE)
    built = await stored.build()
    await stored.run("ALTER TABLE cases ADD COLUMN later text DEFAULT 'x'")
    await stored.run("CREATE TEMP TABLE later (case_id text)")
    assert await stored.build() == built
    await stored.run("ALTER TABLE cases DROP COLUMN note")
    await stored.run("DROP TABLE links")
    differs = await stored.build()
    assert set(differs.missing) == {"cases.note", "links"}
    assert (differs.data, differs.sha256) == (b"", "")


@on_postgresql
async def test_a_json_column_that_was_text_gives_the_same_bytes(stored):
    await stored.run("ALTER TABLE cases ALTER doc TYPE text")
    await stored.add("cases", **CASE)
    as_text = await stored.build()
    await stored.run("ALTER TABLE cases ALTER doc TYPE jsonb USING doc::jsonb")
    assert await stored.build() == as_text


# ------------------------------------------------------------ the real tables


async def _built(w, ids: dict):
    async with snapshot(w.engine) as conn:
        key = ids["case_id"], ids["enterprise_id"]
        built = await build_case_content(conn, *key, CASE_CONTENT)
        return built, json.loads(built.data)["tables"]


async def _account_places(w) -> list[str]:
    """Where the check finds an account id in the unmarked case."""
    async with snapshot(w.engine) as conn:
        key = w.other["case_id"], w.other["enterprise_id"], CASE_CONTENT
        built = await build_case_content(conn, *key)
        try:
            await refuse_account_ids(conn, *key, built.data)
        except ArchiveContentError as refused:
            return str(refused).removeprefix("account id in ").split(", ")
    return []


async def _set(w, name: str, **values) -> None:
    """Set columns of the unmarked case's rows of ``name``; a dict is JSON."""
    on_pg = w.engine.dialect.name == "postgresql"
    cells = {c: json.dumps(v) if isinstance(v, dict) else v for c, v in values.items()}
    sets = ", ".join(
        f"{c} = CAST(:{c} AS jsonb)" if on_pg and cells[c] is not v else f"{c} = :{c}"
        for c, v in values.items()
    )
    entry = {**CASE_CONTENT["tables"], **CASE_CONTENT["left_out_tables"]}[name]
    key = entry["reached_by"]
    ids = w.other | {"resource_id": w.other["case_id"]}
    await w.run(
        f"UPDATE {name} SET {sets} WHERE {key} = :key",  # noqa: S608
        {**cells, "key": ids[key]},
    )


async def _new_account(w) -> str:
    row = w.row("users", {"enterprise_id": w.other["enterprise_id"]})
    await w.owner.run(insert(_TABLES["users"]).values(row))
    return row["user_id"]


def _at_path(path: str, value: str) -> dict:
    for step in reversed(path.replace("[]", ".[]").split(".")):
        value = [value] if step == "[]" else {step: value, "beside": "kept"}
    return value


def _json_columns() -> list[tuple[str, str]]:
    return [
        (name, column)
        for name, entry in CASE_CONTENT["tables"].items()
        for column, kind in entry["columns"].items()
        if kind == "json"
    ]


async def test_it_refuses_to_read_more_than_one_state(world):  # noqa: F811
    async with world.engine.connect() as conn:
        with pytest.raises(ArchiveContentError, match="one snapshot"):
            await build_case_content(
                conn, world.other["case_id"], world.other["enterprise_id"], CASE_CONTENT
            )


async def test_what_is_left_out_is_not_in_the_bytes(world):  # noqa: F811
    """Every left-out column and path filled, the case's marks last."""
    _, before = await _built(world, world.other)
    assert all(before.values()), "a table without a row would test nothing"
    when = datetime(2001, 2, 3, tzinfo=timezone.utc)
    kinds = {datetime: when, int: 987654321, bool: True}
    values = []
    for name, entry in sorted(
        CASE_CONTENT["tables"].items(), key=lambda table: table[0] == "cases"
    ):
        filled = {}
        for column, reason in entry["left_out"].items():
            if reason != "tenancy":
                kind = _TABLES[name].c[column].type.python_type
                filled[column] = kinds.get(kind) or await _new_account(world)
        for column, paths in entry.get("left_out_paths", {}).items():
            filled[column] = {}
            for path in paths:
                values.append(await _new_account(world))
                filled[column] |= _at_path(path, values[-1])
        values += [v for v in filled.values() if isinstance(v, str)]
        if filled:
            await _set(world, name, **filled)

    built, after = await _built(world, world.other)
    values += [world.other["enterprise_id"], world.other["organization_id"]]
    values += ["2001-02-03", "987654321"]
    assert [v for v in values if v in built.data.decode()] == []
    assert after["cases"][0].pop("metadata") == {
        "beside": "kept",
        "kb_context_origin": {"beside": "kept"},
        "offer_record": {"answers": [{"beside": "kept"}], "beside": "kept"},
    }
    before["cases"][0].pop("metadata")
    assert after == before
    for name, entry in CASE_CONTENT["tables"].items():
        columns = set(entry["columns"]) - ({"metadata"} if name == "cases" else set())
        assert all(set(row) == columns for row in after[name]), name


async def test_an_account_id_in_any_json_column_is_refused(world):  # noqa: F811
    """As a value and as a key, in every column; inside a longer text it passes."""
    account = world.other["user_id"]
    assert await _account_places(world) == []
    for name, column in _json_columns():
        place = f"{name}.{column}"
        for document, places in (
            ({"by": [{"who": account}]}, [f"{place}.by[].who"]),
            (
                {"by": {account: {"n1": account}}},
                [f"{place}.by.* (a key)", f"{place}.by.*.*"],
            ),
            ({"by": f"asked {account} to look"}, []),
        ):
            await _set(world, name, **{column: document})
            assert sorted(await _account_places(world)) == sorted(places)


async def test_the_check_knows_every_account_of_the_case(world):  # noqa: F811
    """One account in each marked place, all of them named in one document."""
    share = world.row(
        "resource_shares",
        dict(world.other),
        resource_type="case",
        resource_id=world.other["case_id"],
        scope_type="team",
    )
    await world.run(insert(_TABLES["resource_shares"]).values(share))
    named = {}
    for name, entry in {
        **CASE_CONTENT["tables"],
        **CASE_CONTENT["left_out_tables"],
    }.items():
        columns = entry.get("accounts", []) + [
            c for c, reason in entry.get("left_out", {}).items() if reason == "account"
        ]
        for column in columns:
            named[f"{name}_{column}"] = await _new_account(world)
            await _set(world, name, **{column: named[f"{name}_{column}"]})
        for column, paths in entry.get("left_out_paths", {}).items():
            documents = {}
            for i, path in enumerate(paths):
                named["path" + "_" * i] = await _new_account(world)
                documents |= _at_path(path, named["path" + "_" * i])
            await _set(world, name, **{column: documents})
    assert len(named) == 17
    await _set(world, "evidence", metadata=named)
    places = {f"evidence.metadata.{key}" for key in named}
    assert set(await _account_places(world)) == places

    # What such a column holds when no account acted is not an account id.
    await _set(world, "case_actions", triggered_by="system")
    await _set(world, "evidence", metadata={"triggered_by": "system"})
    assert await _account_places(world) == []


#: A value of each kind that both databases can hold.
_PORTABLE = {
    "text": "é \u2028 x",
    "integer": 3,
    "boolean": True,
    "float": 0.25,
    "decimal": 0.5,
    "time": datetime(2026, 5, 6, 7, 8, 9, 120000, tzinfo=timezone.utc),
    "json": {"é": [1.5, 10, True, None, "x"], "Z": {}},
    "tags": ["b", "a"],
}


@pytest.mark.parametrize("world", [_POSTGRES], indirect=True)
async def test_the_real_tables_give_equal_bytes_on_both_databases(
    world, tmp_path  # noqa: F811
):
    for name, entry in CASE_CONTENT["tables"].items():
        for column, kind in entry["columns"].items():
            if column in entry["sort"] or _TABLES[name].c[column].foreign_keys:
                continue
            try:
                await _set(world, name, **{column: _PORTABLE[kind]})
            except DBAPIError:
                assert kind == "text", column  # a CHECK admits its words only

    path = tmp_path / "copy.db"
    sqlite = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sqlite)
    for name in CASE_CONTENT["tables"]:
        table = _TABLES[name]
        async with world.engine.connect() as conn:
            rows = [dict(row) for row in (await conn.execute(select(table))).mappings()]
        for row, column in ((r, c) for r in rows for c in r):
            if (name, column) in _json_columns() and name != "reports":
                row[column] = json.dumps(row[column])
        with sqlite.begin() as conn:
            conn.execute(insert(table), rows)
    sqlite.dispose()

    built, _ = await _built(world, world.other)
    world.engine, engine = (
        create_async_engine(f"sqlite+aiosqlite:///{path}"),
        world.engine,
    )
    try:
        assert (await _built(world, world.other))[0].data == built.data
    finally:
        await world.engine.dispose()
        world.engine = engine
