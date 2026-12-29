"""Deletes again every case and document whose ``completed`` is kept (ADR-022,
#3566), so that what a restored backup brought back goes.

Two rules decide how a failure ends:

1. An answer about one object is that subject's; anything else is the store's. A
   record that is missing, damaged or unparsable leaves only its own document
   unread. Any other answer, none, one that is too slow or breaks off, or a write
   that is not confirmed means that the record store cannot be used, and the pass
   ends. A body that is damaged or breaks off is read once more, and that read
   decides.
2. "Closed" and "in use" cover all that a record names, not only the row. A start
   passes a document only when no draft its records name can still be used, and a
   recorded draft that an unmarked document names stays, with its conversion.

One pass, over one subject at a time, on ``fm-finish-deletes``'s schedule and,
with ``--before-start``, before an API start. No lock: two passes at once are
safe, as a case has its tombstone, a document its row's lock, and clearing what
is not there does nothing. A subject with no ``completed`` is never touched.
"""

import logging
from collections import Counter
from typing import Iterable, Mapping, NamedTuple, Optional

from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.exceptions import walk_cause_chain
from faultmaven.infrastructure.deletion_records.base import (
    BeforeStart,
    Completed,
    DeletionRecordsError,
    IDeleteFinisher,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


class ReplayStopped(Exception):
    """The pass ended early: a store cannot be used or, before a start, a subject
    could not be closed. The text names no content."""


class Replay(NamedTuple):
    """How many subjects came to each end."""

    #: Gone from every store.
    replayed: int = 0
    #: Marked, with work in flight: left for the schedule.
    later: int = 0
    failed: int = 0


async def replay_deletes(
    listed: Iterable[Completed],
    finishers: Mapping[str, IDeleteFinisher],
    start: Optional[BeforeStart] = None,
) -> Replay:
    """One pass over what ``list_completed`` returned. ``finishers`` is keyed by the
    kind of subject; ``start``: a start waits for it. Raises only
    :class:`ReplayStopped`: any other failure is its subject's, logged and counted."""
    ends: "Counter[str]" = Counter()
    bound = get_current_enterprise_id()
    try:
        for completed in listed:
            if completed.subject.kind in finishers:
                # Every transaction from here on reads this enterprise's rows alone.
                set_current_enterprise_id(completed.subject.enterprise_id)
                ends[await _replay(completed, finishers, start)] += 1
    finally:
        set_current_enterprise_id(bound)
    return Replay(**ends)


async def _replay(
    completed: Completed,
    finishers: Mapping[str, IDeleteFinisher],
    start: Optional[BeforeStart],
) -> str:
    """How one subject ended, as a field of :class:`Replay`. It is tried twice. A
    record that was not written ends the pass. After any other failure every store is
    asked to answer: if one does not, the pass ends, and otherwise the failure is the
    subject's own."""
    kind, who = completed.subject.kind, completed.subject.id
    enterprise_id, outcome = completed.subject.enterprise_id, None
    for _ in range(2):
        try:
            outcome = await finishers[kind].replay_delete(
                who, enterprise_id, completed.ids, start
            )
            break
        except Exception as e:
            name = exception_log_name(e)
            logger.error(f"The delete of {kind} {who} was not replayed: {name}")
            # The case repository wraps it.
            if any(isinstance(c, DeletionRecordsError) for c in walk_cause_chain(e)):
                raise ReplayStopped(f"a record cannot be written: {name}") from e
        try:
            for each in finishers.values():
                await each.probe_stores(enterprise_id, start)
        except Exception as e:
            name = exception_log_name(e)
            raise ReplayStopped(f"a store cannot be used: {name}") from e
    if outcome is None:
        if start and not await _closed(finishers[kind], completed):
            raise ReplayStopped(
                f"{kind} {who} could not be closed: its row is not marked, or a draft "
                "that its records name can still be used"
            )
        return "failed"
    if completed.unread:
        logger.error(f"A record of {kind} {who} was not read: its drafts may be left")
        return "failed"
    return "later" if outcome == "later" else "replayed"


async def _closed(finisher: IDeleteFinisher, completed: Completed) -> bool:
    id = completed.subject.id
    try:
        return await finisher.is_closed(
            id, completed.subject.enterprise_id, completed.ids
        )
    except Exception as e:
        logger.error(f"{id} could not be read again: {exception_log_name(e)}")
        return False
