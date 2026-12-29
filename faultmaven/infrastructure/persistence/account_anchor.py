"""The one place an account's enterprise anchor is read and moved (#1045 D8 R2).

``users.enterprise_id`` says which enterprise owns an account — exactly one, NOT
NULL (ADR-017 D3). Two callers move it — the SSO login and the operator
command — and before this module they each had their own mover with their own
rule, which is how an unscoped login came to be able to drag a company-anchored
account back onto a personal tenant. There is one rule now, it lives here, and
both callers ask it rather than restating it. ``fm-provision-service-account``
does not: it takes an account off the Standalone sentinel, which is no tenant, or,
on a single-tenant deployment, sets it to that deployment's one enterprise.

The rule, in one sentence: **an anchor may be set when it is absent, and may
only ever move toward a company enterprise**, with the one exception below.

* **absent → anything** is a *set*, not a move: nothing is being taken away.
  Under ADR-017 D3 ``users.enterprise_id`` is NOT NULL, so no persisted account
  is in this state — it is the degenerate case of an in-memory account that has
  not been anchored yet, kept because the rule has to answer for it.
* **a retired personal enterprise → a company enterprise** is the move a
  retired subject makes when a company invites them.
* **the subject's own live personal enterprise → a company enterprise** is the
  switch #1320 shipped, kept unchanged — the caller establishes "its own" from
  the untenanted subject binding and passes it in, and the rule weighs it.
* **a personal enterprise retired with ``fresh_tenant`` → this subject's own new
  personal enterprise** is the one move toward a personal tenant there is, and
  it exists because ``users.enterprise_id`` is NOT NULL (ADR-017 D3): the
  account cannot be parked at "anchored to nothing" while it waits to start
  over, so it stays on the retired enterprise and moves off it on the sign-in
  the operator authorised, in the transaction that re-points its binding
  (:func:`move_anchor_with_binding`). The retirement must have recorded
  ``fresh_tenant`` and run to completion.
* **anything else → a personal enterprise, when the anchor is already set**, is
  refused. That direction has no legitimate caller: it is what the reverse-move
  defect did, turning a half-finished re-anchor into a silent demotion back into
  a tenant the account had left.
* **an enterprise being erased → anywhere, and anything → it** is refused,
  whatever its retirement policy says: the erasure ends by deleting the accounts
  anchored to it, so none may leave it or join it once it has begun (#3569).
  :func:`move_account_anchor` asks this early, to explain a refusal; what holds
  it is asked again where ``users.enterprise_id`` is written, by the binding's
  mover here and by ``PostgreSQLUserRepository.save`` for everything else: they
  read the mark under a lock its writer waits for, held until the commit.
* **a live company enterprise → anywhere else** is refused, as it always was.
  Moving an account between companies is an operator migration, never an
  implicit consequence of an IdP claim.

Liveness and "is this a retired personal enterprise?" are read from **typed
columns** — ``enterprises.deleting_since`` and ``deleted_at``, and
``sso_personal_enterprises.retirement_state`` — never from a settings blob.
Neither table is RLS-enrolled (the enterprise IS the tenant; the subject row is
read on the unauthenticated callback before one is bound), so these reads answer
with no tenant bound, which is exactly where the login needs them.

The retirement state sits on the SUBJECT row rather than on the enterprise, and
that placement is load-bearing: the question this module answers is "was *this
account's own* personal tenant retired?", which is a fact about the subject. An
enterprise-level marker could not distinguish it from "the company that owned
this account was removed", and those two have opposite consequences for the next
sign-in.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Optional

import structlog
from sqlalchemy import select

from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import (
    EnterpriseModel,
    SSOOrgMappingModel,
    SSOPersonalEnterpriseModel,
    UserModel,
)
from faultmaven.modules.auth.contracts import RETIREMENT_POLICY_FRESH_TENANT

logger = structlog.get_logger(__name__)


class AnchorKind(str, Enum):
    """What an account's current anchor is, as the typed columns report it."""

    #: The account is anchored to nothing. May provision, may be set.
    ABSENT = "absent"
    #: A live enterprise — a company, or a personal tenant still in service.
    LIVE = "live"
    #: Soft-deleted and carrying an operator's retirement policy: a personal
    #: tenant an operator retired.
    RETIRED_PERSONAL = "retired_personal"
    #: Soft-deleted with no retirement policy: a company that was removed. Not a
    #: retirement this feature performed, and deliberately not treated as one.
    DELETED = "deleted"
    #: The anchor names an enterprise row that does not exist. A data fault, and
    #: reported as one rather than folded into "absent" — the two have different
    #: causes and different remedies.
    DANGLING = "dangling"
    #: Marked: an erasure of the tenant has begun (``deleting_since``), whether or
    #: not it is also soft-deleted or retired. Nothing moves off it or onto it.
    ERASING = "erasing"


@dataclass(frozen=True)
class AnchorState:
    """An account's anchor, resolved."""

    kind: AnchorKind
    enterprise_id: Optional[str]
    retirement_policy: Optional[str]
    #: Whether the retirement that produced this anchor RAN TO COMPLETION.
    #:
    #: The retirement's steps are ordered so each partial state is finishable,
    #: and the binding stamp lands at step 3 — before the IdP organization is
    #: deleted (4) and before its mapping row is dropped (5). The stamp alone is
    #: therefore not evidence that the run finished, and reading it as one
    #: released provisioning while the IdP organization the replacement mints
    #: **by the same derived external id** was still there: the next sign-in
    #: collided at the provider instead of resolving, for as long as the
    #: half-finished run stood.
    #:
    #: Step 5 is the last thing a retirement does, so the mapping row's absence
    #: is the completion signal — a positive, typed statement read from the
    #: database, like everything else this module decides on. Defaults True so
    #: the field says nothing about anchors that are not retirements.
    retirement_complete: bool = True

    @property
    def releases_provisioning(self) -> bool:
        """Whether an org-less login may provision a fresh personal tenant.

        Two states do, and both are **positive statements** rather than
        absences, which is what keeps the permissive answer out of reach of an
        unreadable or unexpected value:

        * **no anchor at all** — unreachable for a persisted account since
          ``users.enterprise_id`` became NOT NULL (ADR-017 D3), and kept for the
          in-memory account that has not been anchored yet;
        * **this subject's own personal tenant, retired with the
          ``fresh_tenant`` policy, by a run that COMPLETED** — the operator's
          recorded decision that this subject may start over. This is what
          replaced "clear the anchor": NOT NULL leaves no absence to mean it, so
          the release became the typed value an operator actually chose. The
          completion half is why the value alone is not enough; see
          :attr:`retirement_complete`.

        Everything else refuses — a live anchor, a dangling one, a retired
        company, and a personal retirement whose policy is ``refuse`` or was
        never recorded. A retirement that failed before it stamped its policy
        therefore refuses, which is the direction that cannot strand an
        employee in a personal tenant.
        """
        if self.kind is AnchorKind.ABSENT:
            return True
        return (
            self.kind is AnchorKind.RETIRED_PERSONAL
            and self.retirement_policy == RETIREMENT_POLICY_FRESH_TENANT
            # And the run that recorded that policy actually finished. See
            # :attr:`retirement_complete`.
            and self.retirement_complete
        )


async def read_anchor(enterprise_id: Optional[str], session: Any = None) -> AnchorState:
    """Resolve an account's anchor from the typed columns.

    With ``session``, for a caller about to write ``users.enterprise_id`` in its
    transaction: the enterprise is read from the database whatever the session
    holds, under a share lock kept until the commit, so a mark is either seen
    here or waits. SQLite has no such lock. For more than one enterprise,
    :func:`any_being_erased` first.
    """
    if not enterprise_id:
        return AnchorState(AnchorKind.ABSENT, None, None)
    # FOR SHARE, not KEY SHARE: setting the mark updates no key column.
    fresh = (
        {"populate_existing": True, "with_for_update": {"read": True}}
        if session
        else {}
    )
    async with nullcontext(session) if session else get_db_session() as session:
        enterprise = await session.get(EnterpriseModel, enterprise_id, **fresh)
        if enterprise is None:
            return AnchorState(AnchorKind.DANGLING, enterprise_id, None)
        if enterprise.deleting_since is not None:
            # Before the retirement policy, which would let the account leave.
            return AnchorState(AnchorKind.ERASING, enterprise_id, None)
        # The retirement policy is read from the SUBJECT row that owns this
        # enterprise, not from the enterprise itself. A company enterprise has
        # no such row, so ``policy`` is None for it — which is exactly the
        # distinction ``DELETED`` vs ``RETIRED_PERSONAL`` turns on.
        policy = (
            await session.execute(
                select(SSOPersonalEnterpriseModel.retirement_state).where(
                    SSOPersonalEnterpriseModel.enterprise_id == enterprise_id
                )
            )
        ).scalar_one_or_none()
        if enterprise.deleted_at is None:
            return AnchorState(AnchorKind.LIVE, enterprise_id, policy)
        kind = AnchorKind.RETIRED_PERSONAL if policy else AnchorKind.DELETED
        # The retirement's last step deletes the mapping row, so a mapping still
        # naming this enterprise means steps 4 and 5 have not both landed.
        outstanding_mapping = (
            await session.execute(
                select(SSOOrgMappingModel.provider_org_id).where(
                    SSOOrgMappingModel.enterprise_id == enterprise_id
                )
            )
        ).first()
        return AnchorState(
            kind, enterprise_id, policy, retirement_complete=outstanding_mapping is None
        )


async def any_being_erased(session: Any, *enterprise_ids: Optional[str]) -> bool:
    """Whether one of them is, read and locked as :func:`read_anchor` does in
    ``session``: in id order, as every caller has to take them."""
    marks = await session.execute(
        select(EnterpriseModel.deleting_since)
        .where(EnterpriseModel.enterprise_id.in_([e for e in enterprise_ids if e]))
        .order_by(EnterpriseModel.enterprise_id)
        .with_for_update(read=True)
    )
    return any(mark is not None for mark in marks.scalars())


def move_is_permitted(
    current: AnchorState,
    *,
    destination_is_personal: bool,
    own_live_personal: bool = False,
) -> bool:
    """The rule — **the whole rule** — as one expression with no I/O.

    ``own_live_personal`` belongs here rather than in the mover. It was a second
    guard beside this one, and that made the claim "the rule is one expression"
    false in a way a mutation exposed: forcing this function to True left the
    reverse move still refused, by the other guard, so a test that said the
    direction rule was what refused it was passing for the wrong reason.

    The one permitted move toward a personal tenant is decided here for the same
    reason: a caller that re-derived its authorisation would be a second copy.

    ``own_live_personal`` says the caller has established — from the untenanted
    subject binding, keyed on this subject — that the account's current LIVE
    anchor is its own personal tenant. That is the only way a live anchor may move, and it is
    #1320's personal→company switch. Without it a live anchor is a company
    affiliation and stays put.
    """
    if current.kind is AnchorKind.ABSENT:
        # A set, not a move.
        return True
    if destination_is_personal:
        # Exactly one anchored account may move onto a personal tenant: one
        # whose own personal tenant an operator retired with ``fresh_tenant``,
        # moving onto the replacement that retirement authorised — the state
        # that let the sign-in provision it. Every other anchored account is
        # refused: that is the reverse move, which turned a half-finished
        # re-anchor into a silent demotion.
        return current.releases_provisioning
    if current.kind is AnchorKind.RETIRED_PERSONAL:
        return True
    if current.kind is AnchorKind.LIVE:
        return own_live_personal
    # DELETED (a removed company) and DANGLING (a broken row) are not licences
    # to move: neither is evidence about where this account belongs. ERASING
    # keeps its accounts until the erasure deletes them.
    return False


async def move_account_anchor(
    users: Any,
    user: Any,
    *,
    to_enterprise_id: str,
    destination_is_personal: bool,
    own_live_personal: bool = False,
) -> bool:
    """Set or move ``user``'s anchor to ``to_enterprise_id``. True when it is there.

    ``own_live_personal`` is passed straight through to
    :func:`move_is_permitted`, which owns the rule about where an account may go.
    This function does the I/O, and refuses a retired enterprise or one being
    erased: the caller resolved it earlier, when it was live. One marked after
    this check is refused by ``users.update``, which counts as a failed write.

    Returns False without writing when the rule refuses, and also when the write
    failed, so a caller can turn either into its own refusal: False never means
    the anchor was already there. Raises nothing on either path.
    """
    current_id = getattr(user, "enterprise_id", None)
    if current_id == to_enterprise_id:
        return True

    current = await read_anchor(current_id)
    destination = await read_anchor(to_enterprise_id)
    retired = destination.kind in (
        AnchorKind.DELETED,
        AnchorKind.RETIRED_PERSONAL,
        AnchorKind.ERASING,
    )
    if retired or not move_is_permitted(
        current,
        destination_is_personal=destination_is_personal,
        own_live_personal=own_live_personal,
    ):
        logger.warning(
            "account_anchor_move_refused",
            user_id=getattr(user, "user_id", None),
            from_kind=current.kind.value,
            to_kind=destination.kind.value,
            destination_is_personal=destination_is_personal,
            own_live_personal=own_live_personal,
        )
        return False

    user.enterprise_id = to_enterprise_id
    try:
        await users.update(user)
    except Exception:
        # Refuse rather than proceed on an in-memory change: every later step
        # would act on an anchor the database does not hold.
        logger.exception(
            "account_anchor_move_failed", user_id=getattr(user, "user_id", None)
        )
        user.enterprise_id = current_id
        return False
    logger.info(
        "account_anchor_moved",
        user_id=getattr(user, "user_id", None),
        from_kind=current.kind.value,
        to_enterprise_id=to_enterprise_id,
    )
    return True


async def move_anchor_with_binding(
    session: Any, *, provider: str, provider_user_id: str, to_enterprise_id: str
) -> bool:
    """Move the subject's account onto the personal tenant its binding is about
    to name, in the caller's transaction.

    Re-pointing the binding uses up the ``fresh_tenant`` permission, so a move
    made after that commit could never be authorised again. The account is read
    here, locked, and both enterprises, share-locked, because the sign-in's own
    check was made before this transaction began.

    True when the binding may be written: the account is on that tenant, or the
    subject has none yet and sign-up will create it there. False when the
    account must stay where it is; the caller must then roll back.
    """
    account = (
        await session.execute(
            select(UserModel)
            .where(
                UserModel.sso_provider == provider,
                UserModel.sso_provider_id == provider_user_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if account is None or account.enterprise_id == to_enterprise_id:
        return True

    erasing = await any_being_erased(session, account.enterprise_id, to_enterprise_id)
    current = await read_anchor(account.enterprise_id, session)
    may_sign_in = account.is_active and account.deleted_at is None
    permitted = not erasing and move_is_permitted(current, destination_is_personal=True)
    if not (may_sign_in and permitted):
        logger.warning(
            "account_anchor_move_refused",
            user_id=account.user_id,
            from_kind=current.kind.value,
            destination_is_personal=True,
            may_sign_in=may_sign_in,
        )
        return False

    account.enterprise_id = to_enterprise_id
    account.updated_at = datetime.now(UTC)
    logger.info(
        "account_anchor_moved",
        user_id=account.user_id,
        from_kind=current.kind.value,
        to_enterprise_id=to_enterprise_id,
    )
    return True


async def accounts_anchored_to(enterprise_id: str) -> list[str]:
    """The ids of every account anchored to ``enterprise_id``.

    Addressed by the **enterprise**, not by an IdP subject, so a retirement can
    find the accounts whose tokens it has to revoke from the enterprise id
    alone, however the tenant was addressed. That is what makes the step
    resumable after an interrupted run.
    """
    async with get_db_session() as session:
        rows = await session.execute(
            select(UserModel.user_id).where(UserModel.enterprise_id == enterprise_id)
        )
        return [row[0] for row in rows.all()]
