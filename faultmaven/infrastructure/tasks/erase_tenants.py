"""Erases the personal tenants that a deletion record names (ADR-022, #3569).

``fm-erase-tenant`` writes ``requested`` and sets the mark. The passes here, on
``fm-finish-deletes``'s schedule, do the rest. Every step repeats safely, and a pass
starts at the first:

1. Close: mark the tenant, then revoke the tokens of every account anchored to it. A
   revocation that fails ends the pass, as nothing else stops a token minted before
   the mark. A record is void, and nothing of the enterprise is touched or waited for,
   when that is not a personal tenant, or when its id is not exactly the record's.
2. Wait until the mark is ``SETTLED`` old, for work in flight, and until the same
   person's older tenants are gone: a case there names this tenant's account.
3. Delete its cases, then its documents, each as its own kind's delete does.
4. Clear what is stored by enterprise or by account, but for an account that is now
   anchored to another enterprise. A pass that still found something leaves the rest
   to the next: finding nothing is the proof.
5. Delete the organization and the users at the identity provider.
6. Delete the enterprise's row, which takes the rest of the database with it, in the
   transaction that writes ``completed``.

A record that names an account by what is no account id fails the pass after the first
step. An account goes only if a record names it: one that a restore brought back waits,
with the tenant closed, for the command to name it. A tenant whose row is gone has its
stores cleared again, as a restore may have filled them. If no record is ``completed``,
a restore took the row: steps 5 and 6 find no one to delete, and its line says so. No
lock: two passes at once are safe.
"""

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Awaitable,
    Callable,
    Collection,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
)
from uuid import uuid4

from sqlalchemy import ColumnElement, delete, func, or_, select

from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.infrastructure.deletion_records.base import (
    BeforeStart,
    DeletionRecord,
    Erasure,
    IDeleteFinisher,
    IDeletionRecords,
    write_record,
)
from faultmaven.infrastructure.persistence.account_anchor import accounts_anchored_to
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import (
    CaseModel,
    ConversionJobModel,
    EnterpriseModel,
    KnowledgeItemModel,
    SSOOrgMappingModel,
    TeamInvitationModel,
    UserModel,
)
from faultmaven.infrastructure.persistence.tenant_bootstrap import PROVIDER
from faultmaven.modules.auth.domain.personal_tenant import personal_key_of_slug
from faultmaven.modules.auth.domain.services.team_service import (
    normalize_invitation_email,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

SETTLED = timedelta(hours=1)
#: The form of every account's id, ``str(uuid4())``. Another name could be a part of
#: any session's key.
_ACCOUNT_ID = re.compile("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
#: The key of a record's ``ids`` for another enterprise's invitations, before its id.
_INVITATIONS = "invitations-"


class End(NamedTuple):
    """How a pass left one tenant: ids and literals only."""

    text: str
    failed: bool = False


_CLOSED, _GONE = End("closed"), End("gone")
_VOID = End("refused: not a personal tenant, so its record is void", failed=True)
_WENT = End("later: its row went during the pass")
_UNENDED = End(
    "its row was gone before the erasure ended: the identity provider and the "
    "invitations elsewhere were not reached"
)


@dataclass
class Erasers:
    """What a pass works with. ``traces`` is ``None`` when the deployment records
    none. Any other ``None`` could not be constructed, and fails the pass."""

    records: Optional[IDeletionRecords]
    deletes: Mapping[str, IDeleteFinisher]
    traces: Any
    vectors: Any
    files: Any
    sessions: Any
    provider: Any


def mark_erasing(tenant: EnterpriseModel) -> None:
    """Close ``tenant``. The caller holds its row's lock and writes no account in that
    transaction: a writer of one locks the enterprise second, and would deadlock."""
    now = datetime.now(timezone.utc)
    tenant.deleting_since = tenant.deleting_since or now
    tenant.deleted_at = tenant.deleted_at or now


async def close_tenants(
    erasures: List[Erasure],
    revoke: Callable[[str], Awaitable[Any]],
    start: Optional[BeforeStart] = None,
) -> Dict[str, End]:
    """Step 1 for each tenant, by id. ``start``: a start waits for it, and a void
    record does not stop it."""
    ends = {}
    for erasure in erasures:
        id = erasure.subject.id
        try:
            async with asyncio.timeout(start.store_seconds if start else None):
                end = await _close(erasure, revoke)
            ends[id] = End(end.text) if start else end
        except Exception as e:
            ends[id] = _failed(id, "close", e)
    return ends


async def _close(erasure: Erasure, revoke: Callable[[str], Awaitable[Any]]) -> End:
    id, row = erasure.subject.id, EnterpriseModel
    async with get_db_session() as session:
        # Without the lock, which any writer in the enterprise can hold up, and
        # without case, as the traces' store compares.
        alike = func.lower(row.enterprise_id) == func.lower(id)
        found = await session.execute(select(row.enterprise_id, row.slug).where(alike))
        slugs = {row_id: slug for row_id, slug in found.all()}
        if slugs and personal_key_of_slug(slugs.get(id, "")) is None:
            return _VOID
        tenant = await session.get(EnterpriseModel, id, with_for_update=True)
        if tenant is None:
            return _GONE if erasure.completed else _UNENDED
        if personal_key_of_slug(tenant.slug) is None:
            return _VOID
        mark_erasing(tenant)
    for account in await accounts_anchored_to(id):
        await revoke(account)
    return _CLOSED


def _failed(id: str, step: str, error: Exception) -> End:
    name = exception_log_name(error)
    logger.error(f"The erasure of enterprise {id} failed at {step}: {name}")
    return End(f"failed at {step}: {name}", failed=True)


async def erase_tenants(
    erasures: List[Erasure], closed: Mapping[str, End], by: Erasers
) -> Dict[str, End]:
    """The other steps, for each tenant that is closed or has no row."""
    ends, bound = dict(closed), get_current_enterprise_id()
    try:
        for erasure in erasures:
            id = erasure.subject.id
            if closed[id] not in (_CLOSED, _GONE, _UNENDED):
                continue
            # Every transaction from here on reads this enterprise's rows alone.
            set_current_enterprise_id(id)
            end = await _Erasing(erasure, by).run(closed[id])
            if erasure.unread:
                end = End(f"{end.text}; a record of it could not be read", failed=True)
            ends[id] = end
    finally:
        set_current_enterprise_id(bound)
    return ends


class _Erasing:
    """One tenant's pass. A step returns ``None`` to go on, or how the pass ends."""

    def __init__(self, erasure: Erasure, by: Erasers) -> None:
        self.id, self.erasure, self.by = erasure.subject.id, erasure, by
        self.named = erasure.ids["accounts"]

    async def run(self, closed: End) -> End:
        if not all(map(_ACCOUNT_ID.fullmatch, self.named)):
            return End(
                "failed: a record names an account by no account id", failed=True
            )
        needed = ("vectors", "files", "sessions", "provider")
        if missing := [name for name in needed if getattr(self.by, name) is None]:
            return End(f"failed: not constructed: {', '.join(missing)}", failed=True)
        steps = [self._wait, self._subjects, self._stores, self._idp, self._finish]
        for step in steps if closed == _CLOSED else [self._replay]:
            try:
                if end := await step():
                    return end
            except Exception as e:
                return _failed(self.id, step.__name__.strip("_"), e)
        return End("erased") if closed == _CLOSED else closed

    async def _wait(self) -> Optional[End]:
        row, settled = EnterpriseModel, datetime.now(timezone.utc) - SETTLED
        async with get_db_session() as session:
            tenant = select(row.slug, row.created_at, row.deleting_since < settled)
            own = await session.execute(tenant.where(row.enterprise_id == self.id))
            if (found := own.first()) is None:
                return _WENT
            slug, created_at, is_settled = found
            older = select(func.count()).where(
                row.slug == slug, row.created_at < created_at
            )
            waits = bool(await session.scalar(older))
        if not is_settled:
            return End("later: closed less than an hour ago")
        return End("later: the person's older tenant goes first") if waits else None

    async def _subjects(self) -> Optional[End]:
        ends: "Counter[str]" = Counter()
        for kind, key in (
            ("case", CaseModel.case_id),
            ("document", KnowledgeItemModel.item_id),
        ):
            async with get_db_session() as session:
                # Row security also shows the documents every enterprise reads.
                own = select(key).where(key.class_.enterprise_id == self.id)
                ids = list(await session.scalars(own))
            for id in ids:
                try:
                    delete_again = self.by.deletes[kind].replay_delete
                    ends[await delete_again(id, self.id, {})] += 1
                except Exception as e:
                    name = exception_log_name(e)
                    logger.error(f"The {kind} {id} was not erased: {name}")
                    ends["failed"] += 1
        if failed := ends["failed"]:
            return End(f"failed: {failed} of its cases and documents", failed=True)
        return End("later: a case is in use") if ends["later"] else None

    async def _stores(self) -> Optional[End]:
        traces = self.by.traces
        found = await traces.erase_enterprise(self.id) if traces else 0
        found += await self._restorable()
        return End("later: its stores still held something") if found else None

    async def _restorable(self) -> int:
        """Clear the stores that have a backup; how much was found."""
        stamp = {"enterprise_id": self.id}
        chunks = await self.by.vectors.list_chunk_ids_by_parent(stamp)
        ids = [id for of_one in chunks.values() for id in of_one]
        found = len(await self.by.vectors.delete_chunk_ids(ids, stamp)) if ids else 0
        found += await self.by.files.erase_enterprise(self.id)
        user = UserModel
        moved = select(user.user_id).where(
            user.user_id.in_(self.named), user.enterprise_id != self.id
        )
        async with get_db_session() as session:
            still_its = self.named - set(await session.scalars(moved))
        for account in still_its:
            found += await self.by.sessions.erase_user(account)
        return found

    async def _idp(self) -> Optional[End]:
        mapping, user = SSOOrgMappingModel, UserModel
        async with get_db_session() as session:
            organizations = await session.scalars(
                select(mapping.provider_org_id).where(
                    mapping.enterprise_id == self.id, mapping.provider == PROVIDER
                )
            )
            own = select(user).where(user.enterprise_id == self.id)
            accounts, organizations = await session.scalars(own), organizations.all()
            self.accounts = accounts.all()
        if {a.user_id for a in self.accounts} - self.named:
            return End("later: an account no record names: run fm-erase-tenant again")
        provider = self.by.provider
        for organization in organizations:
            retire = provider.retire_personal_organization
            await asyncio.to_thread(retire, provider_org_id=organization)
        for account in self.accounts:
            if account.sso_provider == PROVIDER and account.sso_provider_id:
                who = account.sso_provider_id
                await asyncio.to_thread(provider.delete_user, provider_user_id=who)
        return None

    async def _finish(self) -> Optional[End]:
        invited = await invitations_elsewhere(self.accounts, [self.id])
        user = UserModel
        async with get_db_session() as session:
            row = await session.get(EnterpriseModel, self.id, with_for_update=True)
            if row is None:
                return _WENT
            own = select(user.user_id).where(user.enterprise_id == self.id)
            anchored = set(await session.scalars(own))
            left = bool(anchored - self.named)
            for model in (CaseModel, KnowledgeItemModel):
                has = select(func.count()).where(model.enterprise_id == self.id)
                left |= bool(await session.scalar(has))
            if left:
                return End("later: something of it was added meanwhile")
            # A conversion holds its source file, which the enterprise's row takes.
            for model in (ConversionJobModel, EnterpriseModel):
                await session.execute(
                    delete(model).where(model.enterprise_id == self.id)
                )
            ids = {f"{_INVITATIONS}{other}": found for other, found in invited.items()}
            record = DeletionRecord(
                subject=self.erasure.subject,
                attempt_id=uuid4().hex,
                state="completed",
                requested_by=None,
                ids={"accounts": sorted(anchored), **ids},
            )
            await write_record(self.by.records, record, session)
        return None

    async def _replay(self) -> Optional[End]:
        """The row is gone. The traces' store has no backup, so a ``completed`` means
        that they are gone too."""
        if self.by.traces and not self.erasure.completed:
            await self.by.traces.erase_enterprise(self.id)
        await self._restorable()
        for name, ids in self.erasure.ids.items():
            if name.startswith(_INVITATIONS):
                other, row = name.removeprefix(_INVITATIONS), TeamInvitationModel
                set_current_enterprise_id(other)
                named = delete(row).where(row.invitation_id.in_(ids))
                async with get_db_session() as session:
                    await session.execute(named.where(row.enterprise_id == other))
        return None


async def invitations_elsewhere(
    people: Collection[UserModel], own: Collection[str]
) -> Dict[str, List[str]]:
    """The invitations addressed to ``people``, by enterprise, in all but ``own``."""
    row = TeamInvitationModel
    addressed = or_(
        row.email.in_([normalize_invitation_email(person.email) for person in people]),
        row.invited_user_id.in_([person.user_id for person in people]),
    )
    return await elsewhere(row.invitation_id, addressed, own) if people else {}


async def elsewhere(
    key: Any, where: ColumnElement[bool], own: Collection[str]
) -> Dict[str, List[str]]:
    """The ``key`` of the rows that ``where`` matches, by enterprise, in every one but
    ``own``: read one at a time, as row security shows no two."""
    enterprise, found = EnterpriseModel.enterprise_id, {}
    async with get_db_session() as session:
        others = list(
            await session.scalars(select(enterprise).where(enterprise.not_in(own)))
        )
    bound = get_current_enterprise_id()
    try:
        for other in others:
            set_current_enterprise_id(other)
            async with get_db_session() as session:
                matching = select(key).where(key.class_.enterprise_id == other, where)
                if ids := list(await session.scalars(matching)):
                    found[other] = ids
    finally:
        set_current_enterprise_id(bound)
    return found
