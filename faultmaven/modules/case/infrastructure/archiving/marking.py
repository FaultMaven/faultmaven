"""The rows that archiving a case reads and writes (#3576), in a session bound to
the case's enterprise. Plain SQL for both databases, like ``case_driver_sql.py``: an
ORM update would write ``updated_at``. A time comes back as the driver gives it."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from sqlalchemy import String, bindparam, text

from faultmaven.modules.case.infrastructure.archiving.archive import Archive
from faultmaven.utils.datetime import parse_utc_timestamp

#: SQLite compares times as texts. Two spellings of one time can differ by a day
#: and, with an offset, by one more, so the list asks for this much too much.
_SPELLINGS = timedelta(days=2)

_FINISHED = """
    SELECT c.case_id, c.version, c.closed_at, c.archive_undone_at
    FROM cases c JOIN enterprises e ON e.enterprise_id = c.enterprise_id
    WHERE c.enterprise_id = :enterprise_id AND c.state IN ('resolved', 'closed')
    AND c.archived_at IS NULL AND c.deleting_since IS NULL
    AND e.deleted_at IS NULL AND e.deleting_since IS NULL AND
"""
_USER_TURNS = """
    SELECT case_id, created_at FROM case_messages
    WHERE role = 'user' AND case_id IN :case_ids
"""
_MARK = """
    UPDATE cases SET archived_at = :now, version = version + 1
    WHERE case_id = :case_id AND version = :version
    AND archived_at IS NULL AND deleting_since IS NULL
"""
_RECORD = """
    INSERT INTO case_archives
    (archive_id, enterprise_id, case_id, manifest_hash, written_at)
    SELECT :archive_id, enterprise_id, case_id, :manifest_hash, :written_at
    FROM cases WHERE case_id = :case_id AND enterprise_id = :enterprise_id
    AND archived_at IS NOT NULL AND deleting_since IS NULL
"""


class FinishedCase(NamedTuple):
    """A case that has ended, of an open enterprise, neither archived nor marked as
    being deleted, and the times that say when it is due."""

    case_id: str
    version: int
    ended_at: Any
    undone_at: Any
    user_turns: Tuple[Any, ...]


async def cases_without_an_end(session: Any, enterprise_id: str) -> List[str]:
    query = f"{_FINISHED} c.closed_at IS NULL ORDER BY c.case_id"
    return list((await _run(session, query, enterprise_id=enterprise_id)).scalars())


async def finished_cases(
    session: Any,
    enterprise_id: str,
    ended_before: datetime,
    after: Optional[FinishedCase],
    limit: int,
) -> List[FinishedCase]:
    """Every case that ended before that time, and some that ended later: a page of
    them from ``after`` on, the one that ended first in front."""
    query = f"{_FINISHED} c.closed_at < :before"
    given = {"before": ended_before + _SPELLINGS, "limit": limit}
    if after:
        query += " AND (c.closed_at, c.case_id) > (:last_end, :last_id)"
        given |= {"last_end": after.ended_at, "last_id": after.case_id}
    query += " ORDER BY c.closed_at, c.case_id LIMIT :limit"
    rows = await _run(session, query, enterprise_id=enterprise_id, **given)
    return await _with_user_turns(session, rows.all())


async def finished_case(
    session: Any, enterprise_id: str, case_id: str
) -> Optional[FinishedCase]:
    """The case, if it is such a one."""
    query = f"{_FINISHED} c.closed_at IS NOT NULL AND c.case_id = :case_id"
    rows = await _run(session, query, enterprise_id=enterprise_id, case_id=case_id)
    return next(iter(await _with_user_turns(session, rows.all())), None)


async def _with_user_turns(session: Any, rows: Any) -> List[FinishedCase]:
    turns: Dict[str, List[Any]] = {row.case_id: [] for row in rows}
    of_these = bindparam("case_ids", list(turns), String, expanding=True)
    found = await session.execute(text(_USER_TURNS).bindparams(of_these))
    for case_id, created_at in found:
        turns[case_id].append(created_at)
    return [FinishedCase(*row, tuple(turns[row.case_id])) for row in rows]


async def lock_case(session: Any, case_id: str) -> None:
    """Keep every other writer off the case until the transaction ends. It has to be
    the first statement: then what is read next is what the last writer left."""
    if session.get_bind().dialect.name == "postgresql":
        query = "SELECT 1 FROM cases WHERE case_id = :case_id FOR UPDATE"
        await _run(session, query, case_id=case_id)
    else:  # SQLite has one writer for the whole database.
        await _run(session, "BEGIN IMMEDIATE")


async def mark_archived(session: Any, case: FinishedCase, now: datetime) -> None:
    """Mark the case as archived and raise its version."""
    of_it = {"case_id": case.case_id, "version": case.version}
    await _write_one(session, _MARK, now=now, **of_it)


async def record_archive(session: Any, archive: Archive, now: datetime) -> None:
    """Insert the row of an archive of a marked case. From then on it is the one that
    counts: ``written_at`` is ``now``, or just after the newest that the case has."""
    query = "SELECT written_at FROM case_archives WHERE case_id = :case_id"
    rows = await _run(session, query, case_id=archive.case_id)
    for written_at in rows.scalars():
        written_at = parse_utc_timestamp(str(written_at)).astimezone(timezone.utc)
        now = max(now, written_at + timedelta(microseconds=1))
    await _write_one(session, _RECORD, **vars(archive) | {"written_at": now})


async def is_recorded(session: Any, archive_id: str) -> bool:
    query = "SELECT 1 FROM case_archives WHERE archive_id = :archive_id"
    return bool((await _run(session, query, archive_id=archive_id)).scalar())


async def answer(session: Any) -> None:
    """Have the database answer something that needs no row."""
    await _run(session, "SELECT 1")


async def _run(session: Any, query: str, **given: Any) -> Any:
    """``bindparams`` gives each value its type, so a time carries its zone."""
    return await session.execute(text(query).bindparams(**given))


async def _write_one(session: Any, query: str, **given: Any) -> None:
    result = await _run(session, query, **given)
    if result.rowcount != 1:
        raise RuntimeError(f"wrote {result.rowcount} rows, not one")
