"""An in-memory store for the records of a delete, for a service a test builds."""

from typing import List

from faultmaven.infrastructure.deletion_records.base import (
    Completed,
    DeletionRecord,
    IDeletionRecords,
    Subject,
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
