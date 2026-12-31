"""When a finished case is archived (``docs/architecture/data-and-storage/
case-archiving.md``, "The mark"). The notice a reader sees and the job that
archives both take the date from :func:`archive_due_at`."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.utils.datetime import parse_utc_timestamp

ARCHIVE_AFTER = timedelta(days=90)
NOTICE_BEFORE = timedelta(days=14)


def archive_due_at(
    *,
    ended_at: datetime,
    last_user_turn_at: Optional[datetime],
    undone_at: Optional[datetime],
    start: date,
) -> datetime:
    """The earliest time the case can be archived, which can be past: 90 days
    after the latest of its end, its last user turn and an undo of its
    archiving, and never before ``start``, a day that begins at 00:00 UTC. The
    three times carry their zone; a case need not have the last two."""
    quiet_since = max(t for t in (ended_at, last_user_turn_at, undone_at) if t)
    opens = datetime.combine(start, time.min, timezone.utc)
    return max(quiet_since + ARCHIVE_AFTER, opens)


def archive_notice(
    case: Case, *, start: Optional[date], now: datetime
) -> Optional[datetime]:
    """``archive_due_at`` of a loaded case, from 14 days before it on. ``None``
    until then, with no ``start``, and for a case that is not finished, is
    archived or is marked as being deleted."""
    if start is None or not case.is_terminal or case.archived_at or case.deleting_since:
        return None
    turns = [_utc(m["created_at"]) for m in case.messages if m["role"] == "user"]
    due = archive_due_at(
        ended_at=_utc(case.closed_at),
        last_user_turn_at=max(turns, default=None),
        undone_at=_utc(case.archive_undone_at) if case.archive_undone_at else None,
        start=start,
    )
    return due if now >= due - NOTICE_BEFORE else None


def _utc(value: Any) -> datetime:
    """A stored time in UTC. A message's is text, which each database spells its
    own way; one without a zone is UTC."""
    return parse_utc_timestamp(str(value)).astimezone(timezone.utc)
