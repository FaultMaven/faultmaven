"""One run of the archiving of finished cases (#3576), for ``fm-archive-cases``, as
the application's role: remove what an undo left, archive the cases that are due, each
enterprise in turn, then check the archives. ``ICaseArchiver`` does each for one case.
"""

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

#: For how long after an undo each run removes what it left in storage.
CLEARED_FOR = timedelta(days=30)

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
    checks: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    oldest_unchecked: Optional[datetime] = None  # since when; of those not found good
    undone: "Counter[str]" = field(default_factory=Counter)  # by ArchivingEnd.kind
    stopped: str = ""  # the store whose failure ended the run

    @property
    def failed(self) -> bool:
        late = self.oldest_due and self.now - self.oldest_due > LATE_AFTER
        unchecked = self.oldest_unchecked
        late = late or unchecked and self.now - unchecked > UNCHECKED_AFTER
        unseen = not (self.enterprises or self.counting)
        return bool(self.stopped or self.wrong or late or unseen)

    async def end_of(
        self, ends: "Counter[str]", case_id: str, work: Awaitable[ArchivingEnd]
    ) -> str:
        """Do the work on the case, and count and report how it ended. What was said
        of its archive at the first look stays, unless this writes a new one."""
        before = f"{self.wrong[case_id]}; " if case_id in self.wrong else ""
        try:
            end = await work
        except ArchivingStopped:
            self.wrong[case_id] = f"{before}the run ended at this case"
            raise
        ends[end.kind] += 1
        if end.kind in _SAID and end.reason:
            self.wrong[case_id] = f"{_SAID[end.kind]}, {end.reason}"
        elif end.reason:
            self.wrong[case_id] = f"{before}{end.kind}, {end.reason}"
        return end.kind


async def archive_cases(
    archiver: ICaseArchiver,
    start: Optional[date],
    *,
    max_cases: int,
    max_seconds: float,
    only: Optional[str] = None,
    accept_missing: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    timer: Callable[[], float] = time.monotonic,
) -> ArchivingRun:
    """Clear the cases undone of late, archive those that are due, ``max_cases`` at
    most, then check the archives of the marked ones. Begin none after
    ``max_seconds``. The rest are counted. ``only``: the case of that id alone.

    Without a ``start``, or before that day, it archives no case: it counts those
    whose 90 days have passed. A store found not to answer ends the run."""
    now = clock()
    run = ArchivingRun(now, counting=start is None or now.date() < start)
    ends_at = timer() + max_seconds
    bound = get_current_enterprise_id()
    try:
        enterprises = await _open_enterprises(now.date())
        for enterprise_id in enterprises:
            set_current_enterprise_id(enterprise_id)
            for id in await archiver.undone_cases(enterprise_id, now - CLEARED_FOR):
                if only not in (None, id):
                    continue
                end = "left"
                if timer() < ends_at:
                    work = archiver.clear_undone(id, enterprise_id)
                    end = await run.end_of(run.undone, id, work)
                else:
                    run.undone[end] += 1
                if end in ("later", "left"):  # no run does it after the 30 days
                    run.wrong[id] = f"{end}, what an undo left of it was not removed"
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
                if run.ends["archived"] < max_cases and timer() < ends_at:
                    work = archiver.archive(
                        case_id, enterprise_id, start, accept_missing=accept_missing
                    )
                    end = await run.end_of(run.ends, case_id, work)
                else:
                    run.ends[end := "left"] += 1
                if end in ("later", "left"):
                    run.oldest_due = min(run.oldest_due or due_at, due_at)
        marked: List[MarkedCase] = []
        for enterprise_id in enterprises:
            set_current_enterprise_id(enterprise_id)
            of_it = await archiver.marked_cases(enterprise_id)
            marked += [case for case in of_it if only in (None, case.case_id)]
        await _check(archiver, run, marked, accept_missing, lambda: timer() < ends_at)
    except ArchivingStopped as error:
        run.stopped = error.store
        logger.error("The archiving run ended early", exc_info=error)
    except Exception as error:  # noqa: BLE001 - the lists alone are read out here
        run.stopped = "the database"
        logger.error("The cases to archive were not read", exc_info=error)
    finally:
        set_current_enterprise_id(bound)
    return run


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
                end = await run.end_of(run.checks, id, work)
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
