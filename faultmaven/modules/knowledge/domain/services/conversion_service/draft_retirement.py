"""Retiring drafts: deleting or discarding the drafts a deleted runbook leaves,
and releasing a case job's live-conversion claim once its last live draft goes.

A published draft keeps its row, ``verified`` and naming its knowledge item
through ``conversion_drafts.knowledge_item_id``. That key is ``ON DELETE SET
NULL``, so a draft is retired BEFORE its item's ``DELETE`` runs: afterwards
no draft names the item, and a verified draft naming nothing would stay listed
(#2369). ``KnowledgeService.delete_document`` discards it with the document's
mark, its link kept, and then deletes it, text included, with its conversion once
nothing else uses that (#3566); ``fm-reset-kb`` discards it, its text kept, and then
deletes exactly the items locked here. Each helper
writes in the caller's session and commits nothing, so the caller's rollback
undoes it with the rest of its transaction."""

from typing import Dict, Iterable, List, Tuple

from sqlalchemy import and_, delete, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.persistence.models import (
    ConversionDraftModel,
    ConversionJobModel,
    KnowledgeItemModel,
)
from faultmaven.modules.knowledge.domain.models.conversion import DraftStatus
from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
    delete_conversions,
    lock_conversions,
)


async def release_live_case_key_if_drained(
    session: AsyncSession,
    job: "ConversionJobModel",
    discarded_draft_id: str,
) -> bool:
    """Clear ``job.live_case_id`` once the job holds no more live drafts.

    The unique-index slot on ``conversion_jobs.live_case_id`` is the case's
    one live-conversion claim; it must be released in the same transaction
    as the last live draft leaving so a later regeneration can take it. The
    clearing is general (count the OTHER non-discarded drafts of this job) so
    a job carrying more than one live draft keeps the key until the last one
    is gone. No-op for jobs that never held the key (document jobs, failed
    no-draft jobs). Return whether it cleared the key."""
    if job.live_case_id is None:
        return False
    remaining_live = await session.execute(
        select(func.count())
        .select_from(ConversionDraftModel)
        .where(
            ConversionDraftModel.conversion_id == job.id,
            ConversionDraftModel.id != discarded_draft_id,
            ConversionDraftModel.status != DraftStatus.DISCARDED.value,
        )
    )
    if remaining_live.scalar_one() == 0:
        job.live_case_id = None
        return True
    return False


async def release_drained_case_keys(
    session: AsyncSession, discarded: Iterable[Tuple[str, str]]
) -> int:
    """Release the live case key of each job left with no live draft; return
    how many it released.

    ``discarded`` holds the ``(draft_id, conversion_id)`` of the drafts this
    session has just discarded. Flushed first, so the count sees every status
    flipped even where one job lost several drafts; then one release per job.
    """
    await session.flush()
    one_per_job = {job_id: draft_id for draft_id, job_id in discarded}
    released = 0
    for job_id, draft_id in one_per_job.items():
        job = await session.get(ConversionJobModel, job_id)
        if job is not None:
            released += await release_live_case_key_if_drained(session, job, draft_id)
    return released


async def release_case_keys_without_a_live_draft(session: AsyncSession) -> int:
    """Clear ``live_case_id`` on each job that holds one with no non-discarded
    draft, in one ``UPDATE``; return how many it cleared.

    ``fm-reset-kb`` runs it after its draft step, on either path, so a key an
    earlier reset left with no draft behind it is released too (#2387).
    """
    live_draft = (
        select(ConversionDraftModel.id)
        .where(
            ConversionDraftModel.conversion_id == ConversionJobModel.id,
            ConversionDraftModel.status != DraftStatus.DISCARDED.value,
        )
        .exists()
    )
    result = await session.execute(
        update(ConversionJobModel)
        .where(ConversionJobModel.live_case_id.is_not(None), ~live_draft)
        .values(live_case_id=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


async def delete_drafts_naming_item(
    session: AsyncSession, item_id: str
) -> Dict[str, List[str]]:
    """Delete the drafts naming ``item_id``, whose row the caller has locked and
    marked, and each of their conversions that nothing else uses, whole; return
    the ids of the drafts, conversions and source files that went.

    A conversion is still used while another of its drafts names an item that is
    not marked, or is not discarded and names none: a pending one, or a verified one
    an older version left. Read after the jobs are locked, in a statement of its own:
    of two deletes that share a job, the second sees what the first left."""
    draft, item = ConversionDraftModel, KnowledgeItemModel
    naming = draft.knowledge_item_id == item_id
    named = await session.execute(select(draft.conversion_id).where(naming))
    jobs = await lock_conversions(session, named.scalars())
    deleted = await session.execute(delete(draft).where(naming).returning(draft.id))
    drafts = list(deleted.scalars())
    marked = select(item.item_id).where(item.deleting_since.is_not(None))
    live = draft.status != DraftStatus.DISCARDED.value
    names = draft.knowledge_item_id
    used = await session.execute(
        select(draft.conversion_id).where(
            draft.conversion_id.in_(jobs),
            or_(and_(live, names.is_(None)), names.not_in(marked)),
        )
    )
    kept = set(used.scalars())
    ids = await delete_conversions(session, set(jobs) - kept)
    del ids["shares"]
    return {**ids, "drafts": drafts + ids["drafts"]}


async def discard_drafts_naming_item(session: AsyncSession, item_id: str) -> None:
    """Discard the drafts naming ``item_id``, whose row this transaction has just
    marked, and release their cases' keys: no list, count or ``runbook_id`` slot
    holds them from its commit on. They keep their link, by which
    :func:`delete_drafts_naming_item` finds them."""
    await discard_drafts(session, ConversionDraftModel.knowledge_item_id == item_id)


async def discard_drafts_naming_any_item(
    session: AsyncSession, items=None
) -> Tuple[List[str], List[str], int]:
    """Lock every item ``items`` matches (every item when ``None``) and
    discard the drafts naming one, ahead of deleting them (``fm-reset-kb``);
    return the locked item ids, the discarded draft ids and how many case keys
    the discard released. The caller deletes exactly those items: an item
    written after the lock was not locked and its drafts were not discarded,
    so deleting it would orphan them. A filter ``items`` is evaluated again
    once the rows are locked, and an item that no longer passes is left with
    its drafts (#2575)."""
    if items is None:
        return await _discard_drafts_naming(session, true())
    return await _discard_drafts_naming(session, items, recheck=True)


async def _discard_drafts_naming(
    session: AsyncSession, items, recheck: bool = False
) -> Tuple[List[str], List[str], int]:
    """Lock the items ``items`` matches and discard the live drafts naming
    them; return the locked item ids, the discarded draft ids and how many
    case keys their discard released.

    The items' rows are locked first (``FOR UPDATE``; SQLite has no row locks,
    and its single writer already serialises). A transaction linking a draft
    to one of them holds a key-share lock on its row until it commits, so the
    lock waits for that link and this ``UPDATE`` then sees it. Unlocked, the
    ``UPDATE`` missed it, the ``DELETE`` waited for it, and the key's ``SET
    NULL`` left it verified, naming nothing.

    Every conversion's row is locked next, in id order (``lock_conversions``): the
    reset goes on to delete drafts and to release the keys of any job.

    The text is kept, the draft leaves the drafts list, and its ``runbook_id``
    slot is freed. One statement, as no unique key bounds the drafts naming one
    item, then one key release per job. A draft already discarded is not
    counted again.

    ``recheck`` evaluates ``items`` again, in a new statement over the locked
    ids, and keeps only those that pass. PostgreSQL evaluates a filter on
    other rows in the locking statement's snapshot, rechecking only the
    locked row after a wait, so a link that committed while the lock waited
    is seen only by the next statement; once the rows are locked, no new link
    to them can commit.
    """
    locked = list(
        (
            await session.execute(
                select(KnowledgeItemModel.item_id).where(items).with_for_update()
            )
        ).scalars()
    )
    if recheck and locked:
        locked = list(
            (
                await session.execute(
                    select(KnowledgeItemModel.item_id).where(
                        KnowledgeItemModel.item_id.in_(locked), items
                    )
                )
            ).scalars()
        )
    await session.execute(
        select(ConversionJobModel.id).order_by(ConversionJobModel.id).with_for_update()
    )
    if not locked:
        return [], [], 0
    discarded, released = await discard_drafts(
        session,
        ConversionDraftModel.knowledge_item_id.in_(locked),
        knowledge_item_id=None,
    )
    return locked, discarded, released


async def discard_drafts(session: AsyncSession, which, **also) -> Tuple[List[str], int]:
    """Discard the live drafts ``which`` matches, their jobs locked first; return
    their ids and how many case keys that released. ``also`` is what else the
    ``UPDATE`` sets: naming the link of a marked item, even unchanged, is refused
    (revision 027)."""
    draft = ConversionDraftModel
    live = (which, draft.status != DraftStatus.DISCARDED.value)
    jobs = await session.execute(select(draft.conversion_id).where(*live))
    await lock_conversions(session, jobs.scalars())
    discarded = (
        await session.execute(
            update(draft)
            .where(*live)
            .values(status=DraftStatus.DISCARDED.value, **also)
            .returning(draft.id, draft.conversion_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    released = await release_drained_case_keys(session, discarded)
    await session.flush()
    return [draft_id for draft_id, _ in discarded], released
