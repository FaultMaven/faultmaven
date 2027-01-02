"""Undoes the archiving of one case (#3576), *The undo* in
``docs/architecture/data-and-storage/case-archiving.md``: one transaction makes it a
live case again. The case's archives stay as they are, so this has no storage."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from faultmaven.infrastructure.concurrency.inflight import (
    CaseDeleteGate,
    CaseKey,
    CaseTombstone,
    CaseWorkInProgress,
)
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.modules.case.domain.models.archiving import TRIM_AFTER, ArchivingEnd
from faultmaven.modules.case.infrastructure.archiving import marking
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

_IN_USE = ArchivingEnd("later", "it is in use; nothing was changed")


@dataclass
class ArchivingUndo:
    """For ``fm-undo-case-archiving``, in the enterprise that the caller has bound."""

    gate: CaseDeleteGate
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    async def look(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        """Whether the archiving can be undone, by one read and without the gate."""
        async with get_db_session() as session:
            found = await marking.case_archives(session, enterprise_id, case_id)
        end = _without_an_undo(found)
        if end and end.kind == "refused":
            return end
        said = end.reason if end else f"archived {found.marked}"
        if found.marked and found.last_written:
            said += f", can be trimmed from {found.last_written + TRIM_AFTER}"
        said += f"; its archives: {' '.join(sorted(found.archive_ids)) or 'none'}"
        return end._replace(reason=said) if end else ArchivingEnd("undoable", said)

    async def undo(self, case_id: str, enterprise_id: str, actor: str) -> ArchivingEnd:
        """Undo it, or say why not. Nothing was changed then, unless the end says
        that whether it was undone could not be read."""
        case = (enterprise_id, case_id)
        try:
            gate = await self.gate.begin_archiving(case)
            try:
                return await self._undo(case, gate, actor)
            finally:
                # Also when the commit can still land: until then it locks the row.
                await gate.end(deleted=False)
        except CaseWorkInProgress:
            return _IN_USE
        except Exception as error:  # noqa: BLE001
            logger.error("Archiving of %s was not undone", case_id, exc_info=error)
            why = f"an error, {exception_log_name(error)}; nothing was changed"
            return ArchivingEnd("failed", why)

    async def _undo(
        self, case: CaseKey, gate: CaseTombstone, actor: str
    ) -> ArchivingEnd:
        """An error that this raises left everything as it was."""
        now, committing = self.clock(), False
        try:
            async with get_db_session() as session:
                # In this order: whoever takes the gate after it was asked for cannot
                # write to the row before this transaction has ended.
                await marking.lock_case(session, case[1])
                if not await gate.held():
                    return _IN_USE
                found = await marking.case_archives(session, *case)
                if end := _without_an_undo(found):
                    return end
                await marking.clear_mark(session, case, found.marked, actor, now)
                committing = True  # last: an error before it committed nothing
        except Exception:
            if not committing:
                raise
            try:  # once a commit that is under way has ended
                async with get_db_session() as session:
                    await marking.lock_case(session, case[1])
                    undone = await marking.was_undone(session, case[1], now)
            except Exception as error:  # noqa: BLE001
                logger.error("Is %s undone? Not read", case[1], exc_info=error)
                why = "whether it was undone could not be read: run this again"
                return ArchivingEnd("failed", why)
            if not undone:
                raise
        return ArchivingEnd("undone", "it is a live case again")


def _without_an_undo(found: Optional[marking.CaseArchives]) -> Optional[ArchivingEnd]:
    """How this case ends without an undo, or None when its archiving can be undone."""
    if not found:
        why = "no such case in this enterprise, or it is being deleted"
        return ArchivingEnd("refused", why)
    if found.trimmed:
        why = "it is trimmed: its archive is the only copy of its content"
        return ArchivingEnd("refused", why)
    return None if found.marked else ArchivingEnd("live", "it is not archived")
