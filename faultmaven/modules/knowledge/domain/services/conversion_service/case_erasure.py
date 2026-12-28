"""Deleting runbook conversions: the helper every delete of one shares
(:func:`delete_conversions`), and the case delete's eraser (#1016).

A case-source conversion job keeps the case's description and root cause
verbatim in ``analysis_result``, beside its drafts and a source
``uploaded_files`` row. ``conversion_jobs.case_id`` is ``ON DELETE SET NULL``,
so without this they would outlive the case. A PUBLISHED runbook (knowledge
item) is the abstraction, not the case's text, and is kept: no foreign key
points from an item to a draft or a job, and ``conversion_drafts
.knowledge_item_id`` points the other way.

SQL over the session factory, needing no ``ConversionService``, so a
failed construction of that service does not skip the erase.
"""

from typing import Any, Callable, Dict, Iterable, List

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.persistence.models import ConversionJobModel

_IDS = text(
    "SELECT j.id, d.id, j.source_file_id FROM conversion_jobs j "
    "LEFT JOIN conversion_drafts d ON d.conversion_id = j.id "
    "WHERE j.case_id = :case_id"
)

_OF_CASE = text("SELECT id FROM conversion_jobs WHERE case_id = :case_id")

_NAMED = bindparam("ids", expanding=True)

# SQLite has no row locks, and its dialect leaves ``FOR UPDATE`` out.
_LOCK_JOBS = (
    select(ConversionJobModel.id)
    .where(ConversionJobModel.id.in_(_NAMED))
    .order_by(ConversionJobModel.id)
    .with_for_update()
)

_SHARES = text(
    "DELETE FROM resource_shares WHERE resource_type = 'conversion_job' "
    "AND resource_id IN :ids RETURNING share_id"
).bindparams(_NAMED)

_DRAFTS = text(
    "DELETE FROM conversion_drafts WHERE conversion_id IN :ids RETURNING id"
).bindparams(_NAMED)

_JOBS = text(
    "DELETE FROM conversion_jobs WHERE id IN :ids RETURNING source_file_id"
).bindparams(_NAMED)

#: How many ids one statement names: a database bounds a statement's
#: parameters, and nothing bounds a case's conversions.
_IDS_A_STATEMENT = 1_000

# ``source_file_id`` is ``ON DELETE RESTRICT``: a source another job still
# names stays.
_SOURCES = text(
    "DELETE FROM uploaded_files WHERE file_id IN :ids "
    "AND upload_source = 'conversion_source' AND case_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM conversion_jobs j "
    "WHERE j.source_file_id = uploaded_files.file_id) RETURNING file_id"
).bindparams(_NAMED)


async def _each(session: AsyncSession, statement: Any, ids: List[str]) -> List[str]:
    """Run ``statement`` over ``ids``, ``_IDS_A_STATEMENT`` at a time."""
    found: List[str] = []
    for start in range(0, len(ids), _IDS_A_STATEMENT):
        some = {"ids": ids[start : start + _IDS_A_STATEMENT]}
        found += (await session.execute(statement, some)).scalars()
    return found


async def lock_conversions(
    session: AsyncSession, conversion_ids: Iterable[str]
) -> List[str]:
    """Lock the conversion jobs, in id order, and return the ids of those there.

    Every transaction that locks or writes two or more of knowledge items, jobs
    and drafts takes them in that order, so none waits in a circle. One that writes
    a draft and then its job (to release a case's key) locks the job here first."""
    return await _each(session, _LOCK_JOBS, sorted(set(conversion_ids)))


async def delete_conversions(
    session: AsyncSession, conversion_ids: Iterable[str]
) -> Dict[str, List[str]]:
    """Delete the conversion jobs, their share rows, their drafts and their source
    upload rows in the caller's transaction; return the ids of each. The jobs are
    locked first (:func:`lock_conversions`)."""
    jobs = await lock_conversions(session, conversion_ids)
    shares = await _each(session, _SHARES, jobs)
    drafts = await _each(session, _DRAFTS, jobs)
    files = await _each(session, _JOBS, jobs)
    sources = await _each(session, _SOURCES, sorted(set(files)))
    return {
        "shares": shares,
        "conversions": jobs,
        "drafts": drafts,
        "source_files": sources,
    }


class RunbookConversionEraser:
    """Deletes the case's conversion jobs, their share rows, their drafts and
    their source upload rows, in ONE transaction. Returns the number of rows
    deleted."""

    store_name = "runbook_conversion"

    def __init__(self, db_session_factory: Callable[[], Any]):
        self.db_session_factory = db_session_factory

    async def ids_of_case(self, case_id: str) -> Dict[str, List[str]]:
        """The ids of the case's conversions, their drafts and their source
        files, as its deletion record names them; empty when there are none."""
        async with self.db_session_factory() as session:
            rows = (await session.execute(_IDS, {"case_id": case_id})).fetchall()
        names = ("conversions", "drafts", "source_files")
        return {
            name: sorted({id for id in column if id is not None})
            for name, column in zip(names, zip(*rows))
        }

    async def erase_case(self, case_id: str, enterprise_id: str) -> int:
        async with self.db_session_factory() as session:
            jobs = (await session.execute(_OF_CASE, {"case_id": case_id})).scalars()
            deleted = await delete_conversions(session, jobs)
            await session.commit()
            return sum(map(len, deleted.values()))
