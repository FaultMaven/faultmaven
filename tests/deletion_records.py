"""An in-memory store for the records of a delete, for a service a test builds."""

from typing import List

from faultmaven.infrastructure.deletion_records.base import (
    Completed,
    DeletionRecord,
    Erasure,
    IDeletionRecords,
    Subject,
    erasures,
)


class RecordsInMemory(IDeletionRecords):
    adapter = "database"

    def __init__(self) -> None:
        self.written: List[DeletionRecord] = []

    async def _write(self, record: DeletionRecord) -> None:
        self.written.append(record)

    async def list_requested(self) -> List[Subject]:
        return [r.subject for r in self.written if r.state == "requested"]

    async def list_completed(self) -> List[Completed]:
        return [Completed(r.subject) for r in self.written if r.state == "completed"]

    async def list_erasures(self) -> List[Erasure]:
        return erasures(
            (r.subject.id, r.state, r.model_dump_json())
            for r in self.written
            if r.subject.kind == "enterprise"
        )
