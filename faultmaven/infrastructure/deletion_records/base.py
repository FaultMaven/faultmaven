"""The record of a delete, one shape in every store, and the port that writes it."""

import asyncio
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Annotated,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Set,
    Tuple,
    Union,
)
from uuid import uuid4

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.utils.exception_name import exception_log_name

#: An id, and a safe part of an object key. With no separator, space, dot or @,
#: it cannot be a path, a file name with an extension, an email address or a
#: title of several words. A single word can still pass.
ID = r"[A-Za-z0-9_-]{1,128}"
Id = Annotated[str, Field(strict=True, pattern=f"^{ID}$")]
Utc = Annotated[AwareDatetime, AfterValidator(lambda t: t.astimezone(timezone.utc))]


class _Value(BaseModel):
    # A refused value, which may be content, is not in the error's text (str and
    # repr). The error object still holds it: errors() and json() return it. A
    # refused dictionary key or field name, which code writes, is in the text.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class Subject(_Value):
    #: An enterprise's ``id`` is its ``enterprise_id``.
    kind: Literal["case", "document", "enterprise"]
    id: Id
    enterprise_id: Id


class DeletionRecord(_Value):
    """One state of one attempt at deleting one subject: ids and numbers only."""

    record_id: Id = Field(default_factory=lambda: str(uuid4()))
    subject: Subject
    attempt_id: Id
    state: Literal["requested", "completed"]
    created_at: Utc = Field(default_factory=lambda: datetime.now(timezone.utc))
    requested_by: Optional[Id]  # an account id
    counts: Dict[Id, Annotated[int, Field(strict=True, ge=0)]] = {}  # per store
    ids: Dict[Id, List[Id]] = {}


@dataclass
class Completed:
    """A subject with a ``completed``, and what the records of a document name."""

    subject: Subject
    ids: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    #: One of those records could not be read, so ``ids`` may lack some.
    unread: bool = False

    def add(self, body: Union[str, bytes, None]) -> None:
        """Take the ids of one record; ``None``: it is missing or damaged."""
        try:
            record = DeletionRecord.model_validate_json(body)
        except ValueError:
            self.unread = True
            return
        for name, ids in record.ids.items():
            self.ids[name].update(ids)


@dataclass
class Erasure(Completed):
    """An enterprise with a record of either state, and what all of them name:
    ``accounts``, and ``invitations-<enterprise id>`` in other enterprises."""

    completed: bool = False


def erasures(
    records: Iterable[Tuple[str, str, Union[str, bytes, None]]],
) -> List[Erasure]:
    """The enterprises of ``records``, each its enterprise, its state and its body."""
    found: Dict[str, Erasure] = {}
    for id, state, body in records:
        subject = Subject(kind="enterprise", id=id, enterprise_id=id)
        erasure = found.setdefault(id, Erasure(subject))
        erasure.completed |= state == "completed"
        erasure.add(body)
    return list(found.values())


class DeletionRecordsError(Exception):
    """The store did not confirm a write, has no key pair to list with, or did not
    list the whole bucket. Listing may also raise the client's or the database's
    own error.

    An unconfirmed write may have landed. Write the same attempt and state
    again: the first one stored stays, and the repeat counts as written."""


class LastWrite(NamedTuple):
    at: Optional[datetime] = None
    outcome: Optional[Literal["written", "unconfirmed"]] = None


class IDeletionRecords(ABC):
    """Writes a record once and never over another; lists what was requested, and
    what was completed."""

    adapter: Literal["database", "object_store"]
    #: This process's last write that did not join a caller's transaction.
    last_write = LastWrite()

    async def write(
        self, record: DeletionRecord, *, session: Optional[AsyncSession] = None
    ) -> None:
        """Returns once the record is stored; raises ``DeletionRecordsError``.

        ``session``: the caller's transaction, for an adapter that can join it.
        The record is then stored when the caller commits, and a database error
        reaches the caller as itself."""
        outcome: Literal["written", "unconfirmed"] = "unconfirmed"
        try:
            await self._write(record)
            outcome = "written"
        except DeletionRecordsError:
            raise
        except Exception as e:
            name = exception_log_name(e)
            raise DeletionRecordsError(f"A record was not confirmed: {name}") from e
        finally:
            self.last_write = LastWrite(datetime.now(timezone.utc), outcome)

    @abstractmethod
    async def _write(self, record: DeletionRecord) -> None: ...

    @abstractmethod
    async def list_requested(self) -> List[Subject]:
        """Every subject with a ``requested``, once. Its delete may be finished,
        or never have been marked: the mark in the database decides. A
        ``completed`` does not leave a subject out, as the commit after it can
        fail. Raises when the store cannot be read to the end."""

    @abstractmethod
    async def list_completed(self) -> List[Completed]:
        """Every subject with a ``completed``, once. The records of a document are
        read for the ids they name; one that is missing, damaged or unparsable marks
        its subject ``unread``. Raises when the store cannot be read to the end."""

    @abstractmethod
    async def list_erasures(self) -> List[Erasure]:
        """Every enterprise with a record, once, its records read as a document's
        are. Raises when the store cannot be read to the end."""


#: How long a delete waits for one of its records. ``completed`` holds the row's
#: transaction open meanwhile, and the application's database role ends an idle
#: one at 60 seconds.
RECORD_WRITE_SECONDS = 30


async def write_record(
    records: Optional[IDeletionRecords],
    record: DeletionRecord,
    session: Optional[AsyncSession] = None,
) -> None:
    """Write one record within ``RECORD_WRITE_SECONDS``."""
    if records is None:
        raise DeletionRecordsError("No store for deletion records was composed")
    bound = asyncio.timeout(RECORD_WRITE_SECONDS)
    try:
        async with bound:
            await records.write(record, session=session)
    except TimeoutError:
        if not bound.expired():  # the database's own
            raise
        raise DeletionRecordsError("A record was not confirmed") from None


#: ``later``: work on the subject is in flight, or another delete of it runs.
#: ``nothing``: the subject is gone, or is not marked.
FinishOutcome = Literal["finished", "later", "nothing"]


#: How long a store call may take before a start.
STORE_CALL_SECONDS = 30


@dataclass
class BeforeStart:
    """What the replays that one start waits for share."""

    store_seconds: float = STORE_CALL_SECONDS
    #: The cases whose LLM traces were not cleared. The first failure of the trace
    #: store ends the calls to it, so it holds up no start.
    kept_traces: Set[str] = field(default_factory=set)


class IDeleteFinisher(Protocol):
    """Finishes the marked deletes of one kind of subject, and replays the
    completed ones that a restore undid. ``start``: a start waits for this."""

    async def marked_for_deletion(self, enterprise_id: str) -> Set[str]:
        """The ids of the enterprise's marked subjects, in one query."""
        ...

    async def finish_delete(self, id: str, enterprise_id: str) -> FinishOutcome:
        """Finish one delete, if the subject is marked. Raises when it could not."""
        ...

    async def replay_delete(
        self,
        id: str,
        enterprise_id: str,
        ids: Mapping[str, Set[str]],
        start: Optional[BeforeStart] = None,
    ) -> FinishOutcome:
        """Delete again a subject that has a ``completed``: mark its row, if there
        is one, and finish that delete; else clear its stores. Then delete what
        ``ids``, from its records, names. ``nothing``: there was no row. Raises
        when it could not."""
        ...

    async def probe_stores(
        self, enterprise_id: str, start: Optional[BeforeStart] = None
    ) -> None:
        """Ask every store but the LLM traces to clear a subject that does not
        exist. Raises when one does not answer."""
        ...

    async def is_closed(
        self, id: str, enterprise_id: str, ids: Mapping[str, Set[str]]
    ) -> bool:
        """Whether the subject's row is marked or gone, and no draft that ``ids``
        names can still be used, but for one that a live document names."""
        ...
