"""Retiring drafts: deleting or discarding the drafts a deleted runbook leaves,
and releasing a case job's live-conversion claim once its last live draft goes.

A published draft keeps its row, ``verified`` and naming its knowledge item
through ``conversion_drafts.knowledge_item_id``. That key is ``ON DELETE SET
NULL``, so a draft is retired BEFORE its item's ``DELETE`` runs: afterwards
no draft names the item, and a verified draft naming nothing would stay listed
(#2369). ``KnowledgeService.delete_document`` discards it with the document's
mark, its link kept, and then deletes it, text included, with its conversion once
nothing else uses that (#3566); ``fm-reset-kb`` deletes it the same way
(``kb_reset``). Each helper writes in the caller's session and commits nothing, so
the caller's rollback undoes it with the rest of its transaction."""

from typing import Dict, Iterable, List, Mapping, Tuple

from sqlalchemy import and_, delete, exists, func, or_, select, update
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

#: The draft names a document that is not marked.
_NAMES_UNMARKED = exists().where(
    KnowledgeItemModel.item_id == ConversionDraftModel.knowledge_item_id,
    KnowledgeItemModel.deleting_since.is_(None),
)


async def release_live_case_key_if_drained(
    session: AsyncSession,
    job: "ConversionJobModel",
    discarded_draft_id: str,
) -> None:
    """Clear ``job.live_case_id`` once the job holds no more live drafts.

    The unique-index slot on ``conversion_jobs.live_case_id`` is the case's
    one live-conversion claim; it must be released in the same transaction
    as the last live draft leaving so a later regeneration can take it. The
    clearing is general (count the OTHER non-discarded drafts of this job) so
    a job carrying more than one live draft keeps the key until the last one
    is gone. No-op for jobs that never held the key (document jobs, failed
    no-draft jobs)."""
    if job.live_case_id is None:
        return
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


async def release_drained_case_keys(
    session: AsyncSession, discarded: Iterable[Tuple[str, str]]
) -> None:
    """Release the live case key of each job left with no live draft.

    ``discarded`` holds the ``(draft_id, conversion_id)`` of the drafts this
    session has just discarded. Flushed first, so the count sees every status
    flipped even where one job lost several drafts; then one release per job.
    """
    await session.flush()
    one_per_job = {job_id: draft_id for draft_id, job_id in discarded}
    for job_id, draft_id in one_per_job.items():
        job = await session.get(ConversionJobModel, job_id)
        if job is not None:
            await release_live_case_key_if_drained(session, job, draft_id)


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
    """Delete the drafts naming ``item_id``, whose row the caller has locked, and
    their conversions (:func:`_delete_drafts`)."""
    return await _delete_drafts(
        session, ConversionDraftModel.knowledge_item_id == item_id
    )


async def delete_recorded_drafts(
    session: AsyncSession, ids: Mapping[str, Iterable[str]]
) -> None:
    """Delete the drafts and conversions that a document's ``completed`` records
    name (:func:`_delete_drafts`), but for a draft that names an unmarked document:
    it was published again, or that document waits for its own replay. A conversion
    that stays with no live draft releases its case's key, as no mark has."""
    draft = ConversionDraftModel
    recorded = draft.id.in_(ids.get("drafts", ()))
    found = await session.execute(select(draft.id, draft.conversion_id).where(recorded))
    of = {id: conversion for id, conversion in found}
    jobs = [*of.values(), *ids.get("conversions", ())]
    await lock_conversions(session, jobs)
    # A publish holds its draft, not its conversion. Wait for one in flight here, so
    # that the ``DELETE``, a later statement, sees the document it made.
    held = select(draft.id).where(recorded).order_by(draft.id).with_for_update()
    await session.execute(held)
    gone = await _delete_drafts(session, and_(recorded, ~_NAMES_UNMARKED), jobs)
    drained = [(id, of[id]) for id in gone["drafts"] if id in of]
    await release_drained_case_keys(session, drained)


async def recorded_draft_in_use(
    session: AsyncSession, ids: Mapping[str, Iterable[str]]
) -> bool:
    """Whether a draft that the records name can still be listed or published, but
    for those that :func:`delete_recorded_drafts` keeps."""
    draft = ConversionDraftModel
    live = (draft.status != DraftStatus.DISCARDED.value, ~_NAMES_UNMARKED)
    query = select(draft.id).where(draft.id.in_(ids.get("drafts", ())), *live)
    return (await session.execute(query.limit(1))).first() is not None


async def _delete_drafts(
    session: AsyncSession, which, conversions: Iterable[str] = ()
) -> Dict[str, List[str]]:
    """Delete the drafts ``which`` matches, and whole, each of their conversions and
    of ``conversions`` that nothing else uses; return the ids of the drafts,
    conversions and source files that went.

    A conversion is still used while another of its drafts names an item that is
    not marked, or is not discarded and names none: a pending one, or a verified one
    an older version left. Read after the jobs are locked, in a statement of its own:
    of two deletes that share a job, the second sees what the first left."""
    draft, item = ConversionDraftModel, KnowledgeItemModel
    named = await session.execute(select(draft.conversion_id).where(which))
    jobs = await lock_conversions(session, [*named.scalars(), *conversions])
    deleted = await session.execute(delete(draft).where(which).returning(draft.id))
    drafts = list(deleted.scalars())
    marked = select(item.item_id).where(item.deleting_since.is_not(None))
    live = draft.status != DraftStatus.DISCARDED.value
    names = draft.knowledge_item_id
    used = await session.execute(
        select(draft.conversion_id).where(
            draft.conversion_id.in_(jobs),
            # With nothing marked, ``NULL NOT IN`` the empty set is true.
            or_(
                and_(live, names.is_(None)),
                and_(names.is_not(None), names.not_in(marked)),
            ),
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


async def discard_drafts(session: AsyncSession, which) -> None:
    """Discard the live drafts ``which`` matches, their jobs locked first, and
    release their cases' keys. The ``UPDATE`` names no link: naming a marked item's,
    even unchanged, is refused (revision 027)."""
    draft = ConversionDraftModel
    live = (which, draft.status != DraftStatus.DISCARDED.value)
    jobs = await session.execute(select(draft.conversion_id).where(*live))
    await lock_conversions(session, jobs.scalars())
    discarded = (
        await session.execute(
            update(draft)
            .where(*live)
            .values(status=DraftStatus.DISCARDED.value)
            .returning(draft.id, draft.conversion_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    await release_drained_case_keys(session, discarded)
    await session.flush()
