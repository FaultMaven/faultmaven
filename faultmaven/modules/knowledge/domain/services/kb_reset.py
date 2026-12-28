"""What ``fm-reset-kb`` deletes, in the caller's one transaction (#3566)."""

from dataclasses import dataclass
from typing import Dict, Optional, Set
from uuid import uuid4

from sqlalchemy import delete, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.deletion_records.base import (
    DeletionRecord,
    DeletionRecordsError,
    IDeletionRecords,
    Subject,
    write_record,
)
from faultmaven.infrastructure.persistence.models import (
    ConversionDraftModel,
    ConversionJobModel,
    KnowledgeItemModel,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
    delete_conversions,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.draft_retirement import (
    release_case_keys_without_a_live_draft,
)
from faultmaven.modules.knowledge.domain.services.document_deletion import (
    delete_what_hangs_on,
)
from faultmaven.utils.runbook_id import is_builtin_item_id


@dataclass
class ResetCounts:
    """What a reset deleted, and what was left (conversions, with ``all_drafts``)."""

    items: int = 0
    drafts: int = 0
    conversions: int = 0
    released_keys: int = 0
    kept_items: int = 0
    kept_drafts: int = 0
    kept_conversions: int = 0


async def delete_knowledge_base(
    session: AsyncSession,
    records: Optional[IDeletionRecords],
    *,
    purged: Optional[Set[str]],
    all_drafts: bool,
    counts: Dict[str, int],
) -> ResetCounts:
    """Delete every document with what hangs on it, and write ``completed``, holding
    ``counts``, for each authored one. With ``all_drafts``, delete every other
    conversion too, whole.

    ``purged`` names the conversions whose LLM traces were purged. Any other that made
    model calls is kept, and so is a document that a draft of one names, with all that
    names it (#2575); with ``None``, no trace backend configured, neither is. They are
    read as the documents, the conversions, then the drafts are locked
    (``lock_conversions``): from then on no draft of these can be linked to a document.

    Raises ``DeletionRecordsError`` when a record was not written: roll back."""
    item, job, draft = KnowledgeItemModel, ConversionJobModel, ConversionDraftModel
    # SQLite locks no row. Any DELETE takes its one writer lock.
    await session.execute(delete(draft).where(false()))
    lock = select(item.item_id, item.enterprise_id).order_by(item.item_id)
    documents = (await session.execute(lock.with_for_update())).all()
    lock = select(job.id, job.live_case_id, job.failure_modes_detected).order_by(job.id)
    jobs = (await session.execute(lock.with_for_update())).all()
    traced = {j.id for j in jobs if j.failure_modes_detected > 0}
    unpurged = set() if purged is None else traced - purged
    lock = select(draft.knowledge_item_id, draft.conversion_id).order_by(draft.id)
    named = (await session.execute(lock.with_for_update())).all()
    kept = {document for document, conversion in named if conversion in unpurged}

    done, gone, attempt_id = ResetCounts(), set(), str(uuid4())
    for id, enterprise_id in documents:
        if id in kept:
            continue
        # A conversion that several of them share goes with the last.
        ids = await delete_what_hangs_on(session, id)
        row = await session.execute(delete(item).where(item.item_id == id))
        done.items += row.rowcount
        done.drafts += len(ids["drafts"])
        gone.update(ids["conversions"])
        if is_builtin_item_id(id):
            continue
        try:
            record = DeletionRecord(
                subject=Subject(kind="document", id=id, enterprise_id=enterprise_id),
                attempt_id=attempt_id,
                state="completed",
                requested_by=None,
                counts=counts,
                ids=ids,
            )
            await write_record(records, record, session)
        except Exception as e:
            raise DeletionRecordsError("A record was not written") from e

    if all_drafts:
        # Only documents that stay are still named.
        used = select(draft.conversion_id).where(draft.knowledge_item_id.is_not(None))
        used = set((await session.execute(used)).scalars())
        ids = await delete_conversions(session, {j.id for j in jobs} - unpurged - used)
        done.drafts += len(ids["drafts"])
        gone.update(ids["conversions"])
    done.conversions = len(gone)
    # The keys that went with their conversions, and those of conversions that stay.
    done.released_keys = sum(j.id in gone and j.live_case_id is not None for j in jobs)
    done.released_keys += await release_case_keys_without_a_live_draft(session)

    async def left(model) -> int:
        return await session.scalar(select(func.count()).select_from(model))

    done.kept_items = await left(item)
    if all_drafts:
        done.kept_drafts, done.kept_conversions = await left(draft), await left(job)
    return done
