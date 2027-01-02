"""Undoes the archiving of one case (#3576), *The undo* in
``docs/architecture/data-and-storage/case-archiving.md``: one transaction makes it
live again. The archive that counts is removed after it, if the case was found equal
to it. Every other archive that has a row stays: nobody compared the case with it."""

import logging
from dataclasses import dataclass
from typing import Optional

from faultmaven.exceptions import CaseStorageError, ServiceError
from faultmaven.infrastructure.concurrency.inflight import CaseKey, CaseTombstone
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.modules.case.domain.models.archiving import TRIM_AFTER, ArchivingEnd
from faultmaven.modules.case.domain.services.case_archiving import (
    CaseArchiver,
    _OutcomeUnknown,
)
from faultmaven.modules.case.infrastructure.archiving import marking, trimming, undoing
from faultmaven.modules.case.infrastructure.archiving.archive import (
    ArchiveReadError,
    archive_that_counts,
    read_manifest,
    remove_archive,
)

logger = logging.getLogger(__name__)


@dataclass
class ArchivingUndo:
    """For ``fm-undo-case-archiving``, in the enterprise that the caller has bound."""

    archiver: CaseArchiver

    async def undo(
        self, case_id: str, enterprise_id: str, actor: str, *, look: bool = False
    ) -> ArchivingEnd:
        """Undo it, and remove the archive that counts if the case is equal to it.
        Unless the end says that it was undone, or an error that whether it was cannot
        be read, it was not. ``look``: say what that would do. ``good``: it can be."""
        archiver, case = self.archiver, (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            archive, manifest, unread = None, {}, ""
            try:
                async with get_db_session() as session:
                    archive = await archive_that_counts(session, *case)
                manifest = archive and await read_manifest(archiver.storage, archive)
            except ArchiveReadError as error:
                unread = str(error)
            except CaseStorageError:
                unread = "storage did not give its manifest"
            equal, why, committing = "", "", False
            try:
                async with get_db_session() as session:
                    # In the order of the trim, and for its reasons.
                    await trimming.bound_lock_waits(session)
                    await marking.lock_case(session, case_id)
                    if not await gate.held():
                        return ArchivingEnd("later")
                    found = await marking.case_archives(session, *case)
                    if refusal := _refusal(found):
                        return ArchivingEnd("refused", refusal)
                    if found.marked:
                        if await archive_that_counts(session, *case) != archive:
                            return ArchivingEnd("later")
                        of = (manifest, await trimming.lock_rows(session, case_id))
                        why = unread or await trimming.difference(session, archive, *of)
                        equal = "" if why else archive.archive_id
                    if found.marked and not look:
                        given = (equal, why, actor, archiver.clock())
                        await undoing.undo(session, *case, found, *given)
                        committing = True  # last: an error before it committed nothing
            except Exception as error:
                if trimming.was_busy(error):
                    return ArchivingEnd("later")
                if committing and not equal:  # no row that is gone would tell
                    raise _OutcomeUnknown("the database") from error
                if not committing or await archiver._is_recorded(case_id, equal):
                    raise
                # It was committed, and only the answer was lost.
            if kept := " ".join(sorted(found.archive_ids - {equal})):
                kept = f"; archives kept: {kept}"
                kept += f" ({why or 'not compared'})" if found.marked else ""
            if look and found.marked:
                until = found.last_written + TRIM_AFTER
                said = f"archived {found.marked}, can be trimmed from {until}, an undo"
                said += f" removes archives: {equal or 'none'}"
                return ArchivingEnd("good", said + kept)
            if why:
                return ArchivingEnd("failed", f"it was undone{kept}")
            said = "it was undone" if found.marked else "it is not archived"
            end = ArchivingEnd("undone" if found.marked else "cleared", said + kept)
            return end if look else await self._remove_archives(case, gate, equal, end)

        failed = "The archiving of case %s was not undone: %s"
        return await archiver._under_the_gate(case, work, failed)

    async def _remove_archives(
        self, case: CaseKey, gate: CaseTombstone, archive_id: str, end: ArchivingEnd
    ) -> ArchivingEnd:
        """Remove this one, if any, also when the gate is lost: no new row can name it.
        Then, under the gate, what else no row names. The case is live: no error is
        raised."""
        key, gone, more = (case[1], case[0], archive_id), {}, None
        if archive_id:
            try:
                await remove_archive(self.archiver.storage, *key)
                gone[archive_id] = True
            except ServiceError:
                gone[archive_id] = False
        try:
            more = await self.archiver.remove_unnamed_archives(case, gate)
        except Exception as error:  # noqa: BLE001
            logger.error("Archives of case %s may be left", case[1], exc_info=error)
        gone |= more or {}
        removed = " ".join(id for id in gone if gone[id])
        left = " ".join(id for id in gone if not gone[id])
        said = f"{end.reason}; archives removed: {removed or 'none'}"
        if more is None or left:
            said += f"; may be left in storage: {left or 'not known'}"
            return ArchivingEnd("failed", said)
        return end._replace(reason=said)


def _refusal(found: Optional[marking.CaseArchives]) -> str:
    """Why this case cannot be undone. Of a trimmed one the database refuses to clear
    the mark, but not to delete the row that says so: the code asks first."""
    if not found:
        return "no such case in this enterprise, or it is being deleted"
    if found.trimmed:
        return "it is trimmed: its archive is the only copy of its content"
    if found.marked and not found.archive_ids:
        # The job writes both at once: a row was lost. Its next run writes one, or,
        # while an upload is lost, one with ``--accept-missing-uploads``.
        return "it is archived, and no archive of it is recorded"
    return ""
