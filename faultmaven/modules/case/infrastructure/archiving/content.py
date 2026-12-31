"""The canonical bytes of a case's content, and the check for account ids.

The bytes depend only on the rows and the list they are read with
(``content_list.py``, or a manifest's copy of it), never on the models, so an
archive can be compared with the live rows weeks later. The form is in
``docs/architecture/data-and-storage/case-archiving.md``.

No error of this module holds a value of the case or an account id.
"""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, Text, cast, column, select, table, text
from sqlalchemy.ext.asyncio import AsyncConnection

from faultmaven.modules.case.infrastructure.archiving.content_list import ACCOUNT

CONTENT_FORMAT = 1

_COLUMNS = {
    "postgresql": "SELECT attname FROM pg_attribute WHERE attrelid = "
    "to_regclass(CAST(:name AS text)) AND attnum > 0 AND NOT attisdropped",
    "sqlite": "SELECT name FROM pragma_table_info(:name)",
}


class ArchiveContentError(Exception):
    """This attempt cannot write an archive."""


@dataclass(frozen=True)
class CaseContent:
    """The canonical bytes and their SHA-256, or no bytes and what is ``missing``:
    each listed table and ``table.column`` that no longer exists."""

    data: bytes = field(default=b"", repr=False)
    sha256: str = ""
    missing: tuple[str, ...] = ()


async def build_case_content(
    conn: AsyncConnection, case_id: str, enterprise_id: str, listed: dict
) -> CaseContent:
    """The case's content as ``listed`` defines it.

    ``conn`` must give one state for all its reads. On PostgreSQL that is the
    execution option ``isolation_level="REPEATABLE READ"``, set before the
    transaction begins. On SQLite it is an explicit ``BEGIN``, or an earlier
    write: neither SQLAlchemy nor the driver begins one for a ``SELECT``.
    """
    await _require_one_state(conn)
    tables = listed["tables"]
    missing: list[str] = []
    for name, entry in tables.items():
        query = text(_COLUMNS[conn.dialect.name])
        present = set((await conn.execute(query, {"name": name})).scalars())
        needed = {*entry["columns"], entry["reached_by"], "enterprise_id"}
        gone = [f"{name}.{c}" for c in sorted(needed - present)]
        missing += gone if present else [name]
    if missing:
        return CaseContent(missing=tuple(missing))

    written = []
    for name, entry in sorted(tables.items()):
        query = _of_case(tables, name, case_id, enterprise_id, entry["columns"])
        found = (await conn.execute(query)).mappings()
        rows = sorted(_row(name, entry, row) for row in found)
        if name == "cases" and not rows:
            raise ArchiveContentError("the enterprise has no such case")
        written.append(f'"{name}":[{",".join(encoded for _, encoded in rows)}]')
    data = f'{{"format":{CONTENT_FORMAT},"tables":{{{",".join(written)}}}}}'.encode()
    return CaseContent(data, hashlib.sha256(data).hexdigest())


async def refuse_account_ids(
    conn: AsyncConnection, case_id: str, enterprise_id: str, listed: dict, data: bytes
) -> None:
    """Raise when a JSON value or key in ``data`` is exactly an account id known
    to the case. The error names each table, column and path, never the id.

    Only the writing of an archive asks: a rebuild compares bytes. An id inside
    a longer text belongs to the text, and passes.
    """
    known = await _account_ids(conn, case_id, enterprise_id, listed)
    places = {
        place
        for name, rows in _parse(data)["tables"].items()
        for json_column, kind in listed["tables"][name]["columns"].items()
        if kind == "json"
        for row in rows
        for place in _places(row[json_column], f"{name}.{json_column}", known)
    }
    if places:
        raise ArchiveContentError(f"account id in {', '.join(sorted(places))}")


async def _require_one_state(conn: AsyncConnection) -> None:
    if conn.dialect.name == "postgresql":
        level = text("SELECT current_setting('transaction_isolation')")
        one_state = await conn.scalar(level) in ("repeatable read", "serializable")
    else:
        one_state = (await conn.get_raw_connection()).driver_connection.in_transaction
    if not one_state:
        raise ArchiveContentError("the content must be read in one snapshot")


def _of_case(
    tables: dict, name: str, case_id: str, enterprise_id: str, kinds: dict[str, str]
) -> Select:
    """The columns of ``kinds`` in the case's rows of ``name``. Text and JSON are
    read as text, so no driver parses them."""
    by, parent = tables[name]["reached_by"], tables[name].get("parent")
    source = table(name, *map(column, {**kinds, by: "", "enterprise_id": ""}))
    if parent:
        keys = _of_case(tables, parent, case_id, enterprise_id, {by: ""})
        of_case = source.c[by].in_(keys)
    else:
        of_case = source.c[by] == case_id
    read = [
        cast(c, Text).label(c.name) if kinds[c.name] in ("text", "json") else c
        for c in (source.c[name] for name in kinds)
    ]
    return select(*read).where(of_case, source.c.enterprise_id == enterprise_id)


def _row(name: str, entry: dict, row: Any) -> tuple[list, str]:
    """The row's sort key and its canonical form."""
    values, cells = {}, []
    for c, kind in sorted(entry["columns"].items()):
        try:
            value = None if row[c] is None else _KINDS[kind](row[c])
            for path in entry.get("left_out_paths", {}).get(c, ()):
                list(_take(value, _steps(path)))
            cell = _encode(value)
            cell.encode()  # a lone surrogate has no UTF-8
        except (ValueError, ArithmeticError, LookupError, TypeError, RecursionError):
            # ``from None``: the cause's text can hold the value.
            raise ArchiveContentError(f"{name}.{c} has no canonical form") from None
        values[c] = value
        cells.append(f'"{c}":{cell}')
    return [values[c] for c in entry["sort"]], f"{{{','.join(cells)}}}"


def _number(value: Any) -> Decimal:
    """Any number, a float by its shortest spelling."""
    number = Decimal(repr(value) if isinstance(value, float) else value)
    if not number.is_finite():
        raise ValueError("not a finite number")
    return number


def _time(value: datetime | str) -> str:
    """UTC with microseconds. SQLite gives a string; no zone means UTC."""
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    utc = value.astimezone(timezone.utc).replace(tzinfo=None)
    return utc.isoformat(timespec="microseconds") + "Z"


def _tags(value: list | str) -> list:
    """An array on PostgreSQL, comma-separated text on SQLite."""
    return [t for t in value.split(",") if t] if isinstance(value, str) else value


def _parse(value: str | bytes) -> Any:
    """JSON with every number a decimal; NaN and infinity are refused."""
    return json.loads(
        value, parse_float=_number, parse_int=_number, parse_constant=_number
    )


_KINDS = {
    "text": str,
    "integer": _number,
    "float": _number,
    "decimal": _number,
    "boolean": {0: False, 1: True}.__getitem__,
    "time": _time,
    "json": _parse,
    "tags": _tags,
}


def _encode(value: Any) -> str:
    if value is None or isinstance(value, (bool, str)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, Decimal):
        digits = format(value, "f") if value else "0"  # also for a negative zero
        return digits.rstrip("0").rstrip(".") if "." in digits else digits
    if isinstance(value, list):
        return f"[{','.join(map(_encode, value))}]"
    pairs = (f"{_encode(key)}:{_encode(value[key])}" for key in sorted(value))
    return f"{{{','.join(pairs)}}}"


def _steps(path: str) -> list[str]:
    """``a.b[].c`` as ``["a", "b", "[]", "c"]``."""
    return path.replace("[]", ".[]").split(".")


def _take(value: Any, steps: list[str]) -> Iterator[Any]:
    """Remove what is at ``steps`` inside ``value``, giving each thing removed."""
    step, *rest = steps
    if step == "[]":
        for item in value if isinstance(value, list) else ():
            yield from _take(item, rest)
    elif isinstance(value, dict) and step in value:
        if rest:
            yield from _take(value[step], rest)
        else:
            yield value.pop(step)


async def _account_ids(
    conn: AsyncConnection, case_id: str, enterprise_id: str, listed: dict
) -> set[str]:
    """Every account id in the places the list marks as holding one."""
    tables = listed["tables"] | listed["left_out_tables"]
    found: list[Any] = []
    for name, entry in tables.items():
        columns = list(entry.get("accounts", ()))
        columns += [c for c, why in entry.get("left_out", {}).items() if why == ACCOUNT]
        paths = [
            (c, _steps(path))
            for c, reasons in entry.get("left_out_paths", {}).items()
            for path, why in reasons.items()
            if why == ACCOUNT
        ]
        kinds = dict.fromkeys([*columns, *(c for c, _ in paths)], "text")
        if not kinds:
            continue
        query = _of_case(tables, name, case_id, enterprise_id, kinds)
        for row in (await conn.execute(query)).mappings():
            found += [row[c] for c in columns]
            for c, steps in paths:
                found += _take(_parse(row[c] or "null"), steps)
    return {v for v in found if v and isinstance(v, str)} - {*listed["not_accounts"]}


def _places(value: Any, path: str, known: set[str]) -> Iterator[str]:
    """Where ``value`` holds one of ``known``. A key is shown only if it is
    spelled like a field's name: any other can be the case's own data."""
    if isinstance(value, str) and value in known:
        yield path
    elif isinstance(value, list):
        for item in value:
            yield from _places(item, f"{path}[]", known)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in known:
                yield f"{path}.* (a key)"
            shown = key not in known and re.fullmatch("[a-z_]+", key)
            yield from _places(item, f"{path}.{key if shown else '*'}", known)
