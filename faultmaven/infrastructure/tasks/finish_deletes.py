"""Finishes the deletes that stopped after their mark (ADR-022, #3566).

A record names the subjects to ask about; the mark in the database decides. A
case delete sets one (``CaseService.hard_delete_case``), and so does an authored
document's (``KnowledgeService.delete_document``).

With the records in the deployment's own database (a single tenant), the API
runs the passes (:func:`start_finishing_deletes`), except under
``SKIP_SERVICE_CHECKS``. With the object store it holds no key that can list
them, and ``fm-finish-deletes`` runs one pass.
"""

import asyncio
import logging
from collections import Counter, defaultdict
from typing import Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.infrastructure.deletion_records.base import (
    IDeleteFinisher,
    IDeletionRecords,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: Between two passes in the API.
INTERVAL_SECONDS = 300


class Pass(NamedTuple):
    """How many of the subjects asked about came to each end."""

    finished: int = 0
    later: int = 0
    nothing: int = 0
    failed: int = 0


async def finish_deletes(
    records: IDeletionRecords, finishers: Mapping[str, IDeleteFinisher]
) -> Pass:
    """One pass: finish every marked delete that a ``requested`` names.

    ``finishers`` is keyed by the kind of subject; a kind without one is passed
    over. Raises only when the records cannot be listed: a subject or an
    enterprise that fails is logged and counted, and the pass goes on."""
    asked: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for subject in await records.list_requested():
        if subject.kind in finishers:
            asked[subject.enterprise_id, subject.kind].add(subject.id)
    ends: "Counter[str]" = Counter()
    bound = get_current_enterprise_id()
    try:
        for (enterprise_id, kind), ids in asked.items():
            # Every transaction from here on reads this enterprise's rows alone.
            set_current_enterprise_id(enterprise_id)
            ends.update(await _finish(finishers[kind], kind, enterprise_id, ids))
    finally:
        set_current_enterprise_id(bound)
    return Pass(**ends)


async def _finish(
    finisher: IDeleteFinisher, kind: str, enterprise_id: str, ids: Set[str]
) -> List[str]:
    """How each of one enterprise's subjects ended, as a field of :class:`Pass`."""
    try:
        marked = ids & await finisher.marked_for_deletion(enterprise_id)
    except Exception as e:
        name = exception_log_name(e)
        logger.error(f"The marks of enterprise {enterprise_id} were not read: {name}")
        return ["failed"] * len(ids)
    ends = ["nothing"] * len(ids - marked)
    for id in sorted(marked):
        try:
            ends.append(await finisher.finish_delete(id, enterprise_id))
        except Exception as e:
            name = exception_log_name(e)
            logger.error(f"The delete of {kind} {id} was not finished: {name}")
            ends.append("failed")
    return ends


async def _finish_forever(
    records: IDeletionRecords, finishers: Mapping[str, IDeleteFinisher]
) -> None:
    while True:
        try:
            done = await finish_deletes(records, finishers)
            if done.finished or done.later or done.failed:
                logger.info(f"Marked deletes: {done}")
        except Exception as e:
            logger.error(f"The deletes were not listed: {exception_log_name(e)}")
        await asyncio.sleep(INTERVAL_SECONDS)


def start_finishing_deletes(
    records: Optional[IDeletionRecords], finishers: Mapping[str, IDeleteFinisher]
) -> Optional["asyncio.Task[None]"]:
    """Run a pass now and every ``INTERVAL_SECONDS`` on the running loop, when
    the records are in the deployment's own database; else ``None``."""
    if records is None or records.adapter != "database":
        return None
    return asyncio.get_running_loop().create_task(_finish_forever(records, finishers))
