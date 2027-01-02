"""When a finished case is archived (``docs/architecture/data-and-storage/
case-archiving.md``, "The mark"). The notice a reader sees and the job that
archives both take the date from :func:`archive_due_at`."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Literal, NamedTuple, Optional

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.utils.datetime import parse_utc_timestamp

ARCHIVE_AFTER = timedelta(days=90)
NOTICE_BEFORE = timedelta(days=14)
#: How long the live data stays after the archive that counts was written, and for
#: how long after the trim the other stores are cleared again.
TRIM_AFTER = timedelta(days=60)
CLEARED_FOR = timedelta(days=60)

#: Of a check. ``bad``: the case needs a new archive. ``renewed``: it got one.
#: ``damaged``: the case is trimmed, and gets none.
_OfACheck = Literal["good", "bad", "renewed", "damaged"]

#: Of a trim, which can be ``bad`` too. ``trimmable``: it would have been trimmed.
#: ``cleared``: the other stores were cleared of a trimmed case.
_OfATrim = Literal["trimmed", "trimmable", "cleared"]

#: Of an undo. ``undoable``: it would have been undone. ``live``: it is not archived.
_OfAnUndo = Literal["undone", "undoable", "live"]


class ArchivingEnd(NamedTuple):
    """What became of a due case, or of the work on a marked one. ``left``: a limit of
    the run left it. ``later``: something else came first. ``refused``: it cannot be
    archived or trimmed as it is. ``failed``: an error at this case. ``reason`` says
    what is wrong, with ids alone. ``down``: a store that only the clearing needs,
    and that does not answer."""

    kind: Literal[
        "archived", "left", "later", "refused", "failed", _OfACheck, _OfATrim, _OfAnUndo
    ]
    reason: str = ""
    down: str = ""


class MarkedCase(NamedTuple):
    """A marked case in the order of the checks: whether its newest archive was ever
    checked, and when that was. Else ``since`` is when that archive was written or,
    without one, when the case was marked."""

    checked: bool
    since: datetime
    case_id: str
    enterprise_id: str
    #: Of the newest archive: when it was written, the case was trimmed, and the
    #: other stores were last cleared.
    written_at: Optional[datetime] = None
    trimmed_at: Optional[datetime] = None
    cleared_at: Optional[datetime] = None


class ArchivingStopped(Exception):
    """A store that every case needs has failed: no case can be archived now."""

    def __init__(self, store: str) -> None:
        self.store = store
        super().__init__(f"{store} failed")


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


def archive_due_from_rows(
    ended_at: Any, undone_at: Any, user_turns: Iterable[Any], *, start: date
) -> datetime:
    """``archive_due_at`` of times as they are stored: ``user_turns`` has the
    ``created_at`` of every user message."""
    return archive_due_at(
        ended_at=_utc(ended_at),
        last_user_turn_at=max(map(_utc, user_turns), default=None),
        undone_at=_utc(undone_at) if undone_at else None,
        start=start,
    )


def archive_notice(
    case: Case, *, start: Optional[date], now: datetime
) -> Optional[datetime]:
    """``archive_due_at`` of a loaded case, from 14 days before it on. ``None``
    until then, with no ``start``, and for a case that is not finished, is
    archived or is marked as being deleted."""
    if start is None or not case.is_terminal or case.archived_at or case.deleting_since:
        return None
    turns = [m["created_at"] for m in case.messages if m["role"] == "user"]
    due = archive_due_from_rows(
        case.closed_at, case.archive_undone_at, turns, start=start
    )
    return due if now >= due - NOTICE_BEFORE else None


def _utc(value: Any) -> datetime:
    """A stored time in UTC. A message's is text, which each database spells its
    own way; one without a zone is UTC."""
    return parse_utc_timestamp(str(value)).astimezone(timezone.utc)
