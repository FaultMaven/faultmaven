"""The delete of an authored document, and what finishes one that stopped (#3566).

The order of a case delete (ADR-022, ``CaseService.hard_delete_case``):

1. Whether this session may delete the row. The vector collection is every
   tenant's, so nothing is cleared for a row it may not.
2. ``requested``: only that record leads the finisher to the document.
3. The LLM traces of the conversions its drafts came from (#2575), and its vectors.
4. The mark, ``deleting_since``. The database then refuses every write to the row,
   and only the trusted load (``get_by_id``) returns it.
5. The vectors again, for a write that landed in between. Not the traces: a
   conversion's last model call is before its drafts are stored.
6. One transaction: its drafts, the conversions that nothing else uses, its share
   rows, its row and ``completed``.

A failure before the mark is raised, and the document stays, without its vectors
until the next start's repair if they were cleared. After the mark nothing is raised:
``finish_delete``, or a retry, goes on at step 5. A vector write still in flight then
can leave chunks that no door serves, for the authored-orphan sweep.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional, Set
from uuid import uuid4

from sqlalchemy import delete, select, update

from faultmaven.exceptions import CommitOutcomeUnknown, ServiceException
from faultmaven.infrastructure.deletion_records.base import (
    DeletionRecord,
    DeletionRecordsError,
    FinishOutcome,
    IDeletionRecords,
    Subject,
    write_record,
)
from faultmaven.infrastructure.persistence.models import (
    KnowledgeItemModel,
    ResourceShareModel,
)
from faultmaven.models.interfaces import IKnowledgeVectorStore
from faultmaven.modules.knowledge.contracts import IConversionTraceEraser
from faultmaven.modules.knowledge.domain.services.conversion_service.draft_retirement import (
    delete_drafts_naming_item,
)
from faultmaven.modules.knowledge.domain.trace_purge import (
    TracePurge,
    conversions_naming_item,
)
from faultmaven.modules.knowledge.exceptions import DocumentDeleteUnavailable
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

_Item = KnowledgeItemModel
_MARKED = _Item.deleting_since.is_not(None)


class DeleteBatch:
    """One delete, or one bulk delete. Once the record store has refused it, that is
    not called again."""

    def __init__(
        self, eraser: Optional[IConversionTraceEraser], requested_by: Optional[str]
    ):
        self.purge = TracePurge(eraser)
        self.requested_by = requested_by
        self.records_refused = False


@dataclass
class _Attempt:
    """One attempt at one document: what its records say."""

    subject: Subject
    batch: DeleteBatch
    id: str = field(default_factory=lambda: str(uuid4()))
    cleared: Dict[str, int] = field(default_factory=dict)


class DocumentDeletionMixin:
    """The part of :class:`KnowledgeService` that deletes an authored document."""

    _db_session_factory: Any
    _vector_store: Optional[IKnowledgeVectorStore]
    _has_vector_store: bool
    _deletion_records: Optional[IDeletionRecords]

    async def _delete_authored(
        self, document_id: str, batch: DeleteBatch
    ) -> Optional[Literal["deleted", "will_finish"]]:
        """Delete the document (module docstring). ``None``, and nothing written,
        when there is no row this session may delete; ``will_finish`` when it is
        marked and this call could not confirm that the delete ended.

        Raises, for a document not known to be marked:
            DocumentDeleteUnavailable: ``requested`` was not confirmed, and nothing
                is cleared.
            CommitOutcomeUnknown: the mark's COMMIT was not answered. The finisher
                ends the delete if it landed.
            Anything a store or the database raises."""
        async with self._db_session_factory() as session:
            # Under row security ``FOR UPDATE`` takes the UPDATE policy, which
            # admits the rows the DELETE policy does.
            held = select(_Item.enterprise_id, _Item.deleting_since).with_for_update()
            found = await session.execute(held.where(_Item.item_id == document_id))
            row = found.one_or_none()
            await session.rollback()
        if row is None:
            return None
        subject = Subject(
            kind="document", id=document_id, enterprise_id=row.enterprise_id
        )
        attempt, marked = _Attempt(subject, batch), row.deleting_since is not None
        try:
            if not marked:
                self._require_vector_store()
                try:
                    await self._record(attempt, "requested")
                except DeletionRecordsError as e:
                    raise DocumentDeleteUnavailable() from e
                await self._clear_traces(attempt)
                await self._clear_vectors(attempt)
                await self._mark_deleting(document_id)
                marked = True
            await self._clear_and_delete(attempt)
        except Exception as e:
            if not marked:
                raise
            logger.error(
                f"The delete of document {document_id} is not confirmed; the "
                f"finisher ends it if it is still there: {exception_log_name(e)}",
                exc_info=e,
            )
            return "will_finish"
        return "deleted"

    async def _record(
        self, attempt: _Attempt, state: str, session: Any = None, **said: Any
    ) -> None:
        """Write one record of the attempt; raises ``DeletionRecordsError``."""
        batch = attempt.batch
        if batch.records_refused:
            raise DeletionRecordsError("An earlier record in this batch was refused")
        record = DeletionRecord(
            subject=attempt.subject,
            attempt_id=attempt.id,
            state=state,
            requested_by=batch.requested_by,
            **said,
        )
        try:
            await write_record(self._deletion_records, record, session)
        except DeletionRecordsError:
            batch.records_refused = True
            raise

    async def _clear_traces(self, attempt: _Attempt) -> None:
        """Purge the LLM traces of each conversion that made model calls and has a
        draft naming the document. The session closes before the first erase, so no
        transaction is open across the trace backend's calls."""
        purge = attempt.batch.purge
        if purge.eraser is None:
            return
        async with self._db_session_factory() as session:
            owners = await conversions_naming_item(session, attempt.subject.id)
        attempt.cleared["llm_traces"] = await purge.erase(owners)

    def _require_vector_store(self) -> None:
        if self._vector_store is None and self._has_vector_store:
            raise ServiceException("The knowledge vector store was not constructed")

    async def _clear_vectors(self, attempt: _Attempt) -> None:
        self._require_vector_store()
        if (store := self._vector_store) is not None:
            removed = await store.delete_documents_by_parent_id(attempt.subject.id)
            removed += attempt.cleared.get("knowledge_vectors", 0)
            attempt.cleared["knowledge_vectors"] = removed

    async def _mark_deleting(self, document_id: str) -> None:
        """Mark the row and commit. It updates no row when another delete has marked
        it, or has ended."""
        mark = update(_Item).where(_Item.item_id == document_id, ~_MARKED)
        now, in_doubt, landed = datetime.now(timezone.utc), False, False
        try:
            async with self._db_session_factory() as session:
                await session.execute(mark.values(deleting_since=now))
                # SQLite answers its COMMIT in-process.
                in_doubt = session.get_bind().dialect.name == "postgresql"
                await session.commit()
                landed = True
        except Exception as failure:
            if landed:
                name = exception_log_name(failure)
                logger.warning(f"{document_id} is marked; closing its session: {name}")
            elif in_doubt:
                raise CommitOutcomeUnknown(
                    f"The COMMIT marking document {document_id} failed"
                ) from failure
            else:
                raise

    async def _clear_and_delete(self, attempt: _Attempt) -> bool:
        """Steps 5 and 6; whether there was a row. The locks are taken in one order:
        the item, the jobs, the drafts, the sources."""
        await self._clear_vectors(attempt)
        document_id = attempt.subject.id
        row = (_Item.item_id == document_id, _MARKED)
        share = ResourceShareModel
        async with self._db_session_factory() as session:
            lock = select(_Item.item_id).where(*row).with_for_update()
            if (await session.execute(lock)).scalar_one_or_none() is None:
                return False
            ids = await delete_drafts_naming_item(session, document_id)
            await session.execute(
                delete(share).where(
                    share.resource_type == "knowledge_item",
                    share.resource_id == document_id,
                )
            )
            if not (await session.execute(delete(_Item).where(*row))).rowcount:
                await session.rollback()  # SQLite, which locked no row above
                return False
            await self._record(
                attempt, "completed", session, counts=attempt.cleared, ids=ids
            )
            await session.commit()
        return True

    async def marked_for_deletion(self, enterprise_id: str) -> Set[str]:
        """The enterprise's documents marked as being deleted. Filtered here: row
        security also lets a session read the platform's."""
        marked = select(_Item.item_id).where(
            _Item.enterprise_id == enterprise_id, _MARKED
        )
        async with self._db_session_factory() as session:
            return set((await session.execute(marked)).scalars())

    async def finish_delete(self, id: str, enterprise_id: str) -> FinishOutcome:
        """Finish the delete of a marked document that stopped, as
        ``infrastructure/tasks/finish_deletes.py`` asks. Raises when it could not:
        the row stays, and the next pass tries again."""
        if id not in await self.marked_for_deletion(enterprise_id):
            return "nothing"
        subject = Subject(kind="document", id=id, enterprise_id=enterprise_id)
        attempt = _Attempt(subject, DeleteBatch(None, None))
        return "finished" if await self._clear_and_delete(attempt) else "nothing"
