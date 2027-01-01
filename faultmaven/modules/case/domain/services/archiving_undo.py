"""Undoes the archiving of one case (#3576), *The undo* in
``docs/architecture/data-and-storage/case-archiving.md``: one transaction makes it
live again, and only then are its archives removed from storage."""

import logging
from dataclasses import dataclass
from typing import Optional

from faultmaven.exceptions import ServiceError
from faultmaven.infrastructure.concurrency.inflight import CaseKey, CaseTombstone
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.modules.case.domain.models.archiving import TRIM_AFTER, ArchivingEnd
from faultmaven.modules.case.domain.services.case_archiving import CaseArchiver
from faultmaven.modules.case.infrastructure.archiving import marking, undoing
from faultmaven.modules.case.infrastructure.archiving.archive import remove_archive

logger = logging.getLogger(__name__)


@dataclass
class ArchivingUndo:
    """For ``fm-undo-case-archiving``, in the enterprise that the caller has bound."""

    archiver: CaseArchiver

    async def look(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        """What an undo would find. ``good``: it can be undone."""
        async with get_db_session() as session:
            found = await marking.case_archives(session, enterprise_id, case_id)
        if why := _refusal(found):
            return ArchivingEnd("refused", why)
        if not found.marked:
            return ArchivingEnd("cleared", "it is not archived")
        said = f"archived {found.marked}, can be trimmed from "
        said += f"{found.last_written + TRIM_AFTER}, archives: "
        return ArchivingEnd("good", said + " ".join(sorted(found.archive_ids)))

    async def undo(self, case_id: str, enterprise_id: str, actor: str) -> ArchivingEnd:
        """Undo it, and remove every archive of the case. Unless the end says that it
        was undone, or an error that whether it was cannot be read, it was not."""
        archiver, case = self.archiver, (enterprise_id, case_id)

        async def work(gate: CaseTombstone) -> ArchivingEnd:
            ids, committing = [], False
            try:
                async with get_db_session() as session:
                    # In the job's order, and for its reason.
                    await marking.lock_case(session, case_id)
                    if not await gate.held():
                        return ArchivingEnd("later")
                    found = await marking.case_archives(session, *case)
                    if why := _refusal(found):
                        return ArchivingEnd("refused", why)
                    if found.marked:
                        now = archiver.clock()
                        await undoing.undo(session, *case, found, actor, now)
                        ids = sorted(found.archive_ids)
                        committing = True  # last: an error before it committed nothing
            except Exception:
                if not committing or await archiver.is_recorded(case_id, ids[0]):
                    raise
                # It was committed, and only the answer was lost.
            return await self._remove_archives(case, gate, ids)

        failed = "The archiving of case %s was not undone"
        return await archiver.under_the_gate(case, work, failed=failed)

    async def _remove_archives(
        self, case: CaseKey, gate: CaseTombstone, ids: list[str]
    ) -> ArchivingEnd:
        """Remove these, also when the gate is lost: no new row can name them. Then,
        under the gate, what else storage has. The case is live: no error is raised."""
        (enterprise_id, case_id), gone, more = case, {}, None
        for id in ids:
            try:
                await remove_archive(self.archiver.storage, case_id, enterprise_id, id)
                gone[id] = True
            except ServiceError:
                gone[id] = False
        try:
            more = await self.archiver.remove_unnamed_archives(case, gate)
        except Exception as error:  # noqa: BLE001
            logger.error("Archives of case %s may be left", case_id, exc_info=error)
        gone |= more or {}
        removed, left = (
            " ".join(i for i in gone if gone[i] is b) for b in (True, False)
        )
        said = "it was undone" if ids else "it is not archived"
        said += f"; archives removed: {removed or 'none'}"
        if more is None or left:
            said += f"; may be left in storage: {left or 'not known'}"
            return ArchivingEnd("failed", said)
        return ArchivingEnd("undone" if ids else "cleared", said)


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
