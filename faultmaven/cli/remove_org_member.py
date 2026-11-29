"""Remove a user from an organization and end their live sessions (#874).

The operator counterpart of the Cloud admin console's
``DELETE /api/v1/admin/organization/members/{user_id}``, and the replacement for
the two-step SQL procedure in ``docs/operations/sso-org-provisioning.md``
("Revoking access for one user").

Why a command and not two SQL statements
----------------------------------------
Membership is checked at **login** only, so deleting the
``organization_members`` row stops future logins from being member-scoped but
leaves every outstanding token working until it expires. The runbook therefore
told operators to also bump the user's revocation watermark — a second step,
remembered by hand, on the one procedure whose entire purpose is to cut off
access. This command runs the paired operation
(:class:`~faultmaven.modules.auth.domain.services.organization_membership_service.OrganizationMembershipService`),
so the removal and the revocation cannot come apart.

Usage (``fm-remove-org-member``, installed with the package)
------------------------------------------------------------
    fm-remove-org-member --organization-id <org-id> --user alice --dry-run
    fm-remove-org-member --organization-id <org-id> --user alice --yes

In a Kubernetes deployment, run it in the API pod::

    kubectl exec -it deploy/faultmaven-api -- \\
        fm-remove-org-member --organization-id <org-id> --user alice --yes

``--user`` accepts a username, an email address, or a user id. The organization
is addressed by **id**, not slug: the tenant context is set to that id so the
command runs under the pod's own RLS-scoped application role (enterprise-keyed policies)
rather than needing the RLS-exempt owner DSN. A slug lookup would have to read
``organizations`` across tenants, which that role cannot do — and should not.
``fm-provision-sso-org`` prints the organization id when it provisions a tenant.

**A non-member is refused.** ``users`` is not tenant-scoped, so the lookup finds
any account in the deployment — including one in a different organization. A
mistyped ``--organization-id`` would otherwise remove nothing and revoke an
unrelated tenant's user, ending every session they have. Finishing a genuinely
interrupted run is the explicit ``--finish-interrupted`` case.

**This ends sessions; under SSO it does not by itself end access.** The IdP
login path re-adds membership just-in-time, so a user who can still authenticate
at the identity provider is silently re-added on their next login. Deprovision
them at the IdP first — see the runbook section this command is documented in.

Why it refuses when its store is not the API's store
---------------------------------------------------
The preflight asks one question: will a watermark written HERE be seen by the
RUNNING API? If not, this command deletes the membership, writes a watermark
nobody reads, prints success and exits 0 — worse than not running at all,
because the operator believes the access is gone.

Two ways that happens, and the guard names both:

* **in-process FakeRedis** — a watermark written there lives and dies inside
  the CLI process. Cloud, where organizations and this procedure actually
  apply, requires real Redis (``fakeredis_or_fail``), so this arm does not fire
  there.
* **the database store on a cloud deployment** — since #828, revocation lives
  in ``token_revocations`` on standalone and in Redis on cloud. A cloud CLI
  holding the database store has resolved a DIFFERENT store from the API pods,
  so its rows revoke nothing.

The guard is keyed on what the store IS (``isinstance``), not on whether it
carries a ``.redis`` attribute. It used to open with ``hasattr(store,
"redis")``, which read as tolerance for an unknown future store and became a
bypass the moment one arrived: ``SqlTokenRevocationStore`` has no ``.redis``,
so #828 walked straight past a guard that was still here and still described
(#828 delta review).

Exit codes
----------
| 0 | success, or a dry run |
| 1 | refused: not found, not a member, nothing that can revoke — nothing written |
| 2 | argparse usage error (a bad flag), reserved by argparse — nothing written |
| 3 | the membership write ran but the revocation did not complete (the
     message says whether a row matched and whether a watermark is in force);
     re-run as the message directs |
| 4 | the revocation landed but the membership row was not deleted; the row may
     survive and with it access on the next login |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import asyncio
import sys

from faultmaven.cli._confirmation import require_confirmation
from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.utils.exception_name import exception_log_name

#: argparse's ``description``. A literal, not derived from ``__doc__``: ``python
#: -OO`` strips docstrings, and that expression would raise before argparse ran.
_SUMMARY = (
    "Remove a user from an organization and revoke their outstanding tokens, "
    "as one operation."
)

#: Exit code for the half-state: write ran, revocation incomplete. The one
#: outcome that leaves the deployment in a state an operator MUST come back to,
#: so it gets its own code. Deliberately **not** 2 — argparse exits 2 on any
#: usage error, and a mistyped flag must not be readable as a half-state.
EXIT_REVOCATION_INCOMPLETE = 3

#: Exit code for the other anomaly: the revocation landed but the membership row
#: was not deleted, though this command had just read it as present. Tokens are
#: dead, the row survives, and the user is back in on their next login.
EXIT_MEMBERSHIP_NOT_REMOVED = 4


async def _revocation_store_unusable(store) -> str | None:
    """Why this revocation store cannot end a session, or None if it can.

    The question is not "is this store broken" but "will a watermark written
    HERE be seen by the RUNNING API". A store that fails that is the half-state
    this preflight exists to catch before the membership row is deleted: the
    command reports success, exits 0, and every token stays valid.

    Keyed on **what the store is**, by ``isinstance``. It used to open with
    ``if not hasattr(store, "redis"): return None``, which read as tolerance for
    an unknown future store and became a bypass the moment one arrived:
    ``SqlTokenRevocationStore`` has no ``.redis``, so #828 walked straight past
    this guard (#828 delta review). ``isinstance`` also survives a subclass,
    which a class-name comparison would not.

    Refused:

    * **Redis store over in-process FakeRedis** — the watermark lives and dies
      inside the CLI process;
    * **Redis store with no client** — writing the watermark raises on a
      ``None``, after the membership has gone;
    * **the database store on a CLOUD deployment** — the API pods there read
      Redis, so a row in ``token_revocations`` revokes nothing. Reaching this
      means the CLI resolved a different store from the API, which is worth
      saying out loud rather than tolerating.

    A genuinely unrecognised store is still left alone, so a future
    implementation does not become an outage in this command — but that
    tolerance now applies only to classes this file has never heard of, not to
    the shipped store that happens to lack an attribute.
    """
    from faultmaven.config.revocation_storage import probe_revocation_storage
    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.redis_client import is_fakeredis
    from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
        RedisTokenRevocationStore,
        SqlTokenRevocationStore,
    )

    if isinstance(store, SqlTokenRevocationStore):
        if get_settings().is_cloud:
            return (
                "the token revocation store is the DATABASE store, but this is a "
                "cloud deployment whose API reads Redis. A watermark written "
                "here would revoke nothing, so this command would report success "
                "while every token stayed valid.\n"
                "   The API resolves Redis on cloud; this process did not. Point "
                "REDIS_URL / REDIS_HOST at the deployment's Redis and re-run"
            )
        # Standalone: the API reads this database, so the store is the right
        # one — but that is not the whole question. Prove the storage is
        # actually there, exactly as the Redis arm proves a client is. On a
        # deployment upgraded rather than re-provisioned, ``token_revocations``
        # does not exist, so the watermark write raises AFTER the membership
        # has gone (#828 delta review).
        fault = await probe_revocation_storage(store)
        if fault is not None:
            from faultmaven.config.revocation_storage import REMEDIATION

            return (
                "the token revocation store cannot read its storage, so writing "
                "the watermark would fail after the membership had already been "
                f"deleted: {fault.kind}\n"
                "   If this deployment was upgraded rather than re-provisioned, "
                "the token_revocations table is missing and `alembic upgrade "
                "head` will not create it.\n" + REMEDIATION
            )
        return None

    if isinstance(store, RedisTokenRevocationStore):
        client = store.redis
        if client is None:
            return (
                "the token revocation store has no client, so writing the "
                "watermark would fail after the membership had already been "
                "deleted"
            )
        if is_fakeredis(client):
            return (
                "the token revocation store is in-process FakeRedis. A watermark "
                "written here would be invisible to the running API, so this "
                "command would report success while every token stayed valid.\n"
                "   This procedure applies to multi-tenant (Cloud) deployments, "
                "which run a real Redis. Point REDIS_URL / REDIS_HOST at the "
                "deployment's Redis and re-run"
            )
        return None

    return None


async def _resolve_user(user_store, identifier: str):
    """Resolve a username, email, or user id to a user — in that order.

    Username first because it is what an operator reads off the runbook and the
    admin console; the id lookup is last so a username that happens to look like
    an id still resolves as a username.

    Returns None only when all three lookups **completed** and matched nothing.
    A lookup that could not run raises ``UserLookupFailed`` (#1043) rather than
    falling through to the next one: the next one would be asking the same
    unavailable store, and reaching the end would report "no such user" on
    evidence this command does not have.
    """
    for lookup in (
        user_store.get_user_by_username,
        user_store.get_user_by_email,
        user_store.get_user,
    ):
        user = await lookup(identifier)
        if user is not None:
            return user
    return None


async def remove_org_member(
    *,
    enterprise_id: str,
    organization_id: str,
    user_identifier: str,
    dry_run: bool,
    finish_interrupted: bool = False,
) -> int:
    """Run the paired removal. Returns the process exit code."""
    from sqlalchemy.exc import DBAPIError

    from faultmaven.cli._tenant import EnterpriseRefused, bind_and_load_enterprise
    from faultmaven.container import container
    from faultmaven.exceptions import UserLookupFailed
    from faultmaven.infrastructure.persistence.organization_repository import (
        is_last_admin_violation,
    )
    from faultmaven.infrastructure.persistence.sessionless_organization_repository import (
        SessionlessOrganizationRepository,
    )
    from faultmaven.modules.auth.domain.services.organization_membership_service import (
        MembershipRemovalIncomplete,
        MembershipRemovalMisscoped,
        OrganizationMembershipService,
    )

    print("=" * 80)
    print("Remove Organization Member")
    print("=" * 80)

    print("\nInitializing...")
    try:
        await container.initialize()
    except Exception as exc:  # noqa: BLE001 - any composition failure is a refusal
        # The preflight below is what turns "this process cannot revoke" into
        # the documented refusal + exit 1. It never ran if composition itself
        # refused — and composition DOES refuse now, for the same reason
        # (cloud with no Redis client, #828): the operator got a traceback and
        # an unhandled-exception status instead. Nothing has been written at
        # this point, so exit 1 is the honest outcome either way. The cause is
        # named by its class, or by its sentence when it is an audited refusal
        # (``refusal_text``, #2889), as ``fm-personal-tenant retire`` names it.
        print(f"\n❌ {refusal_text(exc)}")
        print(
            "\n   Refusing to remove the membership: this process could not be "
            "composed, so it cannot revoke. Nothing has been written."
        )
        return 1

    auth_service = container.get_auth_service()
    if auth_service is None:
        print(
            "\n❌ No auth service is available, so tokens cannot be revoked. "
            "Refusing to remove the membership: an unrevoked removal leaves the "
            "user's outstanding tokens valid."
        )
        return 1

    revocation_store = container.get_service("token_revocation_store")
    if revocation_store is None:
        print(
            "\n❌ No token revocation store is wired, so the watermark cannot be "
            "written. Refusing to remove the membership."
        )
        return 1
    unusable = await _revocation_store_unusable(revocation_store)
    if unusable is not None:
        print(f"\n❌ Refusing to remove the membership: {unusable}.")
        return 1

    # RLS scopes organizations and organization_members by
    # `app.current_enterprise_id` (ADR-017 D1), so the ENTERPRISE has to be
    # bound before anything is read — an organization id alone resolves nothing
    # under the pod's own application role. It is a required argument rather
    # than derived from the organization row for exactly that reason: deriving
    # it would need the read the binding is a precondition of. The shared helper
    # also refuses a sentinel or a retired enterprise, which this command
    # checked not at all: it went straight to the organization, so a mistyped
    # enterprise reported "no organization" and sent the operator hunting for
    # the wrong thing.
    try:
        await bind_and_load_enterprise(enterprise_id)
    except EnterpriseRefused as exc:
        print(f"\n❌ {refusal_text(exc)}")
        return 1

    orgs = SessionlessOrganizationRepository()
    organization = await orgs.get_organization(organization_id)
    if organization is None:
        print(
            f"\n❌ No organization '{organization_id}' is visible.\n"
            "   Check the id (it is an id, not a slug), and note that a deleted "
            "organization does not resolve."
        )
        return 1

    user_store = container.get_user_store()
    if user_store is None:
        print("\n❌ Failed to get user store from container")
        return 1

    try:
        user = await _resolve_user(user_store, user_identifier)
    except UserLookupFailed as exc:
        # The distinction #1043 exists to make. Before it, an unavailable
        # database arrived here as "no such user", and the operator went hunting
        # for the right username while the cutoff had not happened and the real
        # fault was invisible. Nothing has been written at this point.
        print(
            f"\n❌ Could not look up '{user_identifier}': the {exc.lookup} lookup "
            "FAILED.\n"
            "   This is not 'no such user' — the user store did not answer, so "
            "whether the account exists is unknown and NOTHING has been removed "
            "or revoked.\n"
            f"   Underlying error: {exception_log_name(exc)}\n"
            "   Fix the store (check the API logs and the database), then re-run."
        )
        return 1

    if user is None:
        print(
            f"\n❌ No user matches '{user_identifier}' "
            "(tried username, then email, then user id).\n"
            "   All three lookups completed and matched nothing — a store that "
            "could not answer raises instead of reaching here (#1043), so this "
            "is an absent account rather than a failed lookup.\n"
            "   Check the identifier. If the account should exist, check the API "
            "logs anyway: this message is only as true as the store's own "
            "failure reporting."
        )
        return 1

    current_role_id = await orgs.get_member_role(organization_id, user.user_id)

    print(f"\nOrganization: {organization.name} ({organization_id})")
    print(f"User:         {user.username} <{user.email}> ({user.user_id})")

    if current_role_id is None:
        # `users` is NOT tenant-scoped (RLS keys on the enterprise elsewhere), so the lookup above finds
        # any account in the deployment — including one belonging to a different
        # organization. Revoking unconditionally here would sign that unrelated
        # user out everywhere on a mistyped --organization-id, having removed
        # nothing. So a non-member is refused by default; finishing a genuinely
        # interrupted run is the explicit --finish-interrupted case.
        if not finish_interrupted:
            print(
                f"\n❌ {user.username} is not a member of this organization, so "
                "there is nothing to remove.\n"
                "   This is the ORDINARY state of an account nobody pays for: a "
                "sign-in establishes the enterprise anchor and no organization "
                "membership at all (ADR-017 D5/D9), so an account that was never "
                "assigned to a subscription has none to remove. It is still "
                "anchored, and still sees everything it saw before.\n"
                "   Refusing rather than revoking: this is also what a mistyped "
                "--organization-id looks like, and revoking anyway would end every "
                "session of a user in some other tenant.\n"
                "   Check the organization id and the user before doing anything "
                "else.\n"
                "   ONLY if you saw this exact command exit "
                f"{EXIT_REVOCATION_INCOMPLETE} for this exact organization — "
                "the membership write ran, the revocation did not complete — or "
                "saw it interrupted during or after the membership write, re-run "
                "with --finish-interrupted to write that outstanding revocation. "
                "Do not reach for that flag to get past this message."
            )
            return 1
        print(
            "Membership:   none — finishing an interrupted removal, so only the "
            "revocation will be written."
        )
    else:
        print(f"Membership:   present (role_id {current_role_id})")

    if dry_run:
        print(
            "\nDry run — nothing was written. Re-run with --yes to remove the "
            "membership and revoke this user's outstanding tokens."
        )
        return 0

    service = OrganizationMembershipService(
        organization_repository=orgs, auth_service=auth_service
    )
    try:
        result = await service.remove_member(
            organization_id, user.user_id, enterprise_id
        )
    except MembershipRemovalMisscoped as exc:
        print(f"\n❌ {refusal_text(exc)}")
        return 1
    except MembershipRemovalIncomplete as exc:
        print(f"\n❌ {refusal_text(exc)}")
        # The sentence is the service's, shared with callers for whom an
        # identical retry is right; a plain re-run of THIS command refuses a
        # non-member, so the recovery is named here (#3008 review); a row read
        # as present that the delete did not match may survive (#3010).
        if current_role_id is not None and not exc.write_matched:
            print(
                "   To finish: re-run this command as it is. Add "
                "--finish-interrupted only if that run reports the user is not "
                "a member."
            )
            return EXIT_REVOCATION_INCOMPLETE
        print(
            "   To finish: re-run this command with --finish-interrupted to "
            "write the outstanding revocation. A plain re-run refuses, because "
            "the user is no longer a member."
        )
        return EXIT_REVOCATION_INCOMPLETE
    except asyncio.CancelledError as exc:
        # Ctrl-C under asyncio.run arrives here as a cancellation. The service
        # marks it once the write has run, and logs the half-state (#3011).
        if getattr(exc, "membership_write_ran", False):
            print(
                "\n❌ Interrupted after the membership write ran: the revocation "
                "may not have landed. Re-run this command; if it reports the user "
                "is not a member, re-run with --finish-interrupted."
            )
        else:
            print(
                "\n❌ Interrupted during the removal: whether the membership write "
                "ran is unknown, and no revocation was written. Re-run this "
                "command; if it reports the user is not a member, re-run with "
                "--finish-interrupted."
            )
        raise
    except DBAPIError as exc:
        if not is_last_admin_violation(exc):
            raise
        # The last-admin constraint trigger refused the delete (#1161). This
        # command is one of the writers that constraint exists to cover — it
        # never goes near the Cloud service's own check — so without this the
        # operator would get a traceback where a refusal belongs. The delete is
        # what raised and the revocation runs only after it returns, so nothing
        # was written: no half-state, and re-running changes nothing until the
        # organization has another admin.
        print(
            f"\n❌ {user.username} is the last admin of this organization, so "
            "removing them would leave it unmanageable — nobody could grant a "
            "role or invite a member.\n"
            "   NOTHING was written: the membership survives and the tokens "
            "were not revoked.\n"
            "   Give someone else the admin role first, then re-run this. "
            "`fm-promote-platform-admin` grants the org admin alongside the "
            "operator role if there is no one else to promote."
        )
        return 1

    if not result.membership_removed and current_role_id is not None:
        # This command read the membership as present moments ago and the delete
        # still matched nothing — a concurrent change, or a condition that hides
        # the row from the delete. Reporting success here would tell an operator
        # that access is cut while the row survives and only the tokens died.
        print(
            f"\n⚠️  The membership was present when this run started (role_id "
            f"{current_role_id}) but the delete matched no row.\n"
            f"   Tokens WERE revoked (before {result.revoked_before.isoformat()}), "
            "so current sessions are dead — but the membership may survive, and "
            "with it access on the next login. Verify the row is gone before "
            "treating this user as removed."
        )
        return EXIT_MEMBERSHIP_NOT_REMOVED

    if result.membership_removed:
        print("\n✅ Membership removed.")
    else:
        print("\n✅ No membership row to remove (it was already gone).")
    print(
        f"✅ Tokens revoked: every token for {user.username} issued at or before "
        f"{result.revoked_before.isoformat()} is now invalid."
    )
    return 0


def main() -> None:
    """Console entrypoint (``fm-remove-org-member``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        prog="fm-remove-org-member",
        description=_SUMMARY,
        epilog=(
            "Membership is verified at login only, so removing the row is not "
            "enough on its own — this command bumps the user's revocation "
            "watermark in the same operation so outstanding tokens die with the "
            "membership."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--enterprise-id",
        required=True,
        help=(
            "Enterprise the organization belongs to — the tenant every read and "
            "write below is RLS-scoped by (an id, not a slug)"
        ),
    )
    parser.add_argument(
        "--organization-id",
        required=True,
        help="Organization id to remove the user from (an id, not a slug)",
    )
    parser.add_argument(
        "--user",
        required=True,
        help="User to remove: username, email address, or user id",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change and exit without writing",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the write (required; the user is signed out of every session)",
    )
    parser.add_argument(
        "--finish-interrupted",
        action="store_true",
        help=(
            "Write the revocation for a user who is already not a member — the "
            f"recovery path after a run that exited {EXIT_REVOCATION_INCOMPLETE} "
            "(the membership write ran but the revocation did not complete) or "
            "was interrupted, when a re-run reports the user is not a member"
        ),
    )
    args = parser.parse_args()

    require_confirmation(
        parser,
        args,
        "This removes the user's membership and signs them out of every "
        "active session.",
    )

    require_persistent_database_or_exit()

    sys.exit(
        run_with_container(
            remove_org_member(
                enterprise_id=args.enterprise_id,
                organization_id=args.organization_id,
                user_identifier=args.user,
                dry_run=args.dry_run,
                finish_interrupted=args.finish_interrupted,
            )
        )
    )


if __name__ == "__main__":
    main()
