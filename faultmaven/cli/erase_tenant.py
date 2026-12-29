"""Record the erasure of a personal tenant, and close it (ADR-022, #3569).

The person's older personal tenants go with it. ``fm-finish-deletes`` does the deleting
(``faultmaven/infrastructure/tasks/erase_tenants.py``). A recorded erasure cannot be
withdrawn. Run again on a marked tenant, it names an account that a restore brought back.

Runs with the API's settings and database role.

Exit codes
----------
| 0 | recorded and closed, or a preview |
| 1 | refused, or an error: nothing was recorded |
| 2 | argparse usage error |
| 4 | a record, a mark or a revocation was not confirmed, or a later tenant was refused
      or met an error: what is recorded goes ahead; run it again to finish |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys
from typing import Any, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

from sqlalchemy import func, select

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.cli.personal_tenant import (
    EXIT_INCOMPLETE,
    EXIT_REFUSED,
    _Refused,
    _require_subject,
    _resolve_auth_service,
    _resolve_retirement_provider,
    _StepIncomplete,
)
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.infrastructure.deletion_records.base import (
    DeletionRecord,
    Subject,
    write_record,
)
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import (
    CaseModel,
    ConversionJobModel,
    EnterpriseModel,
    KnowledgeItemModel,
    UploadedFileModel,
    UserModel,
)
from faultmaven.infrastructure.persistence.rls_role_guard import (
    assert_app_db_role_enforces_rls,
)
from faultmaven.infrastructure.persistence.tenant_bootstrap import PROVIDER
from faultmaven.modules.auth.contracts import PLATFORM_ADMIN_ROLE
from faultmaven.modules.auth.domain.personal_tenant import (
    personal_enterprise_slug,
    personal_key_of_slug,
    personal_tenant_key,
)
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    SERVICE_ACCOUNT_KIND,
)
from faultmaven.utils.exception_name import exception_log_name

#: argparse's ``description``. A literal: ``python -OO`` strips docstrings.
_SUMMARY = (
    "Record the erasure of a personal tenant, and of the person's older ones, and "
    "close it. fm-finish-deletes then deletes everything of it. Without --erase, print "
    "what would go."
)

_COUNTED = {
    "Cases": CaseModel,
    "Documents": KnowledgeItemModel,
    "Conversions": ConversionJobModel,
    "Files": UploadedFileModel,
}


async def _composed() -> Tuple[Any, Any]:
    """The auth service and the record store of a deployment that can erase."""
    from faultmaven.config.settings import get_settings
    from faultmaven.container import container
    from faultmaven.providers.tenancy.factory import BUILTIN_MULTI, coerce_provider_name

    settings = get_settings()
    if coerce_provider_name(settings.providers.tenant_provider) != BUILTIN_MULTI:
        raise _Refused("This deployment has one tenant (TENANT_PROVIDER is not multi).")
    if wrong := settings.deletion_records.refusals():
        raise _Refused(f"No store for the deletion records: {'; '.join(wrong)}.")
    _resolve_retirement_provider(None)
    auth_service = await _resolve_auth_service()
    try:
        await assert_app_db_role_enforces_rls(is_multi_tenant=True)
    except DeploymentCoherenceError as exc:
        raise _Refused(refusal_text(exc)) from exc
    return auth_service, container.get_service("deletion_records")


async def _tenants(subject: Optional[str], id: Optional[str]) -> Sequence[Any]:
    """The tenant asked for, and the same person's older ones, oldest first."""
    row = EnterpriseModel
    async with get_db_session() as session:
        if subject:
            slug = personal_enterprise_slug(personal_tenant_key(PROVIDER, subject))
            same = row.slug == slug
        else:
            asked = await session.get(row, id)
            if asked is None:
                raise _Refused(f"Enterprise {id} has no row: erased, or never there.")
            if personal_key_of_slug(asked.slug) is None:
                raise _Refused(f"{id} ({asked.slug}) is not a personal tenant.")
            same = (row.slug == asked.slug) & (row.created_at <= asked.created_at)
        oldest_first = select(row).where(same).order_by(row.created_at)
        found = (await session.scalars(oldest_first)).all()
    if not found:
        raise _Refused(f"No personal tenant of {PROVIDER} subject '{subject}' exists.")
    return found


async def _accounts(session: Any, tenants: List[str]) -> List[UserModel]:
    """The accounts anchored to ``tenants``; refuses one that must not go."""
    anchored = select(UserModel).where(UserModel.enterprise_id.in_(tenants))
    found = (await session.scalars(anchored)).all()
    if len(found) > 1:
        raise _Refused(f"{len(found)} accounts are anchored to it: not one person's.")
    for account in found:
        if account.account_kind == SERVICE_ACCOUNT_KIND:
            raise _Refused(f"Account {account.user_id} is a service account.")
        if f'"{PLATFORM_ADMIN_ROLE}"' in (account.dev_roles or ""):
            raise _Refused(f"Account {account.user_id} is an operator's: demote it.")
    return list(found)


async def _describe(tenants: Sequence[Any], people: List[UserModel]) -> None:
    """Print what would go."""
    from faultmaven.infrastructure.tasks.erase_tenants import invitations_elsewhere

    bound = get_current_enterprise_id()
    try:
        for tenant in tenants:
            id, since = tenant.enterprise_id, tenant.deleting_since
            print(f"\nTenant:      {id}  ({tenant.slug})")
            print(f"Marked:      {since.isoformat() if since else 'no'}")
            here = [p.user_id for p in people if p.enterprise_id == id]
            print(f"Accounts:    {', '.join(here) or 'none'}")
            set_current_enterprise_id(id)
            async with get_db_session() as session:
                for name, model in _COUNTED.items():
                    own = select(func.count()).where(model.enterprise_id == id)
                    print(f"{name + ':':<13}{await session.scalar(own)}")
    finally:
        set_current_enterprise_id(bound)
    invited = await invitations_elsewhere(people, [t.enterprise_id for t in tenants])
    print(f"\nInvitations in other enterprises: {sum(map(len, invited.values()))}")
    if not people:
        print("No account is anchored here: the person's lives elsewhere, and stays.")


async def _record_and_mark(id: str, known: Set[str], records: Any) -> bool:
    """In one transaction, under the row's lock: an account is written under a lock on
    it too, so one that is added meanwhile is either seen here or refused there.
    ``False``: the tenant has no row any more."""
    from faultmaven.infrastructure.tasks.erase_tenants import mark_erasing

    writing = False
    try:
        async with get_db_session() as session:
            tenant = await session.get(EnterpriseModel, id, with_for_update=True)
            if tenant is None:
                return False
            accounts = {a.user_id for a in await _accounts(session, [id])}
            if accounts - known:
                raise _Refused(f"An account was added to {id} meanwhile: run it again.")
            record = DeletionRecord(
                subject=Subject(kind="enterprise", id=id, enterprise_id=id),
                attempt_id=uuid4().hex,
                state="requested",
                requested_by=None,
                ids={"accounts": sorted(accounts)},
            )
            writing = True
            await write_record(records, record, session)
            mark_erasing(tenant)
    except Exception as exc:
        if not writing:
            raise
        raise _StepIncomplete(
            f"The erasure of {id} was not confirmed ({exception_log_name(exc)}). It may "
            "still go ahead, and cannot be withdrawn. Run the command again.",
            wrote=True,
        ) from exc
    return True


async def erase_tenant(
    *, subject: Optional[str], enterprise_id: Optional[str], erase: Optional[str]
) -> int:
    """Print what would go or, with ``erase``, record it. Returns the exit code."""
    # Not at the top: the package imports a network client (TLS roots, #2692).
    from faultmaven.infrastructure.tasks.erase_tenants import elsewhere

    recorded = False
    try:
        subject = _require_subject(subject)
        auth_service, records = await _composed()
        tenants = await _tenants(subject, enterprise_id)
        ids = [tenant.enterprise_id for tenant in tenants]
        async with get_db_session() as session:
            people = await _accounts(session, ids)
        known = {person.user_id for person in people}
        if known:
            created = CaseModel.user_id.in_(known)
            if cases := await elsewhere(CaseModel.case_id, created, ids):
                raise _Refused(
                    f"Its account created {sum(map(len, cases.values()))} cases in "
                    f"{', '.join(cases)}: those stay, and hold the account."
                )
        await _describe(tenants, people)
        slug = tenants[-1].slug
        if erase is None:
            print(f"\nNothing was written. To erase it, add: --erase {slug}")
            return 0
        if erase != slug:
            raise _Refused(f"--erase names '{erase}', and the slug is '{slug}'.")
        for id in ids:
            if not await _record_and_mark(id, known, records):
                print(f"Tenant {id} has no row any more: nothing was written for it.")
                continue
            recorded = True
            print(f"Tenant {id}: recorded and closed.")
    except Exception as exc:  # noqa: BLE001 - what was recorded must be said
        if not (recorded or isinstance(exc, (_Refused, _StepIncomplete))):
            raise
        print(f"\n❌ {refusal_text(exc)}", file=sys.stderr)
        if recorded:
            print("What is recorded goes ahead. Run it again.", file=sys.stderr)
        incomplete = recorded or isinstance(exc, _StepIncomplete)
        return EXIT_INCOMPLETE if incomplete else EXIT_REFUSED
    print(
        "\nfm-finish-deletes erases it on its schedule, in about an hour and a half at "
        'the earliest. Keep the request until its line for each tenant is "erased", '
        'then "gone".'
    )
    for account in sorted(known):
        try:
            await auth_service.revoke_user_tokens(account)
        except Exception as exc:  # noqa: BLE001 - the schedule revokes them again
            name = exception_log_name(exc)
            print(
                f"❌ The tokens of {account} were not revoked ({name}): the next run of "
                "fm-finish-deletes does it.",
                file=sys.stderr,
            )
            return EXIT_INCOMPLETE
    return 0


def main() -> None:
    """Console entrypoint (``fm-erase-tenant``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(prog="fm-erase-tenant", description=_SUMMARY)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--subject", help="The person's IdP subject (user_01H…)")
    which.add_argument("--enterprise-id", help="The tenant's id (not its slug)")
    parser.add_argument(
        "--erase",
        metavar="SLUG",
        help="Erase it: the slug that this command prints without the flag",
    )
    args = parser.parse_args()
    require_persistent_database_or_exit()
    run = erase_tenant(
        subject=args.subject, enterprise_id=args.enterprise_id, erase=args.erase
    )
    sys.exit(run_with_container(run))


if __name__ == "__main__":
    main()
