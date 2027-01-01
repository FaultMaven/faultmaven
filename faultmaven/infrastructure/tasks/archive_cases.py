"""One run of the archiving of finished cases (#3576), for ``fm-archive-cases``: each
enterprise in turn, as the application's role. ``ICaseArchiver`` archives a case."""

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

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
)

logger = logging.getLogger(__name__)

#: A due case that is still not archived after this long fails the run.
LATE_AFTER = timedelta(days=14)

#: So many cases in a row that end in a storage error end the run: storage itself
#: is failing then, and not one object.
STORAGE_ERRORS = 3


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
    stopped: str = ""  # the store whose failure ended the run

    @property
    def failed(self) -> bool:
        late = self.oldest_due and self.now - self.oldest_due > LATE_AFTER
        unseen = not (self.enterprises or self.counting)
        return bool(self.stopped or self.wrong or late or unseen)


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
    """Archive the cases that are due, ``max_cases`` at most, and begin none after
    ``max_seconds``. The rest are counted. ``only``: the case of that id alone.

    Without a ``start``, or before that day, it takes no gate and writes nothing: it
    counts the cases whose 90 days have passed. A store that fails ends the run."""
    now = clock()
    run = ArchivingRun(now, counting=start is None or now.date() < start)
    ends_at = timer() + max_seconds
    storage_errors = 0
    bound = get_current_enterprise_id()
    try:
        for enterprise_id in await _open_enterprises(now.date()):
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
                end = ArchivingEnd("left")
                if run.ends["archived"] < max_cases and timer() < ends_at:
                    try:
                        end = await archiver.archive(
                            case_id, enterprise_id, start, accept_missing=accept_missing
                        )
                    except ArchivingStopped:
                        run.wrong[case_id] = "the run ended at this case"
                        raise
                run.ends[end.kind] += 1
                if end.kind in ("later", "left"):
                    run.oldest_due = min(run.oldest_due or due_at, due_at)
                elif end.kind != "archived":
                    run.wrong[case_id] = f"{end.kind}, {end.reason}"
                storage_errors = storage_errors + 1 if end.storage_failed else 0
                if storage_errors == STORAGE_ERRORS:
                    raise ArchivingStopped("the file storage")
    except ArchivingStopped as error:
        run.stopped = error.store
        logger.error("The archiving run ended early", exc_info=error)
    except Exception as error:  # noqa: BLE001 - the lists alone are read out here
        run.stopped = "the database"
        logger.error("The cases to archive were not read", exc_info=error)
    finally:
        set_current_enterprise_id(bound)
    return run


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
