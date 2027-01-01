"""One run of the archiving of finished cases (#3576), for ``fm-archive-cases``, as
the application's role: remove what an undo left, clear the other stores of the
trimmed cases that were never cleared, archive the cases that are due, trim those
archived long enough ago, check the archives, then clear the trimmed cases again.
``ICaseArchiver`` does each for one case."""

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Awaitable, Callable, Dict, List, Optional

from sqlalchemy import select

from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import EnterpriseModel
from faultmaven.modules.case.contracts import (
    CLEARED_FOR,
    TRIM_AFTER,
    ArchivingEnd,
    ArchivingStopped,
    ICaseArchiver,
    MarkedCase,
)

logger = logging.getLogger(__name__)

#: A due case that is still not archived after this long fails the run.
LATE_AFTER = timedelta(days=14)

#: An archive that was not checked for longer than this fails the run.
UNCHECKED_AFTER = timedelta(days=7)

#: So does a trimmed case that was to be cleared, and was not for longer than this.
UNCLEARED_AFTER = timedelta(days=7)

#: For how long after an undo each run removes what it left in storage.
UNDONE_FOR = timedelta(days=30)

#: What the report says of a check that ended so, before its reason.
_SAID = {
    "bad": "its archive is not good",
    "renewed": "its archive was not good and a new one was written",
    "damaged": "its archive, the only copy, is not good",
}


@dataclass
class ArchivingRun:
    """What a run did, by ids and counts alone."""

    now: datetime
    counting: bool  # it archived nothing, and counted the cases that are due
    enterprises: int = 0
    due: int = 0
    ends: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    wrong: Dict[str, str] = field(default_factory=dict)  # what, by the case's id
    oldest_due: Optional[datetime] = None  # of the cases that wait for the next run
    trims: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    trimmable: List[str] = field(default_factory=list)  # not trimmed: only compared
    clears: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    checks: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    oldest_unchecked: Optional[datetime] = None  # since when; of those not found good
    oldest_uncleared: Optional[datetime] = None  # since when; of those to be cleared
    undone: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    stopped: str = ""  # the store whose failure ended the run
    down: str = ""  # the store whose failure ended the clearing alone

    @property
    def failed(self) -> bool:
        limits = (
            (self.oldest_due, LATE_AFTER),
            (self.oldest_unchecked, UNCHECKED_AFTER),
            (self.oldest_uncleared, UNCLEARED_AFTER),
        )
        late = any(since and self.now - since > after for since, after in limits)
        unseen = not (self.enterprises or self.counting)
        return bool(self.stopped or self.wrong or late or unseen)

    async def end_of(
        self, ends: "Counter[str]", case_id: str, work: Awaitable[ArchivingEnd]
    ) -> ArchivingEnd:
        """Do the work on the case, and count and report how it ended. What was said
        of the case before stays, unless this writes a new archive."""
        before = f"{self.wrong[case_id]}; " if case_id in self.wrong else ""
        try:
            end = await work
        except ArchivingStopped:
            self.wrong[case_id] = f"{before}the run ended at this case"
            raise
        ends[end.kind] += 1
        said = f"{_SAID.get(end.kind, end.kind)}, {end.reason}"
        if end.reason and said not in before:
            self.wrong[case_id] = said if end.kind == "renewed" else before + said
        return end


async def archive_cases(
    archiver: ICaseArchiver,
    start: Optional[date],
    *,
    max_cases: int,
    max_seconds: float,
    only: Optional[str] = None,
    accept_missing: bool = False,
    trim: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    timer: Callable[[], float] = time.monotonic,
) -> ArchivingRun:
    """Remove what the undos of late left, archive the cases that are due, compare those
    archived 60 days ago with their archives, then check the archives of the marked
    ones. ``trim``: remove the live data of those that are equal. Clear the other
    stores of the trimmed ones, first those never cleared, and at the very end the
    others again. Archive, trim and clear for the first time ``max_cases`` each at
    most. Begin none after ``max_seconds``. The rest are counted. ``only``: the case
    of that id alone.

    Without a ``start``, or before that day, it archives and trims no case: it counts
    those whose 90 days have passed. A store found not to answer ends the run, or
    only the clearing where nothing else needs it."""
    now = clock()
    run = ArchivingRun(now, counting=start is None or now.date() < start)
    ends_at = timer() + max_seconds
    bound = get_current_enterprise_id()

    def may_begin(done: int) -> bool:
        return done < max_cases and timer() < ends_at

    def may_clear(done: int = 0) -> bool:
        return trim and may_begin(done)

    async def marked_cases() -> List[MarkedCase]:
        marked: List[MarkedCase] = []
        for enterprise_id in enterprises:
            set_current_enterprise_id(enterprise_id)
            of_it = await archiver.marked_cases(enterprise_id)
            marked += [case for case in of_it if only in (None, case.case_id)]
        return marked

    try:
        enterprises = await _open_enterprises(now.date())
        for enterprise_id in enterprises:
            set_current_enterprise_id(enterprise_id)
            for id in await archiver.undone_cases(enterprise_id, now - UNDONE_FOR):
                if only not in (None, id):
                    continue
                end = "left"
                if may_begin(0):
                    work = archiver.clear_undone(id, enterprise_id)
                    end = (await run.end_of(run.undone, id, work)).kind
                else:
                    run.undone[end] += 1
                if end in ("later", "left"):  # no run does it after the 30 days
                    run.wrong[id] = f"{end}, what an undo left of it was not removed"
        trimmed = [case for case in await marked_cases() if case.trimmed_at]
        never = [case for case in trimmed if not case.cleared_at]
        never.sort(key=lambda case: case.trimmed_at)
        await _clear(archiver, run, never, lambda: may_clear(run.clears["cleared"]))
        for enterprise_id in enterprises:
            # Every transaction from here on reads this enterprise's rows alone.
            set_current_enterprise_id(enterprise_id)
            run.enterprises += 1
            for case_id in await archiver.without_an_end(enterprise_id):
                if only in (None, case_id):
                    run.wrong[case_id] = "finished, but without an end time"
            async for case_id, due_at in archiver.due_cases(
                enterprise_id, now=now, start=None if run.counting else start
            ):
                if only not in (None, case_id):
                    continue
                run.due += 1
                if run.counting:
                    continue
                if may_begin(run.ends["archived"]):
                    work = archiver.archive(
                        case_id, enterprise_id, start, accept_missing=accept_missing
                    )
                    end = (await run.end_of(run.ends, case_id, work)).kind
                else:
                    run.ends[end := "left"] += 1
                if end in ("later", "left"):
                    run.oldest_due = min(run.oldest_due or due_at, due_at)
        marked = await marked_cases()
        if not run.counting:
            how = {"remove": trim, "accept_missing": accept_missing}
            await _trim(archiver, run, marked, may_begin, **how)
        await _check(archiver, run, marked, accept_missing, lambda: may_begin(0))
        cleared = [c for c in marked if c.cleared_at and c.cleared_at < now]
        again = [c for c in cleared if now - c.trimmed_at <= CLEARED_FOR]
        again.sort(key=lambda case: case.cleared_at)
        await _clear(archiver, run, again, may_clear)
    except ArchivingStopped as error:
        run.stopped = error.store
        logger.error("The archiving run ended early", exc_info=error)
    except Exception as error:  # noqa: BLE001 - the lists alone are read out here
        run.stopped = "the database"
        logger.error("The cases to archive were not read", exc_info=error)
    finally:
        set_current_enterprise_id(bound)
    return run


async def _clear(
    archiver: ICaseArchiver,
    run: ArchivingRun,
    cases: List[MarkedCase],
    may_begin: Callable[[], bool],
) -> None:
    """Clear the other stores of these trimmed cases, in this order. Once a store that
    nothing else needs is down, this run clears no case any more."""
    for case in cases:
        end = ArchivingEnd("left")
        if may_begin() and not run.down:
            set_current_enterprise_id(case.enterprise_id)
            work = archiver.clear(case.case_id, case.enterprise_id)
            end = await run.end_of(run.clears, case.case_id, work)
            run.down = end.down
        else:
            run.clears["left"] += 1
        if end.kind != "cleared":
            since = case.cleared_at or case.trimmed_at or run.now
            run.oldest_uncleared = min(run.oldest_uncleared or since, since)


async def _trim(
    archiver: ICaseArchiver,
    run: ArchivingRun,
    marked: List[MarkedCase],
    may_begin: Callable[[int], bool],
    *,
    remove: bool,
    accept_missing: bool,
) -> None:
    """Trim the cases archived 60 days ago, or without ``remove`` only compare them,
    the one archived first in front. One whose archive is not good gets a new one."""
    last = run.now - TRIM_AFTER
    due = [c for c in marked if c.written_at and not c.trimmed_at]
    due = [c for c in due if c.written_at <= last]
    for case in sorted(due, key=lambda c: c.written_at):
        if not may_begin(run.trims["trimmed"] + run.trims["trimmable"]):
            run.trims["left"] += 1
            continue
        set_current_enterprise_id(case.enterprise_id)
        id, it = case.case_id, (case.case_id, case.enterprise_id)
        end = await run.end_of(run.trims, id, archiver.trim(*it, remove=remove))
        if end.kind == "trimmable":
            run.trimmable.append(id)
        elif end.kind == "trimmed":
            await _clear(archiver, run, [case], lambda: True)
        elif end.kind == "bad":
            how = {"accept_missing": accept_missing, "wrong": end.reason}
            await run.end_of(run.checks, id, archiver.check(*it, renew=True, **how))


async def _check(
    archiver: ICaseArchiver,
    run: ArchivingRun,
    marked: List[MarkedCase],
    accept_missing: bool,
    in_time: Callable[[], bool],
) -> None:
    """Check the archives of the marked cases of all enterprises: those never checked
    first, then the one checked longest ago. A case that needs a new archive, for
    which its uploads are read, gets it once every other case was looked at."""
    again: List[MarkedCase] = []
    for renew, cases in ((False, sorted(marked)), (True, again)):
        for case in cases:
            end, id = "left", case.case_id
            if in_time():
                set_current_enterprise_id(case.enterprise_id)
                how = {"renew": renew, "accept_missing": accept_missing}
                work = archiver.check(id, case.enterprise_id, **how)
                end = (await run.end_of(run.checks, id, work)).kind
            else:
                run.checks[end] += 1
            if end == "bad":
                again.append(case)
            elif end not in ("good", "renewed"):
                since = run.oldest_unchecked or case.since
                run.oldest_unchecked = min(since, case.since)


async def _open_enterprises(today: date) -> List[str]:
    """Every enterprise that is neither closed nor being erased. Another one is first
    each day, so that a limit does not leave the same ones every time."""
    row = EnterpriseModel
    is_open = row.deleted_at.is_(None) & row.deleting_since.is_(None)
    query = select(row.enterprise_id).where(is_open).order_by(row.enterprise_id)
    async with get_db_session() as session:
        ids = list(await session.scalars(query))
    first = today.toordinal() % len(ids) if ids else 0
    return ids[first:] + ids[:first]
