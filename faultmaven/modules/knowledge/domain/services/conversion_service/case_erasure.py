"""The case delete's eraser for runbook conversion (#1016).

A case-source conversion job keeps the case's description and root cause
verbatim in ``analysis_result``, beside its drafts and a source
``uploaded_files`` row. ``conversion_jobs.case_id`` is ``ON DELETE SET NULL``,
so without this they would outlive the case. A PUBLISHED runbook (knowledge
item) is the abstraction, not the case's text, and is kept: no foreign key
points from an item to a draft or a job, and ``conversion_drafts
.knowledge_item_id`` points the other way.

Plain SQL over the session factory, needing no ``ConversionService``, so a
failed construction of that service does not skip the erase.
"""

from typing import Any, Callable, Dict, List

from sqlalchemy import bindparam, text

_IDS = text(
    "SELECT j.id, d.id, j.source_file_id FROM conversion_jobs j "
    "LEFT JOIN conversion_drafts d ON d.conversion_id = j.id "
    "WHERE j.case_id = :case_id"
)

_SHARES = text(
    "DELETE FROM resource_shares WHERE resource_type = 'conversion_job' "
    "AND resource_id IN (SELECT id FROM conversion_jobs WHERE case_id = :case_id)"
)

_DRAFTS = text(
    "DELETE FROM conversion_drafts WHERE conversion_id IN "
    "(SELECT id FROM conversion_jobs WHERE case_id = :case_id)"
)

_JOBS = text(
    "DELETE FROM conversion_jobs WHERE case_id = :case_id RETURNING source_file_id"
)

#: How many sources one statement names: a database bounds a statement's
#: parameters, and nothing bounds a case's conversions.
_SOURCES_A_STATEMENT = 1_000

# ``source_file_id`` is ``ON DELETE RESTRICT``: a source another job still
# names stays.
_SOURCES = text(
    "DELETE FROM uploaded_files WHERE file_id IN :file_ids "
    "AND upload_source = 'conversion_source' AND case_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM conversion_jobs j "
    "WHERE j.source_file_id = uploaded_files.file_id)"
).bindparams(bindparam("file_ids", expanding=True))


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
        case = {"case_id": case_id}
        async with self.db_session_factory() as session:
            deleted = (await session.execute(_SHARES, case)).rowcount
            deleted += (await session.execute(_DRAFTS, case)).rowcount
            jobs = (await session.execute(_JOBS, case)).scalars().all()
            deleted += len(jobs)
            sources = sorted(set(jobs))
            for start in range(0, len(sources), _SOURCES_A_STATEMENT):
                some = {"file_ids": sources[start : start + _SOURCES_A_STATEMENT]}
                deleted += (await session.execute(_SOURCES, some)).rowcount
            await session.commit()
            return deleted
