"""Deletion records in the deployment's own database, for a single tenant."""

from typing import Dict, List, Optional

from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.deletion_records import base
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.db_compat import dialect_insert
from faultmaven.infrastructure.persistence.models import DeletionRecordModel as Row


class DatabaseDeletionRecords(base.IDeletionRecords):
    """Reads and writes the one enterprise the session is bound to."""

    adapter = "database"

    async def write(
        self, record: base.DeletionRecord, *, session: Optional[AsyncSession] = None
    ) -> None:
        if session is None:
            await super().write(record)
        else:
            await self._insert(record, session)

    async def _write(self, record: base.DeletionRecord) -> None:
        async with get_db_session() as session:
            await self._insert(record, session)

    async def _insert(self, record: base.DeletionRecord, session: AsyncSession) -> None:
        # JSONB takes the object, SQLite's TEXT its JSON.
        jsonb = session.get_bind().dialect.name == "postgresql"
        body = record.model_dump(mode="json") if jsonb else record.model_dump_json()
        once = ["subject_kind", "subject_id", "attempt_id", "state"]
        await session.execute(
            dialect_insert(session, Row)
            .values(
                record_id=record.record_id,
                subject_kind=record.subject.kind,
                subject_id=record.subject.id,
                enterprise_id=record.subject.enterprise_id,
                attempt_id=record.attempt_id,
                state=record.state,
                created_at=record.created_at,
                ids=body,
            )
            .on_conflict_do_nothing(index_elements=once)
        )

    async def list_requested(self) -> List[base.Subject]:
        subject = (Row.subject_kind, Row.subject_id, Row.enterprise_id)
        query = select(*subject).where(Row.state == "requested").distinct()
        async with get_db_session() as session:
            rows = await session.execute(query)
            return [base.Subject(kind=k, id=i, enterprise_id=e) for k, i, e in rows]

    async def list_completed(self) -> List[base.Completed]:
        subject = (Row.subject_kind, Row.subject_id, Row.enterprise_id)
        query = select(*subject, cast(Row.ids, Text)).where(Row.state == "completed")
        found: Dict[base.Subject, base.Completed] = {}
        async with get_db_session() as session:
            for kind, id, enterprise_id, body in await session.execute(query):
                named = base.Subject(kind=kind, id=id, enterprise_id=enterprise_id)
                completed = found.setdefault(named, base.Completed(named))
                if kind == "document":
                    completed.add(body)
        return list(found.values())

    async def list_erasures(self) -> List[base.Erasure]:
        query = select(Row.subject_id, Row.state, cast(Row.ids, Text)).where(
            Row.subject_kind == "enterprise"
        )
        async with get_db_session() as session:
            return base.erasures((await session.execute(query)).tuples())
