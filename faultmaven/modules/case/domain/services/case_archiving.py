"""Archives one finished case, checks the archive of one and trims one (#3576):
``docs/architecture/data-and-storage/case-archiving.md``.

Under the case's gate the archive is written first, and one transaction then marks
the case and records the archive. Stopped anywhere, the case is as it was, or it is
archived. At most, objects that no row names are left in storage.

One transaction trims a case: it removes the live data if all of it is in the
archive that was just read in full.
"""

import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from faultmaven.exceptions import CaseBeingDeletedError, CaseStorageError
from faultmaven.infrastructure.concurrency.inflight import (
    CaseDeleteGate,
    CaseDeleteUnavailable,
    CaseKey,
    CaseTombstone,
    CaseWorkInProgress,
)
from faultmaven.infrastructure.persistence.database import get_db_session, get_engine
from faultmaven.modules.case.domain.models.archiving import (
    ARCHIVE_AFTER,
    TRIM_AFTER,
    ArchivingEnd,
    ArchivingStopped,
    MarkedCase,
    archive_due_from_rows,
)
from faultmaven.modules.case.infrastructure.archiving import marking, trimming, undoing
from faultmaven.modules.case.infrastructure.archiving.archive import (
    Archive,
    ArchiveReadError,
    ArchiveStorage,
    UploadsAlteredError,
    UploadsMissingError,
    archive_that_counts,
    archived_uploads,
    own_damage,
    remove_archive,
    stored_archives,
    verify_archive,
    write_archive,
)
from faultmaven.modules.case.infrastructure.archiving.content import ArchiveContentError
from faultmaven.utils.exception_name import exception_class_chain

logger = logging.getLogger(__name__)

#: How many finished cases are read at a time.
PAGE = 200

#: What a case's delete clears and the trim does not, by the eraser's name. The
#: uploads' eraser removes the case's whole prefix, and the archive is under it.
KEPT_BY_THE_TRIM = {"uploads", "runbook_conversion"}


class _Later(Exception):
    """Something else came first, and nothing is wrong."""


class _ObjectsLeft(CaseStorageError):
    """What was written of an archive could not be removed again."""


class _OutcomeUnknown(ArchivingStopped):
    """A commit was begun, and whether it landed, or still will, cannot be read."""


@dataclass
class CaseArchiver:
    """Implements ``ICaseArchiver``."""

    storage: Optional[ArchiveStorage]
    gate: CaseDeleteGate
    #: The case delete's, without those of ``KEPT_BY_THE_TRIM``.
    erasers: List[Any]
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    async def without_an_end(self, enterprise_id: str) -> List[str]:
        async with get_db_session() as session:
            return await marking.cases_without_an_end(session, enterprise_id)

    async def due_cases(
        self, enterprise_id: str, *, now: datetime, start: Optional[date]
    ) -> AsyncIterator[Tuple[str, datetime]]:
        last = None
        while True:
            async with get_db_session() as session:
                page = await marking.finished_cases(
                    session, enterprise_id, now - ARCHIVE_AFTER, last, PAGE
                )
            for case in page:
                due_at = _due_at(case, start or date.min)
                if due_at <= now:
                    yield case.case_id, due_at
            if len(page) < PAGE:
                return
            last = page[-1]

    async def archive(
        self, case_id: str, enterprise_id: str, start: date, *, accept_missing: bool
    ) -> ArchivingEnd:
        case = (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            await self.remove_unnamed_archives(case, gate)
            said = await self._mark(case, gate, start, accept_missing)
            return ArchivingEnd("archived", said)

        return await self._under_the_gate(case, work)

    async def marked_cases(self, enterprise_id: str) -> List[MarkedCase]:
        async with get_db_session() as session:
            rows = await marking.marked_cases(session, enterprise_id)
        return [MarkedCase(*row) for row in rows]

    async def check(
        self,
        case_id: str,
        enterprise_id: str,
        *,
        renew: bool,
        accept_missing: bool,
        wrong: str = "",
    ) -> ArchivingEnd:
        case = (enterprise_id, case_id)

        async def look(session: Any) -> marking.CaseArchives:
            found = await marking.case_archives(session, *case)
            if not found or not found.marked or found.trimmed:
                raise _Later()
            return found

        async def record(session: Any, archive: Archive, seen: Any) -> None:
            await marking.record_archive(session, archive, self.clock())

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            trimmed, found = False, wrong
            if not wrong:
                trimmed, found = await self._look_at_the_archive(case)
            if not found or trimmed or not renew:
                kind = "damaged" if trimmed else "bad"
                return ArchivingEnd(kind if found else "good", found)
            await self.remove_unnamed_archives(case, gate)
            archived = await self._archived_uploads(case)
            given = (gate, look, record, accept_missing, archived)
            await self._write_and_record(case, *given)
            if archived is None:
                found += f"; {_uncompared(case_id)}"
            return ArchivingEnd("renewed", found)

        failed = "Archive of case %s was not checked: %s"
        return await self._under_the_gate(case, work, failed)

    async def trim(
        self, case_id: str, enterprise_id: str, *, remove: bool
    ) -> ArchivingEnd:
        case = (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            written_by = self.clock() - TRIM_AFTER
            async with get_db_session() as session:
                archive = await trimming.archive_to_trim(session, case, written_by)
            if archive is None:
                raise _Later()
            try:
                check = await verify_archive(self.storage, archive)
            except ArchiveReadError as error:
                return ArchivingEnd("bad", str(error))
            found = [*check.own.items(), *check.uploads.items()]
            wrong = ", ".join(f"{name} {what}" for name, what in found)
            if check.uploads:
                return ArchivingEnd("refused", f"not trimmed: {wrong}")
            if not wrong and check.returned:
                wrong = f"it names as missing and has {' '.join(check.returned)}"
            if not wrong:
                given = (gate, archive, check.manifest, remove)
                wrong = await self._compare_and_remove(*given)
            equal = "trimmed" if remove else "trimmable"
            return ArchivingEnd("bad" if wrong else equal, wrong)

        return await self._under_the_gate(case, work, "Case %s was not trimmed: %s")

    async def _compare_and_remove(
        self, gate: CaseTombstone, archive: Archive, manifest: Any, remove: bool
    ) -> str:
        """Lock all of the case and say how it differs from its archive. If it does not,
        and with ``remove``, remove its live data in the same transaction."""
        case, committing = (archive.enterprise_id, archive.case_id), False
        try:
            async with get_db_session() as session:
                await trimming.bound_lock_waits(session)
                # In this order, as in ``_write_and_record``. Every read comes last.
                there = await marking.lock_case(session, case[1])
                if not there or not await gate.held():
                    raise _Later()
                locked, now = await trimming.lock_rows(session, case[1]), self.clock()
                by = now - TRIM_AFTER
                if await trimming.archive_to_trim(session, case, by) != archive:
                    raise _Later()
                wrong = await trimming.difference(session, archive, manifest, locked)
                if wrong or not remove:
                    await session.rollback()
                    return wrong
                await trimming.remove_rows(session, archive, locked, now)
                committing = True  # last: an error before it committed nothing
        except Exception as error:
            last = (case[1], archive.archive_id, True)
            if committing and await self._is_recorded(*last):
                return ""  # it was committed, and only the answer was lost
            if trimming.was_busy(error):
                raise _Later() from error
            raise
        return ""

    async def clear(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        case = (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            async with get_db_session() as session:
                found = await marking.case_archives(session, *case)
            if not found or not found.trimmed:
                raise _Later()
            for eraser in self.erasers:
                try:
                    await eraser.erase_case(case_id, enterprise_id)
                except Exception as error:
                    name, why = eraser.store_name, exception_class_chain(error)
                    logger.error("Could not clear %s for %s: %s", name, case_id, why)
                    try:  # of a case that is none: does the store answer?
                        await eraser.erase_case(f"probe_{uuid4().hex}", enterprise_id)
                        down = ""
                    except Exception:
                        await self._ask_the_stores(True)
                        await gate.held()  # raises when Redis does not answer
                        down = name
                    return ArchivingEnd("failed", f"{name} was not cleared", down)
            async with get_db_session() as session:
                await marking.record_clearing(session, case_id, self.clock())
            return ArchivingEnd("cleared")

        return await self._under_the_gate(case, work, "Case %s was not cleared: %s")

    async def _look_at_the_archive(self, case: CaseKey) -> Tuple[bool, str]:
        """Whether the marked case is trimmed, and what is wrong with the archive that
        counts. When nothing is, its row gets the time of the check."""
        async with get_db_session() as session:
            found = await marking.case_archives(session, *case)
            if not found or not found.marked:
                raise _Later()
            if found.unrecorded:  # a row that is there can be of an emptied case
                return True, "no archive's row says that the case is trimmed"
            try:
                archive = await archive_that_counts(session, *case)
            except ArchiveReadError as error:
                return found.trimmed, str(error)
        if archive is None:
            return found.trimmed, "it has none"
        wrong = await own_damage(self.storage, archive, in_full=found.trimmed)
        if not wrong:
            async with get_db_session() as session:
                seen = (archive, found.trimmed, self.clock())
                if not await marking.record_check(session, *seen):
                    raise _Later()
        return found.trimmed, wrong

    async def undone_cases(self, enterprise_id: str, since: datetime) -> List[str]:
        async with get_db_session() as session:
            return await undoing.undone_cases(session, enterprise_id, since)

    async def clear_undone(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        case = (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            gone = await self.remove_unnamed_archives(case, gate)
            if gone is None or not all(gone.values()):
                raise _ObjectsLeft(f"Archives of case {case_id} may be left")
            return ArchivingEnd("cleared")

        failed = "Archives of case %s were not removed: %s"
        return await self._under_the_gate(case, work, failed)

    async def _archived_uploads(
        self, case: CaseKey, without_one: Optional[Dict[str, str]] = None
    ) -> Optional[Dict[str, str]]:
        """Of the archive that counts, or None when it cannot be used."""
        with suppress(ArchiveReadError):
            async with get_db_session() as session:
                archive = await archive_that_counts(session, *case)
            if archive is None:
                return without_one
            return await archived_uploads(self.storage, archive)
        return None

    async def remove_unnamed_archives(
        self, case: CaseKey, gate: CaseTombstone
    ) -> Optional[Dict[str, bool]]:
        """Remove each archive of the case in storage that no row names, while the
        caller holds the gate. Of a case that is not found, is being deleted or is
        trimmed, or that is marked and has no row, nothing is removed. What storage
        cannot list or remove is logged and left: the case does not wait for it.
        Returns whether each is gone, by its id, or None when it could not list them.

        An archive that another run still writes is safe. Either that run has locked
        the case's row, which this waits for, or it finds the gate lost and gets no row.
        """
        (enterprise_id, case_id), gone = case, {}
        async with get_db_session() as session:
            await marking.lock_case(session, case_id)
            found = await marking.case_archives(session, *case)
        if not found or found.trimmed or (found.marked and not found.archive_ids):
            return gone
        try:
            stored = await stored_archives(self.storage, case_id, enterprise_id)
        except CaseStorageError:
            logger.error("The archives of case %s could not be listed", case_id)
            return None
        for archive_id in sorted(stored - found.archive_ids):
            if not await gate.held():
                raise _Later()
            try:
                await remove_archive(self.storage, case_id, enterprise_id, archive_id)
                gone[archive_id] = True
            except CaseStorageError:
                what = "Archive %s of case %s, which no row names, may be left"
                logger.error(what, archive_id, case_id)
                gone[archive_id] = False
        return gone

    async def _under_the_gate(
        self,
        case: CaseKey,
        work: Callable[[CaseTombstone], Awaitable[ArchivingEnd]],
        failed: str = "",
    ) -> ArchivingEnd:
        """Take the case's gate, do the work, and say how it ended. ``failed`` is what
        the log says of an error, for the case's id and the error's name."""
        if self.storage is None:
            raise ArchivingStopped("the file storage")
        case_id = case[1]
        try:
            gate = await self.gate.begin_archiving(case)
            known = True
            try:
                return await work(gate)
            except _OutcomeUnknown:
                known = False  # the commit can still land: keep writes out meanwhile
                raise
            finally:
                if known:
                    await gate.end(deleted=False)
                else:
                    gate.lapse()
        except (_Later, CaseWorkInProgress, CaseBeingDeletedError):
            return ArchivingEnd("later")
        except CaseDeleteUnavailable as error:
            raise ArchivingStopped("Redis") from error
        except ArchivingStopped:
            raise
        except Exception as error:
            await self._ask_the_stores(isinstance(error, CaseStorageError))
            if failed:
                logger.error(failed, case_id, exception_class_chain(error))
            else:
                # The frames say which check refused it, or where it failed.
                logger.error("Case %s was not archived", case_id, exc_info=error)
            return _end_of(error)

    async def _mark(
        self, case: CaseKey, gate: CaseTombstone, start: date, accept_missing: bool
    ) -> str:
        """Archive the case and mark it, or raise what kept it from that. Returns what
        there is to say of it: an undo can have kept an archive that is no use now."""
        now = self.clock()

        async def look(session: Any) -> marking.FinishedCase:
            found = await marking.finished_case(session, *case)
            if found is None or _due_at(found, start) > now:
                raise _Later()
            return found

        async def record(session: Any, archive: Archive, seen: Any) -> None:
            await marking.mark_archived(session, seen, now)
            await marking.record_archive(session, archive, now)

        archived = await self._archived_uploads(case, {})
        await self._write_and_record(case, gate, look, record, accept_missing, archived)
        return _uncompared(case[1]) if archived is None else ""

    async def _write_and_record(
        self,
        case: CaseKey,
        gate: CaseTombstone,
        look: Callable[[Any], Awaitable[Any]],
        record: Callable[[Any, Archive, Any], Awaitable[None]],
        accept_missing: bool,
        archived: Optional[Dict[str, str]],
    ) -> None:
        """Write a new archive of the case, and record it in one transaction.

        ``look`` reads the case, or raises when it is not to be archived. It is asked
        before, and again in that transaction, once the case's row is locked and the
        gate is still held: the version has to be the same. ``record`` then writes the
        archive's row and what belongs to it. When this raises, no row names the
        archive. What was written of it is removed, or the log says that it may be
        left. A cancel leaves all of that open, and so does ``_OutcomeUnknown``,
        which removes nothing. Refused while an upload is not as ``archived``: the
        case would be trimmed by the altered file.
        """
        (enterprise_id, case_id), archive_id = case, str(uuid4())
        committing = False
        try:
            async with get_db_session() as session:
                before = await look(session)
            archive = await write_archive(
                get_engine(),
                self.storage,
                case_id,
                enterprise_id,
                archive_id=archive_id,
                accept_missing=accept_missing,
                archived=archived,
            )
            async with get_db_session() as session:
                # In this order: whoever takes the gate after it was asked for cannot
                # write to the row before this transaction has ended.
                await marking.lock_case(session, case_id)
                held = await gate.held()
                if not held or (await look(session)).version != before.version:
                    raise _Later()
                await record(session, archive, before)
                committing = True  # last: an error before it committed nothing
        except Exception as error:
            if committing and await self._is_recorded(case_id, archive_id):
                return  # it was committed, and only the answer was lost
            left = None
            try:
                await remove_archive(self.storage, case_id, enterprise_id, archive_id)
            except CaseStorageError as not_removed:
                logger.error("Objects of an archive of case %s may be left", case_id)
                left = _ObjectsLeft(str(not_removed))
            if left and not isinstance(error, CaseDeleteUnavailable):
                raise left from error  # an error that ends the run is told first
            if isinstance(error, ArchiveContentError) and not await gate.held():
                raise _Later() from error  # a delete can have taken the rows
            raise

    async def _is_recorded(
        self, case_id: str, archive_id: str, trimmed: bool = False
    ) -> bool:
        """Whether the last transaction was committed. A commit that was not answered
        can still land: it holds the case's row until then, and this waits for it."""
        try:
            async with get_db_session() as session:
                await marking.lock_case(session, case_id)
                return await marking.is_recorded(session, archive_id, trimmed=trimmed)
        except Exception as error:
            what = "trimmed" if trimmed else "archived"
            logger.error("Whether case %s was %s could not be read", case_id, what)
            raise _OutcomeUnknown("the database") from error

    async def _ask_the_stores(self, storage_too: bool) -> None:
        """``ArchivingStopped`` unless the database answers and, if ``storage_too``,
        storage does. Neither is asked about a case, so a store that answers is taken
        not to have failed, also storage that is full: the error was that case's."""
        store = "the database"
        try:
            async with get_db_session() as session:
                await marking.answer(session)
            if storage_too:
                store = "the file storage"
                await self.storage.answer()
        except Exception as error:
            raise ArchivingStopped(store) from error


def _due_at(case: marking.FinishedCase, start: date) -> datetime:
    times = (case.ended_at, case.undone_at, case.user_turns)
    return archive_due_from_rows(*times, start=start)


def _uncompared(case_id: str) -> str:
    """Said of a new archive, in the log too: a run that is ended has no report."""
    logger.warning("Uploads of case %s were archived uncompared", case_id)
    return "its uploads were not compared"


def _end_of(error: Exception) -> ArchivingEnd:
    """How an error of one case ends it, in words that hold nothing of the case."""
    if isinstance(error, UploadsMissingError):
        lost = f"uploads that are not in storage: {' '.join(error.file_ids)}"
        return ArchivingEnd("refused", lost)
    if isinstance(error, UploadsAlteredError):
        return ArchivingEnd("refused", str(error))
    if isinstance(error, ArchiveContentError):
        return ArchivingEnd("refused", "its content cannot be archived")
    if isinstance(error, CaseStorageError):
        left = isinstance(error, _ObjectsLeft)
        what = "a storage error" + left * "; objects of its archive may be left there"
        return ArchivingEnd("failed", what)
    return ArchivingEnd("failed", "an error, which the log has")
