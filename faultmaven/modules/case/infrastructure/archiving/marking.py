"""The rows that archiving a case reads and writes (#3576), in a session bound to
the case's enterprise. Plain SQL for both databases, like ``case_driver_sql.py``: an
ORM update would write ``updated_at``. A time comes back as the driver gives it."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from sqlalchemy import String, bindparam, text

from faultmaven.infrastructure.persistence.models import UserAuditLogModel
from faultmaven.models.interfaces_user import AuditCategory, AuditEventType
from faultmaven.modules.case.infrastructure.archiving.archive import Archive
from faultmaven.modules.case.infrastructure.archiving.emptied_row import IS_EMPTIED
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
_CLEAR_THE_MARK = """
    UPDATE cases
    SET archived_at = NULL, archive_undone_at = :now, version = version + 1
    WHERE case_id = :case_id AND archived_at IS NOT NULL
"""
_RECORD = """
    INSERT INTO case_archives
    (archive_id, enterprise_id, case_id, manifest_hash, written_at)
    SELECT :archive_id, enterprise_id, case_id, :manifest_hash, :written_at
    FROM cases WHERE case_id = :case_id AND enterprise_id = :enterprise_id
    AND archived_at IS NOT NULL AND deleting_since IS NULL
"""
_WITH_ARCHIVES = f"""
    SELECT c.case_id, c.version, c.archived_at, ({IS_EMPTIED}) AS emptied,
        a.archive_id, a.written_at, a.trimmed_at, a.cleared_at, a.checked_at
    FROM cases c JOIN enterprises e ON e.enterprise_id = c.enterprise_id
    LEFT JOIN case_archives a ON a.case_id = c.case_id
    WHERE c.enterprise_id = :enterprise_id AND c.deleting_since IS NULL
    AND e.deleted_at IS NULL AND e.deleting_since IS NULL AND
"""
_CHECKED = """
    UPDATE case_archives SET checked_at = :now
    WHERE archive_id = :archive_id AND manifest_hash = :manifest_hash
    AND (trimmed_at IS NOT NULL) = :trimmed
"""
_TRIMMED = """
    UPDATE case_archives SET trimmed_at = :now
    WHERE archive_id = :archive_id AND manifest_hash = :manifest_hash
    AND case_id = :case_id AND trimmed_at IS NULL
"""
_CLEARED = """
    UPDATE case_archives SET cleared_at = :now
    WHERE case_id = :case_id AND trimmed_at IS NOT NULL
"""


class FinishedCase(NamedTuple):
    """A case that has ended, of an open enterprise, neither archived nor marked as
    being deleted, and the times that say when it is due."""

    case_id: str
    version: int
    ended_at: Any
    undone_at: Any
    user_turns: Tuple[Any, ...]


class CaseArchives(NamedTuple):
    """A case of an open enterprise that is not marked as being deleted, when it was
    marked as archived, and what the rows of its archives say: a live case has some
    once its archiving was undone. ``last_written`` is when the newest was. A case
    without its content is ``trimmed`` also when no row says so: ``unrecorded``."""

    version: int
    marked: Optional[datetime]
    archive_ids: Set[str]
    trimmed: bool
    last_written: Optional[datetime]
    unrecorded: bool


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


async def marked_cases(session: Any, enterprise_id: str) -> List[Tuple[Any, ...]]:
    """The fields of a ``MarkedCase`` for each marked case."""
    query = f"{_WITH_ARCHIVES} c.archived_at IS NOT NULL"
    query += " ORDER BY a.written_at, a.archive_id"
    rows = await _run(session, query, enterprise_id=enterprise_id)
    newest = {row.case_id: row for row in rows}  # a case's last row stays
    return [
        (bool(r.checked_at), _utc(since), id, enterprise_id)
        + tuple(at and _utc(at) for at in (r.written_at, r.trimmed_at, r.cleared_at))
        for id, r in newest.items()
        if (since := r.checked_at or r.written_at or r.archived_at)
    ]


async def case_archives(
    session: Any, enterprise_id: str, case_id: str
) -> Optional[CaseArchives]:
    """The case, if it is such a one."""
    query = f"{_WITH_ARCHIVES} c.case_id = :case_id"
    given = {"enterprise_id": enterprise_id, "case_id": case_id}
    rows = (await _run(session, query, **given)).all()
    if not rows:
        return None
    ids = {row.archive_id for row in rows if row.archive_id}
    recorded, emptied = any(row.trimmed_at for row in rows), bool(rows[0].emptied)
    marked = _utc(rows[0].archived_at) if rows[0].archived_at else None
    written = max((_utc(r.written_at) for r in rows if r.written_at), default=None)
    trims = {"trimmed": recorded or emptied, "unrecorded": emptied and not recorded}
    return CaseArchives(rows[0].version, marked, ids, last_written=written, **trims)


async def lock_case(session: Any, case_id: str) -> bool:
    """Keep every other writer off the case until the transaction ends. It has to be
    the first statement: then what is read next is what the last writer left. False
    when there is no such case, and nothing is locked."""
    query = "SELECT 1 FROM cases WHERE case_id = :case_id"
    if session.get_bind().dialect.name == "postgresql":
        query += " FOR UPDATE"
    else:  # SQLite has one writer for the whole database.
        await _run(session, "BEGIN IMMEDIATE")
    return bool((await _run(session, query, case_id=case_id)).scalar())


async def mark_archived(session: Any, case: FinishedCase, now: datetime) -> None:
    """Mark the case as archived and raise its version."""
    of_it = {"case_id": case.case_id, "version": case.version}
    await _write_one(session, _MARK, now=now, **of_it)


async def clear_mark(
    session: Any, case: Tuple[str, str], marked: datetime, actor: str, now: datetime
) -> None:
    """Make the case a live case again, and write who did it. No archive is changed."""
    enterprise_id, case_id = case
    await _write_one(session, _CLEAR_THE_MARK, case_id=case_id, now=now)
    details = {"tool": "fm-undo-case-archiving", "archived_at": str(marked)}
    audit = UserAuditLogModel(
        user_id=None,  # nobody is authenticated: ``actor`` is what the host says
        enterprise_id=enterprise_id,
        event_type=AuditEventType.CASE_ARCHIVING_UNDONE.value,
        event_category=AuditCategory.ADMINISTRATION.value,
        resource_type="case",
        resource_id=case_id,
        details=json.dumps(details | {"actor": actor}),
        created_at=now,
    )
    session.add(audit)
    await session.flush()  # so that only the commit is left


async def was_undone(session: Any, case_id: str, at: datetime) -> bool:
    """Whether the undo of that time was committed. Raises when the case is gone."""
    query = "SELECT archived_at, archive_undone_at FROM cases WHERE case_id = :case_id"
    marked, undone = (await _run(session, query, case_id=case_id)).one()
    return not marked and bool(undone) and _utc(undone) == at


async def record_archive(session: Any, archive: Archive, now: datetime) -> None:
    """Insert the row of an archive of a marked case. From then on it is the one that
    counts: ``written_at`` is ``now``, or just after the newest that the case has."""
    query = "SELECT written_at FROM case_archives WHERE case_id = :case_id"
    rows = await _run(session, query, case_id=archive.case_id)
    for written_at in rows.scalars():
        now = max(now, _utc(written_at) + timedelta(microseconds=1))
    await _write_one(session, _RECORD, **vars(archive) | {"written_at": now})


async def record_check(
    session: Any, archive: Archive, trimmed: bool, now: datetime
) -> bool:
    """Write when the archive was found good, unless its row is gone or was trimmed."""
    of_it = {"archive_id": archive.archive_id, "manifest_hash": archive.manifest_hash}
    result = await _run(session, _CHECKED, now=now, trimmed=trimmed, **of_it)
    return bool(result.rowcount)


async def record_trim(session: Any, archive: Archive, now: datetime) -> None:
    """Write that the case was trimmed, on the row of the archive that was read."""
    given = {"archive_id": archive.archive_id, "manifest_hash": archive.manifest_hash}
    await _write_one(session, _TRIMMED, now=now, case_id=archive.case_id, **given)


async def record_clearing(session: Any, case_id: str, now: datetime) -> None:
    """Write when the other stores were cleared of a trimmed case."""
    await _write_one(session, _CLEARED, now=now, case_id=case_id)


async def is_recorded(session: Any, archive_id: str, *, trimmed: bool = False) -> bool:
    """Whether the archive has a row, or one that says ``trimmed``."""
    query = "SELECT 1 FROM case_archives WHERE archive_id = :archive_id"
    query += " AND trimmed_at IS NOT NULL" * trimmed
    return bool((await _run(session, query, archive_id=archive_id)).scalar())


async def answer(session: Any) -> None:
    """Have the database answer something that needs no row."""
    await _run(session, "SELECT 1")


def _utc(value: Any) -> datetime:
    return parse_utc_timestamp(str(value)).astimezone(timezone.utc)


async def _run(session: Any, query: str, **given: Any) -> Any:
    """``bindparams`` gives each value its type, so a time carries its zone."""
    return await session.execute(text(query).bindparams(**given))


async def _write_one(session: Any, query: str, **given: Any) -> None:
    result = await _run(session, query, **given)
    if result.rowcount != 1:
        raise RuntimeError(f"wrote {result.rowcount} rows, not one")
