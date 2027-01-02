"""The steps of the one transaction that removes the live data of an archived case
(#3576), at ``READ COMMITTED`` and without a savepoint. ``CaseArchiver`` begins it,
calls them in this order and ends it.
``docs/architecture/data-and-storage/case-archiving.md``, *The trim*.
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import Select, delete, select, text, update

from faultmaven.exceptions import walk_cause_chain
from faultmaven.infrastructure.persistence.db_errors import sqlstate
from faultmaven.infrastructure.persistence.models import CaseModel
from faultmaven.modules.case.infrastructure.archiving import marking
from faultmaven.modules.case.infrastructure.archiving.archive import (
    _LOCK_WAIT_MS,
    CONTENT,
    Archive,
    archive_that_counts,
)
from faultmaven.modules.case.infrastructure.archiving.content import (
    _of_case,
    build_case_content,
)
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.archiving.emptied_row import (
    emptied_case_row,
)
from faultmaven.utils.datetime import parse_utc_timestamp

#: The tables whose rows go with the case and are in no archive.
WITHOUT_A_COPY = ("llm_turn_spend", "turn_receipts")

_HELD = CASE_CONTENT["tables"]
_ENTRIES = _HELD | {n: CASE_CONTENT["left_out_tables"][n] for n in WITHOUT_A_COPY}

#: Every table that the trim deletes from, each after those that its rows name.
TRIMMED_TABLES = tuple(
    table.name
    for table in CaseModel.metadata.sorted_tables
    if table.name in _ENTRIES and table.name != "cases"
)

#: ``lock_not_available`` and ``deadlock_detected``.
_BUSY = {"55P03", "40P01"}


async def archive_to_trim(
    session: Any, case: Tuple[str, str], written_by: datetime
) -> Optional[Archive]:
    """The archive that counts of a case that can be trimmed: marked, not trimmed, not
    being deleted, of an open enterprise, and with that archive written by then."""
    found = await marking.case_archives(session, *case)
    if not found or not found.marked or found.trimmed:
        return None
    archive = await archive_that_counts(session, *case)
    if archive is None:
        return None
    written_at = parse_utc_timestamp(str(archive.written_at)).astimezone(timezone.utc)
    return archive if written_at <= written_by else None


async def bound_lock_waits(session: Any) -> None:
    """Give up a lock that is not had soon. The bound is divided among the tables: a
    delete that waits for this one is then not ended by PostgreSQL as a deadlock."""
    if session.get_bind().dialect.name == "postgresql":
        each = _LOCK_WAIT_MS // (len(TRIMMED_TABLES) + 1)
        await session.execute(text(f"SET LOCAL lock_timeout = {each}"))


def was_busy(error: BaseException) -> bool:
    """Whether a lock was not had in time, or the wait for it was a deadlock."""
    return any(sqlstate(cause) in _BUSY for cause in walk_cause_chain(error))


async def lock_rows(session: Any, case_id: str) -> Dict[str, int]:
    """Lock every row of the case, whose own is locked, and count them by table. The
    parents come first: from then on no row that names one can be added."""
    locked = {"cases": 1}
    for name in TRIMMED_TABLES:
        rows = await session.execute(_rows_of(name, case_id).with_for_update())
        locked[name] = len(rows.all())
    return locked


async def difference(
    session: Any, archive: Archive, manifest: Dict[str, Any], locked: Dict[str, int]
) -> str:
    """How the case, whose rows are ``locked``, differs from its archive, or ""."""
    listed = manifest["content_list"]
    if listed["tables"].keys() != _HELD.keys():
        return "it was written with another list of tables"
    content = await build_case_content(
        await session.connection(),
        archive.case_id,
        archive.enterprise_id,
        listed,
        every_row_is_locked=True,
    )
    if content.missing:
        return f"not in the database: {', '.join(content.missing)}"
    if content.sha256 != manifest["objects"][CONTENT]["sha256"]:
        return "the case's content differs from it"
    built = {
        name: len(rows) for name, rows in json.loads(content.data)["tables"].items()
    }
    _require_same(built, {name: locked[name] for name in _HELD})
    return ""


async def remove_rows(
    session: Any, archive: Archive, locked: Dict[str, int], now: datetime
) -> None:
    """Delete the case's rows, each table by itself, empty its own row, and last write
    that the case is trimmed. From then on the database refuses it new content."""
    deleted = {"cases": 1}
    for name in reversed(TRIMMED_TABLES):
        query = _rows_of(name, archive.case_id)
        (table,) = query.get_final_froms()
        done = await session.execute(delete(table).where(query.whereclause))
        deleted[name] = done.rowcount
    _require_same(deleted, locked)
    cases = CaseModel.__table__
    its_own = cases.c.case_id == archive.case_id
    read = select(cases.c.current_turn, cases.c.metadata, cases.c.progress)
    row = (await session.execute(read.where(its_own))).mappings().one()
    values = emptied_case_row(row) | {"version": cases.c.version + 1}
    await session.execute(update(cases).where(its_own).values(values))
    await marking.record_trim(session, archive, now)


def _rows_of(name: str, case_id: str) -> Select:
    return _of_case(_ENTRIES, name, case_id, {_ENTRIES[name]["reached_by"]: ""})


def _require_same(rows: Dict[str, int], locked: Dict[str, int]) -> None:
    """A row that came, went or is hidden would be one that no archive has."""
    wrong = sorted(name for name in locked if rows.get(name) != locked[name])
    if wrong:
        raise RuntimeError(f"not the rows that were locked: {', '.join(wrong)}")
