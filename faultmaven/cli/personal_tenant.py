"""Retire or re-anchor a personal tenant (#1045, ADR-016 D5/D8, ADR-017 D3).

``fm-provision-sso-org`` brings a company tenant into existence out of band.
Personal tenants are the other shape: with ``SSO_JIT_PERSONAL_TENANT_ENABLED``
on, an SSO identity carrying no IdP organization whose email is at a consumer
mail domain provisions an enterprise of its own on first sign-in. Nothing
retired one, and that gap has teeth — soft-deleting the enterprise by hand fails
every later login of that subject closed with no way back, its outstanding
access tokens stay valid until they expire, and a user re-anchored to a company leaves
their personal tenant dormant for good. This command is the operator's half of
that lifecycle.

Two operations
--------------
**retire** takes a personal tenant out of service and records, with
``--next-login``, a policy for an account still anchored to it:

* ``refuse`` (default) — it is given no new personal enterprise; a sign-in
  refused for this logs ``reason=personal_tenant_retired``.
* ``fresh-tenant`` — an org-less sign-in may give it a new personal enterprise.

The login reads the account's anchor first, so the policy does not count for an
account anchored to another enterprise. It is recorded on the tenant's binding
row, which ``re-anchor`` deletes when it is live and keeps when it is already
retired. A tenant no binding names has nowhere to record a policy: the run sets
none, and says so.

Neither policy applies to a sign-in from a company email domain (ADR-017 D3): a
retirement takes one tenant out of service, it is not a way to bar an account.

Neither moves an account: one anchored here **stays anchored to the retired
enterprise**. ``users.enterprise_id`` is NOT NULL under ADR-017 D3, so "anchored
to nothing" is no longer a state, and the difference between the two policies is
a value the operator chose rather than the presence or absence of a row. The
whole retirement state is typed columns: ``deleted_at`` on the enterprise, and
``sso_personal_enterprises.retired_at`` / ``retirement_state`` for the choice.
Nothing is encoded in a settings blob and nothing is renamed; the slug
uniqueness indexes are partial on ``deleted_at IS NULL``, so a retired tenant
keeps its slug and the subject's next tenant derives the same one.

**re-anchor** moves an account off its personal enterprise onto a named,
operator-provisioned company enterprise — the operator's version of what a
login to a company now does by itself, for the cases where none is coming.

**purge-idp-org** removes a provider-side *organization* by its **explicit** id
(the IdP keeps its own vocabulary; ADR-017 D9 keeps the IdP organization beside
the FaultMaven enterprise). Provisioning creates it before the database
transaction, so an attempt that minted one and then failed to commit leaves an
organization with no tenant. Cleaning that up takes the id, deliberately: an id
re-derived from the subject also names whatever tenant that subject holds *now*.

Addressing
----------
A **live** tenant is addressed by ``--subject``, through its binding row. A
**retired or partly-retired** one is addressed by ``--enterprise-id``: a
retirement stamps the binding as retired early, and rebuilding the address from
a derived slug cannot tell one retired tenant of a subject from another. Every
run prints the enterprise id, so an interrupted one can be finished.

What is NOT touched
-------------------
**Cases, evidence and knowledge items survive**, and so does the enterprise row
that owns them: it is soft-deleted, never removed, and never renamed. What a
retired tenant keeps, and for how long, is ADR-014's subject. Neither is any
organization membership: a sign-up creates none (ADR-017 D5), and a personal
tenant has none to remove.

Ordering, and why an interrupted run is finishable
--------------------------------------------------
The steps and their reasons live in one place —
:mod:`faultmaven.infrastructure.persistence.tenant_retirement` — because they are
the ordering constraint, not narration about it. In short: the enterprise is
fenced **first** and the subject's tokens revoked immediately after, so neither a
callback nor a live refresh chain can still reach the tenant; the retirement is
stamped on the binding before the provider calls, which is what stops the
binding being live and so stops any login adding the member back to the
organization the next step deletes; and the IdP
organization is deleted **by the id its own mapping row records**, before that
mapping row goes, so the derived external id is free for a later tenant.

**Run it with the owner DSN.** Like ``fm-provision-sso-org``, and for the same
reason: it reads and writes rows of a tenant it is taking out of service across
RLS-tenanted tables without binding it. A preflight verifies the connected role
really is RLS-exempt and refuses before any write.

Usage (``fm-personal-tenant``, installed with the package)
----------------------------------------------------------
::

    fm-personal-tenant retire --subject user_01H...
    fm-personal-tenant retire --subject user_01H... --next-login fresh-tenant --apply
    fm-personal-tenant retire --enterprise-id 8f1c... --apply
    fm-personal-tenant re-anchor --subject user_01H... \\
        --enterprise-id <company org id> --apply
    fm-personal-tenant purge-idp-org --provider-org-id org_01H... --apply

Dry run is the **default**: with no ``--apply`` the command reads, reports every
side-effect it would apply, and writes nothing on either side.

Exit codes
----------
| 0 | done, or a dry run that reported what it would do |
| 1 | refused: nothing matched, a guard tripped, or a step failed with no write confirmed |
| 2 | argparse usage error (a bad flag), reserved by argparse — nothing written |
| 3 | no step outstanding, no change confirmed: none for ``retire`` to plan (the run does not repeat a revocation that failed in an earlier one) / already re-anchored / the IdP reports no organization with the id to purge |
| 4 | incomplete: a step failed after some writes landed, in earlier steps or in that one — re-run to finish, unless the failure says a re-run cannot |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import asyncio
import sys
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.config.tenant_context import usable_tenant_id
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.infrastructure.persistence import account_anchor, tenant_retirement
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.enterprise_liveness import (
    enterprise_is_usable,
)
from faultmaven.infrastructure.persistence.rls_role_guard import (
    assert_provisioning_db_role_bypasses_rls,
)
from faultmaven.infrastructure.persistence.tenant_bootstrap import PROVIDER
from faultmaven.modules.auth.contracts import (
    RETIREMENT_POLICY_FRESH_TENANT,
    RETIREMENT_POLICY_REFUSE,
)
from faultmaven.modules.auth.domain.personal_tenant import (
    personal_key_of_slug,
    personal_tenant_key,
)
from faultmaven.modules.auth.domain.services.jwt_token_generator import (
    account_may_hold_credentials,
)
from faultmaven.modules.auth.exceptions import (
    SSOProvisioningError,
    revocation_outcome,
    revocation_watermark,
)
from faultmaven.modules.case.contracts import (
    CaseDriverChange,
    CaseDriverChangeReason,
)
from faultmaven.modules.case.infrastructure import case_driver_sql

#: argparse's ``description``. A literal, not derived from ``__doc__``: ``python
#: -OO`` strips docstrings, and that expression would raise before argparse ran.
_SUMMARY = "Retire or re-anchor a personal tenant provisioned by an SSO login."

#: Nothing matched, a guard refused, or a step failed with no write confirmed.
#: "No such tenant" lives here rather than under "nothing to do": it is what a
#: mistyped subject or enterprise id looks like, and reporting a typo as a
#: successful no-op is how an operator concludes work was done that was not.
EXIT_REFUSED = 1

#: No step is outstanding and this run confirmed no change — ``retire`` has none
#: to plan (it does not repeat a revocation that failed in an earlier run, #3149),
#: the account is already re-anchored (``re-anchor``), or the IdP reports no such
#: organization (``purge-idp-org``). Distinct from 0, which is a run that finished
#: the steps it planned, or a dry run that listed them.
EXIT_NOTHING_TO_DO = 3

#: A step failed after some writes landed, in earlier steps or in that one. It
#: leaves work outstanding, so it gets its own code; re-running finishes it, but
#: for a failed revocation with nothing else outstanding (#3149). Deliberately
#: not 2, which argparse owns.
EXIT_INCOMPLETE = 4

#: What ``--next-login`` accepts, and the policy each records.
_NEXT_LOGIN_POLICIES = {
    "refuse": RETIREMENT_POLICY_REFUSE,
    "fresh-tenant": RETIREMENT_POLICY_FRESH_TENANT,
}


class _Refused(Exception):
    """A guard refused before anything was written."""


class _StepIncomplete(Exception):
    """A step could not do its work, or stopped partway through it; ``wrote``
    says whether any write of it was confirmed."""

    def __init__(self, message: str, *, wrote: bool):
        self.wrote = wrote
        super().__init__(message)


@dataclass
class Step:
    """One side-effect, its operator-facing line, and how to apply it.

    A retirement is reported as the list of steps it would apply and then
    executed from that same list, so what a dry run prints and what an
    ``--apply`` run does cannot drift into two descriptions of one procedure.
    ``run`` answers True when the call changed something; a step that finds its
    work already done says so rather than claiming a write. A step that could not
    do its work raises, and never answers False: False lets the next step run.
    """

    name: str
    description: str
    run: Callable[[], Awaitable[bool]]
    failed: bool = False  # set by ``_apply`` when ``run`` raised


def _print_header(title: str) -> None:
    print("=" * 80)
    print(title)
    print("=" * 80)


async def _preflight_role() -> None:
    """Refuse before any write if RLS scopes the connected role."""
    try:
        role = await assert_provisioning_db_role_bypasses_rls()
    except DeploymentCoherenceError as exc:
        raise _Refused(refusal_text(exc)) from exc
    if role:
        print(f"\nDatabase role: {role} (RLS-exempt — retirement allowed)")


def _require_subject(subject: str | None) -> str | None:
    """Refuse an empty ``--subject`` rather than deriving a key from ``""``.

    The documented ``kubectl exec`` recipe interpolates a shell variable here,
    which is exactly how it arrives empty — and an empty subject used to reach
    the key derivation and raise a ``ValueError`` traceback at an operator.
    """
    if subject is None:
        return None
    if not subject.strip():
        raise _Refused(
            "--subject was given but is empty. Pass the IdP's opaque subject "
            "handle (user_01H…), or omit the flag and pass --enterprise-id."
        )
    return subject


def _resolve_retirement_provider(injected: Any | None) -> Any:
    """The IdP teardown port, or a refusal naming what is missing.

    Refuses rather than skipping the IdP half. A retirement that left the
    provider's organization standing would keep the derived ``external_id``
    claimed, so the subject could never be given a second tenant — and the
    command would have reported success for a step it did not run.
    """
    if injected is not None:
        return injected

    from faultmaven.config.settings import get_settings
    from faultmaven.container.providers.services import create_sso_identity_provider
    from faultmaven.modules.auth.contracts import ISSOTenantRetirementProvider

    provider = create_sso_identity_provider(get_settings())
    if provider is None:
        raise _Refused(
            "SSO is not configured in this environment, so the IdP half of a "
            "retirement cannot run.\n"
            "   Retiring only the FaultMaven half would leave the provider's "
            "organization standing, and with it the derived external id — the "
            "subject could then never be given a second personal tenant.\n"
            "   Run this where AUTH_MODE=oauth and the WorkOS settings are "
            "present (the API pod's own environment)."
        )
    if not isinstance(provider, ISSOTenantRetirementProvider):
        raise _Refused(
            f"The configured SSO provider ({type(provider).__name__}) does not "
            "implement personal-tenant teardown, so this command cannot remove "
            "the provider-side organization."
        )
    return provider


async def _resolve_auth_service() -> Any:
    """The auth service that owns the revocation watermark, or a refusal.

    Reuses ``fm-remove-org-member``'s own refusal for a store that cannot end a
    session. A retirement that reported success while every outstanding token
    stayed valid would be worse than one that refused. The shared helper
    refuses four shapes, and this docstring enumerates them so the two
    commands' contracts cannot drift (#828 delta review):

    * in-process FakeRedis — the watermark never leaves this process;
    * a Redis store with no client — the write raises;
    * the DATABASE store on a cloud deployment — whose API reads Redis, so the
      row revokes nothing;
    * the database store whose table is absent — the same write failure, on a
      deployment upgraded rather than re-provisioned.
    """
    from faultmaven.cli.remove_org_member import _revocation_store_unusable
    from faultmaven.container import container

    try:
        await container.initialize()
    except Exception as exc:  # noqa: BLE001 - any composition failure is a refusal
        # Composition itself can now refuse (cloud with no Redis client,
        # #828), and it did so before this function's own refusals could run —
        # so the operator saw a traceback instead of `_Refused`.
        raise _Refused(
            f"Refusing to retire: this process could not be composed, so it "
            f"cannot revoke ({refusal_text(exc)})."
        ) from exc
    auth_service = container.get_auth_service()
    if auth_service is None:
        raise _Refused(
            "No auth service is available, so the subject's tokens cannot be "
            "revoked. Refusing: a retirement that leaves live tokens valid "
            "for the retired tenant has not retired it."
        )
    store = container.get_service("token_revocation_store")
    if store is None:
        raise _Refused(
            "No token revocation store is wired, so the watermark cannot be "
            "written. Refusing to retire."
        )
    unusable = await _revocation_store_unusable(store)
    if unusable is not None:
        raise _Refused(f"Refusing to retire: {unusable}.")
    return auth_service


async def _read_state(enterprise_id: str):
    async with get_db_session() as session:
        return await tenant_retirement.read_state(
            session, provider=PROVIDER, enterprise_id=enterprise_id
        )


async def _resolve_enterprise_id(
    *, subject: str | None, enterprise_id: str | None
) -> str:
    """Turn the operator's arguments into one enterprise id, or refuse.

    ``--subject`` addresses a **live** tenant through its binding row; a retired
    or partly-retired one has no binding and is addressed by id. Naming both is
    a cross-check and the command refuses if they disagree.
    """
    if enterprise_id and not subject:
        return enterprise_id

    async with get_db_session() as session:
        binding = await tenant_retirement.find_live_binding(
            session, provider=PROVIDER, provider_user_id=subject
        )
    if binding is None:
        raise _Refused(
            f"No live personal tenant is bound to {PROVIDER} subject "
            f"'{subject}'.\n"
            "   A retirement stamps that binding as retired early, so a tenant "
            "that is already part-retired is addressed by --enterprise-id (the "
            "id this command prints on every run), not by subject.\n"
            "   Nothing was written."
        )
    if enterprise_id and enterprise_id != binding.enterprise_id:
        raise _Refused(
            f"--subject '{subject}' is bound to enterprise "
            f"{binding.enterprise_id}, not {enterprise_id}. Naming both is "
            "a cross-check, and this is it refusing. Nothing was written."
        )
    return binding.enterprise_id


def _assert_personal_tenant(state, *, subject: str | None) -> str:
    """Refuse anything that is not a personal tenant, and cross-check the subject.

    The slug of a personal tenant is derived from its subject, so parsing it is
    what distinguishes one from a customer's enterprise. Retiring a company
    tenant here would soft-delete it and stamp it with a policy that has no
    meaning for it.
    """
    key = personal_key_of_slug(state.enterprise_slug)
    if key is None:
        raise _Refused(
            f"Enterprise {state.enterprise_id} (slug "
            f"'{state.enterprise_slug}') is not a personal tenant: its slug "
            "was not derived from an IdP subject.\n"
            "   This command retires personal tenants only. A company tenant is "
            "provisioned by fm-provision-sso-org and retired by a different "
            "procedure."
        )
    if subject is not None and personal_tenant_key(PROVIDER, subject) != key:
        raise _Refused(
            f"Enterprise {state.enterprise_id} does not belong to subject "
            f"'{subject}': its slug derives from a different subject. Nothing "
            "was written."
        )
    return key


def _describe(state, *, policy_flag: str, accounts: list[str]) -> None:
    print(f"\nEnterprise:   {state.enterprise_id}  ({state.enterprise_slug})")
    if state.binding is not None:
        print(
            f"Binding:      {state.binding.provider}:"
            f"{state.binding.provider_user_id} → this tenant "
            f"(idp org {state.binding.provider_org_id})"
        )
    else:
        print("Binding:      none names this tenant")
    print(f"Anchored accounts: {len(accounts)}")
    if state.binding is not None:
        print(
            f"Next-login policy: {policy_flag} (counts only for an account still "
            "anchored to this tenant)"
        )
    else:
        print("Next-login policy: not set by this run (a binding records it)")


def _retirement_steps(state, *, policy: str, idp, auth_service, accounts) -> list[Step]:
    """The pending side-effects, in the order they have to happen.

    Only the outstanding ones: a step whose state is already reached is left
    out, which is what lets a run with none outstanding say so instead of listing
    no-ops.

    The revocation is the one step with no observable end state — a watermark
    cannot be read back as "already bumped" — so it is included **only when some
    other step is outstanding**. Gating it on the rest is what keeps a re-run of
    a finished retirement a genuine no-op instead of a perpetual one-step plan.
    The cost: a revocation that failed with nothing else outstanding is not
    repeated by a re-run, so its failure says what stays valid (#3149).
    """
    fence: list[Step] = []
    binding: list[Step] = []
    provider_steps: list[Step] = []

    if not state.enterprise_retired:

        async def _fence() -> bool:
            async with get_db_session() as session:
                return await tenant_retirement.soft_delete_enterprise(
                    session, enterprise_id=state.enterprise_id
                )

        fence.append(
            Step(
                "enterprise_soft_deleted",
                f"soft-delete enterprise {state.enterprise_id} "
                "(fences every login out of the tenant)",
                _fence,
            )
        )

    if state.binding is not None and state.retirement_policy != policy:

        async def _record() -> bool:
            async with get_db_session() as session:
                return await tenant_retirement.record_retirement(
                    session, enterprise_id=state.enterprise_id, policy=policy
                )

        binding.append(
            Step(
                "retirement_recorded",
                "stamp the sso_personal_enterprises row binding "
                f"{state.binding.provider_user_id} to this tenant as retired, "
                f"with next-login policy '{policy}'",
                _record,
            )
        )

    provider_org_id = state.mapping_provider_org_id
    if provider_org_id is not None:

        async def _retire_idp() -> bool:
            # The IdP's own ORGANIZATION, which ADR-017 does not rename: D9
            # keeps the IdP organization beside the FaultMaven enterprise, and
            # this is the provider port's own vocabulary.
            outcome = await asyncio.to_thread(
                lambda: idp.retire_personal_organization(
                    provider_org_id=provider_org_id
                )
            )
            if outcome.organization_absent:
                print(f"  · the IdP now reports no organization {provider_org_id}")
            print(
                f"  · idp memberships confirmed removed: {outcome.memberships_deleted}"
            )
            if outcome.organization_absent:
                return outcome.memberships_deleted > 0
            return outcome.organization_deleted

        provider_steps.append(
            Step(
                "idp_organization_deleted",
                f"request deletion of IdP organization {provider_org_id} and its "
                "memberships (the id this tenant's mapping row records)",
                _retire_idp,
            )
        )

        async def _drop_mapping() -> bool:
            async with get_db_session() as session:
                return (
                    await tenant_retirement.delete_mapping(
                        session,
                        provider=PROVIDER,
                        enterprise_id=state.enterprise_id,
                    )
                    is not None
                )

        provider_steps.append(
            Step(
                "mapping_deleted",
                f"delete the sso_org_mappings row for {PROVIDER}:{provider_org_id}",
                _drop_mapping,
            )
        )

    outstanding = fence + binding + provider_steps
    if not outstanding:
        return []

    revoke: list[Step] = []
    if accounts:

        async def _revoke() -> bool:
            total = len(accounts)
            for done, user_id in enumerate(accounts):
                try:
                    await auth_service.revoke_user_tokens(user_id)
                except Exception as exc:
                    raise _StepIncomplete(
                        f"account {done + 1} of {total} ({user_id}): "
                        + revocation_outcome(
                            exc, "Their outstanding tokens are STILL VALID."
                        )
                        + f" The {done} account(s) before it are fully revoked; "
                        f"the {total - done - 1} after it were not attempted. "
                        + (
                            "Re-run the same command: it revokes every account."
                            if binding or provider_steps
                            else f"{', '.join(accounts[done:])} are not fully "
                            "revoked, and a re-run will not revoke them: no "
                            "other step is outstanding. Their outstanding "
                            "access tokens stay valid until they expire; no "
                            "grant mints new ones unless the enterprise read "
                            "fails."
                        ),
                        wrote=done > 0 or revocation_watermark(exc) is not None,
                    ) from exc
            return True

        revoke.append(
            Step(
                "tokens_revoked",
                f"revoke every outstanding token for {len(accounts)} anchored "
                "account(s) (an access token outlives the fence)",
                _revoke,
            )
        )

    return fence + revoke + binding + provider_steps


def _memberships_removed(count: int) -> str:
    return f"{count} membership(s) were removed before it failed."


async def _apply(steps: list[Step]) -> int:
    """Run the steps in order, one line per side-effect. Returns the exit code.

    A step that raises stops the run: everything after it depends on it having
    happened, and continuing would produce a report that is wrong about the
    state. Whether that is a refusal or an incomplete run turns on whether
    any write landed, in an earlier step or in the failing one — the difference
    between "re-run when the cause is fixed" and "until you re-run, the
    deployment is half-retired".
    """
    wrote = False
    for step in steps:
        try:
            changed = await step.run()
        except SSOProvisioningError as exc:
            step.failed = True
            print(f"\n❌ {step.name}: {refusal_text(exc)}")
            print(
                "   The identity provider could not be asked, refused, or gave no "
                "usable answer. "
                "Nothing after this step ran."
            )
            if exc.memberships_deleted:
                wrote = True
                print(f"   {_memberships_removed(exc.memberships_deleted)}")
            return EXIT_INCOMPLETE if wrote else EXIT_REFUSED
        except Exception as exc:  # noqa: BLE001 — an operator needs the reason
            step.failed = True
            print(f"\n❌ {step.name}: {refusal_text(exc)}")
            wrote = wrote or (isinstance(exc, _StepIncomplete) and exc.wrote)
            return EXIT_INCOMPLETE if wrote else EXIT_REFUSED
        if changed:
            wrote = True
            print(f"  ✅ {step.description}")
        else:
            print(f"  · {step.description} — nothing left to do")
    return 0


async def retire(
    *,
    subject: str | None,
    enterprise_id: str | None,
    next_login: str,
    apply: bool,
    idp: Any | None = None,
    auth_service: Any | None = None,
) -> int:
    """Retire one personal tenant. Returns the process exit code."""
    _print_header("Retire Personal Tenant")
    policy = _NEXT_LOGIN_POLICIES[next_login]

    try:
        subject = _require_subject(subject)
        await _preflight_role()
        provider = _resolve_retirement_provider(idp)
        revoker = (
            auth_service if auth_service is not None else await _resolve_auth_service()
        )
        resolved_id = await _resolve_enterprise_id(
            subject=subject, enterprise_id=enterprise_id
        )
        state = await _read_state(resolved_id)
        if state is None:
            raise _Refused(
                f"No enterprise '{resolved_id}' exists. Check the id — a "
                "retired tenant keeps its enterprise row, so this is an "
                "absent tenant rather than a finished retirement. Nothing was "
                "written."
            )
        key = _assert_personal_tenant(state, subject=subject)
        accounts = await account_anchor.accounts_anchored_to(state.enterprise_id)
    except _Refused as exc:
        print(f"\n❌ {refusal_text(exc)}")
        return EXIT_REFUSED

    _describe(state, policy_flag=next_login, accounts=accounts)
    print(f"Derived key:  {key}")

    steps = _retirement_steps(
        state, policy=policy, idp=provider, auth_service=revoker, accounts=accounts
    )

    if not steps:
        print(
            "\nNo step of this retirement is outstanding, and no other next-login "
            "policy is recorded. Nothing was written.\n"
            "   This run does not repeat a token revocation that failed in an "
            "earlier one."
        )
        return EXIT_NOTHING_TO_DO

    if not apply:
        print("\nWould apply:")
        for step in steps:
            print(f"  · {step.description}")
        print(
            "\nDry run — nothing was written, on either side. Re-run with "
            "--apply to retire this tenant."
        )
        print(
            "   Cases, evidence and knowledge items are NOT removed by this "
            "command; the enterprise is soft-deleted, not deleted."
        )
        return 0

    print("\nApplying:")
    code = await _apply(steps)
    if steps[-1].name == "tokens_revoked" and steps[-1].failed:
        return code  # a re-run plans nothing; the failure said so (#3149)
    if code != 0:
        print(
            f"\n   Finish this retirement with:\n"
            f"     fm-personal-tenant retire --enterprise-id "
            f"{state.enterprise_id} --next-login {next_login} --apply"
        )
        return code

    print("\n✅ Retired.")
    if state.binding is None:
        print("   No binding names this tenant, so this run set no next-login policy.")
        return 0
    print(
        f"   Next-login policy: {next_login}, while a binding names this tenant. It "
        "counts only\n   for an account still anchored to this tenant."
    )
    if policy == RETIREMENT_POLICY_FRESH_TENANT:
        print("   An org-less sign-in may give that account a new personal enterprise.")
    else:
        print(
            "   That account is given no new personal enterprise; a sign-in refused "
            "for this\n   logs reason=personal_tenant_retired. To allow one:\n"
            f"     fm-personal-tenant retire --enterprise-id {state.enterprise_id} "
            "--next-login fresh-tenant --apply"
        )
    print(
        "   Neither policy applies to a sign-in from a company email domain: retiring "
        "a\n   personal tenant is not a way to bar an account."
    )
    return 0


# --------------------------------------------------------------------------- #
# re-anchor
# --------------------------------------------------------------------------- #


async def _load_user(subject: str):
    from faultmaven.infrastructure.persistence.user_repository import (
        SessionlessUserRepository,
    )

    users = SessionlessUserRepository()
    user = await users.get_by_sso(PROVIDER, subject)
    if user is None:
        raise _Refused(
            f"No account is linked to {PROVIDER} subject '{subject}'.\n"
            "   Nothing was written. Check the subject — it is the IdP's own "
            "opaque handle (user_01H…), never an email."
        )
    if not account_may_hold_credentials(user):
        # THE credential rule, one copy (``jwt_token_generator``). A deactivated
        # account moved into a company enterprise is a member that cannot sign
        # in and a membership row nobody expects.
        raise _Refused(
            f"Account {user.user_id} may not hold credentials (deactivated or "
            "deleted), so moving its anchor would grant a company enterprise "
            "a member that cannot sign in. Nothing was written."
        )
    return users, user


async def _load_company_enterprise(enterprise_id: str):
    from faultmaven.cli._tenant import EnterpriseRefused, bind_and_load_enterprise

    # Bind and check through the one helper every operator command uses: the
    # sentinel rule and the liveness predicate are the login's own, so this
    # command cannot accept a tenant a login would refuse — and the other three
    # commands cannot drift into a weaker version of the same check.
    try:
        enterprise = await bind_and_load_enterprise(enterprise_id)
    except EnterpriseRefused as exc:
        raise _Refused(refusal_text(exc)) from exc

    async with get_db_session() as session:
        state = await tenant_retirement.read_state(
            session, provider=PROVIDER, enterprise_id=enterprise_id
        )
    if state is None or state.mapping_provider_org_id is None:
        raise _Refused(
            f"Enterprise {enterprise_id} has no {PROVIDER} mapping, so no "
            "login can land in it and an account anchored there would be "
            "stranded.\n"
            "   Map it first with fm-provision-sso-org. Nothing was written."
        )
    if state.binding is not None or personal_key_of_slug(state.enterprise_slug):
        raise _Refused(
            f"Enterprise {enterprise_id} is itself a personal tenant. "
            "Moving an account into somebody's personal tenant is never the "
            "right operation. Nothing was written."
        )
    return enterprise


async def reanchor(*, subject: str, enterprise_id: str, apply: bool) -> int:
    """Move one account off its personal enterprise. Returns the exit code."""
    _print_header("Re-anchor Personal Account")

    try:
        subject = _require_subject(subject)
        await _preflight_role()
        users, user = await _load_user(subject)
        enterprise = await _load_company_enterprise(enterprise_id)

        async with get_db_session() as session:
            binding = await tenant_retirement.find_live_binding(
                session, provider=PROVIDER, provider_user_id=subject
            )
        current = getattr(user, "enterprise_id", None)
        already_moved = current == enterprise.enterprise_id
        anchor = await account_anchor.read_anchor(current)
        own_live_personal = binding is not None and binding.enterprise_id == current

        if anchor.kind is account_anchor.AnchorKind.ERASING:
            # Here and not only in the mover: the release below comes first.
            raise _Refused(
                f"Account {user.user_id} is anchored to enterprise {current}, "
                "which is being erased. No account leaves it. Nothing was written."
            )
        if not already_moved and not (
            anchor.kind is account_anchor.AnchorKind.ABSENT
            or anchor.kind is account_anchor.AnchorKind.RETIRED_PERSONAL
            or own_live_personal
        ):
            # The same narrowing the login makes, made here too: an account
            # moves OFF nothing, off a retirement, or off its own personal
            # tenant. Moving one between company enterprises is a manual
            # migration with different consequences, and is refused.
            raise _Refused(
                f"Account {user.user_id} is anchored to enterprise {current} "
                f"({anchor.kind.value}), which is neither absent, nor a retired "
                "personal tenant, nor its own live one.\n"
                "   This command moves an account OFF its personal tenant only. "
                "Nothing was written."
            )
    except _Refused as exc:
        print(f"\n❌ {refusal_text(exc)}")
        return EXIT_REFUSED

    print(f"\nAccount:      {user.username} <{user.email}> ({user.user_id})")
    print(f"Anchored to:  {current} ({anchor.kind.value})")
    print(f"Moving to:    {enterprise.enterprise_id} ({enterprise.name})")

    steps: list[Step] = []

    # Release FIRST (ADR-020 D3): the cases this account drives in any other
    # enterprise go back to their creators before the anchor moves. Once it
    # moves, the account can no longer read them, and a release after the move
    # could leave a driver pinned to cases nobody else can write.
    async with get_db_session() as session:
        stranded = [
            row
            for row in await case_driver_sql.list_cases_driven_by(session, user.user_id)
            if row[1] != enterprise.enterprise_id
        ]
    if stranded:

        async def _release_driven() -> bool:
            released = 0  # each release commits by itself
            for case_id, case_enterprise, creator_id, driver_id in stranded:
                details = CaseDriverChange(
                    case_id=case_id,
                    enterprise_id=case_enterprise,
                    from_driver_id=driver_id,
                    to_driver_id=creator_id,
                    reason=CaseDriverChangeReason.REANCHORED,
                    actor_user_id=None,
                ).audit_details()
                try:
                    async with get_db_session() as session:
                        released += await case_driver_sql.release_driver(
                            session,
                            case_id=case_id,
                            driver_id=driver_id,
                            enterprise_id=case_enterprise,
                            actor_user_id=None,
                            details=details,
                        )
                except Exception as exc:
                    raise _StepIncomplete(
                        f"case {case_id}: {refusal_text(exc)}. {released} case(s) "
                        "were handed back before it. Re-run the same command to "
                        "finish.",
                        wrote=released > 0,
                    ) from exc
            return released > 0

        steps.append(
            Step(
                "driver_released",
                f"hand the {len(stranded)} case(s) {user.user_id} drives outside "
                f"enterprise {enterprise.enterprise_id} back to their creators",
                _release_driven,
            )
        )

    if not already_moved:

        async def _move() -> bool:
            if not await account_anchor.move_account_anchor(
                users,
                user,
                to_enterprise_id=enterprise.enterprise_id,
                destination_is_personal=False,
                own_live_personal=own_live_personal,
            ):
                raise _StepIncomplete(
                    f"account {user.user_id} is not confirmed as anchored to "
                    f"enterprise {enterprise.enterprise_id}: the anchor rule refused "
                    "the move, or writing the account failed.\n"
                    "   This command's log (stderr) says which: "
                    "account_anchor_move_refused or account_anchor_move_failed.\n"
                    "   This run did not delete the account's personal-tenant "
                    "binding. Re-run the same command once the cause is fixed.",
                    wrote=False,
                )
            return True

        steps.append(
            Step(
                "anchor_moved",
                f"anchor {user.user_id} to enterprise " f"{enterprise.enterprise_id}",
                _move,
            )
        )

    # No membership step. Re-anchoring moves the account's ISOLATION anchor
    # (``users.enterprise_id``), which is the whole of what "belongs to this
    # company" means under ADR-017 D3. An ``organization_members`` row is a
    # BILLING fact created when somebody pays (D5), so this command must not
    # invent one — doing so would bill a cost centre for an account nobody had
    # added to it.

    if binding is not None:

        async def _retire_binding() -> bool:
            async with get_db_session() as session:
                return (
                    await tenant_retirement.delete_binding(
                        session, enterprise_id=binding.enterprise_id
                    )
                    is not None
                )

        steps.append(
            Step(
                "binding_retired",
                "delete the sso_personal_enterprises row, so a later "
                "org-less login does not resolve back into the personal tenant",
                _retire_binding,
            )
        )

    if not steps:
        print("\nAlready re-anchored — nothing to do. Nothing was written.")
        return EXIT_NOTHING_TO_DO

    if not apply:
        print("\nWould apply:")
        for step in steps:
            print(f"  · {step.description}")
        print("\nDry run — nothing was written. Re-run with --apply.")
        return 0

    print("\nApplying:")
    code = await _apply(steps)
    if code != 0:
        return code

    print("\n✅ Re-anchored.")
    if binding is not None:
        print(
            "   The personal tenant is now dormant: its cases stay where they "
            "are and nobody can enter it. Retire it when you are ready:\n"
            f"     fm-personal-tenant retire --enterprise-id "
            f"{binding.enterprise_id} --apply"
        )
    return 0


# --------------------------------------------------------------------------- #
# purge-idp-org
# --------------------------------------------------------------------------- #


async def purge_idp_org(
    *, provider_org_id: str, apply: bool, idp: Any | None = None
) -> int:
    """Remove one provider-side organization, named explicitly.

    Provisioning creates the IdP organization before the database transaction,
    so an attempt that minted one and then failed to commit leaves an
    organization with no tenant. This is how that residue is cleaned.

    It takes the **id**, never a subject: an id re-derived from a subject also
    names whatever tenant that subject holds now, and deleting *that* is how a
    cleanup becomes an outage.
    """
    _print_header("Purge Provider-Side Organization")
    try:
        provider = _resolve_retirement_provider(idp)
    except _Refused as exc:
        print(f"\n❌ {refusal_text(exc)}")
        return EXIT_REFUSED

    from faultmaven.infrastructure.persistence.models import SSOOrgMappingModel

    async with get_db_session() as session:
        mapping = await session.get(SSOOrgMappingModel, (PROVIDER, provider_org_id))
    if mapping is not None:
        print(
            f"\n❌ {PROVIDER}:{provider_org_id} is mapped to enterprise "
            f"{mapping.enterprise_id}, so it is a LIVE tenant's provider "
            "organization, not residue.\n"
            "   Retire the tenant instead:\n"
            f"     fm-personal-tenant retire --enterprise-id "
            f"{mapping.enterprise_id} --apply\n"
            "   Nothing was written."
        )
        return EXIT_REFUSED

    if not apply:
        print(
            f"\nWould apply:\n  · delete IdP organization {provider_org_id} "
            "and its memberships"
        )
        print("\nDry run — nothing was written. Re-run with --apply.")
        return 0

    try:
        outcome = await asyncio.to_thread(
            lambda: provider.retire_personal_organization(
                provider_org_id=provider_org_id
            )
        )
    except SSOProvisioningError as exc:
        if exc.memberships_deleted:
            print(f"\n❌ {refusal_text(exc)}")
            print(f"   {_memberships_removed(exc.memberships_deleted)}")
            print("   Re-run the same command to finish.")
            return EXIT_INCOMPLETE
        print(f"\n❌ {refusal_text(exc)}\n   No removal was confirmed.")
        return EXIT_REFUSED
    if outcome.organization_absent:
        if outcome.memberships_deleted:
            # Who removed the organization is not known: the SDK retries a
            # delete that got no answer, and the retry reports "not found".
            print(f"\n  · the IdP now reports no organization {provider_org_id}")
            print(
                f"  ✅ idp memberships confirmed removed: {outcome.memberships_deleted}"
            )
            return 0
        print(
            f"\nThe IdP now reports no organization {provider_org_id}. No membership "
            "removal was confirmed. Nothing is left to do."
        )
        return EXIT_NOTHING_TO_DO
    print(
        f"\n  ✅ removed IdP organization {provider_org_id} "
        f"(memberships confirmed removed: {outcome.memberships_deleted})"
    )
    return 0


# --------------------------------------------------------------------------- #
# entrypoint
# --------------------------------------------------------------------------- #


def _add_apply_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes (without it the command reports and writes nothing)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicitly request the default: report what would change, write nothing",
    )


def main() -> None:
    """Console entrypoint (``fm-personal-tenant``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        prog="fm-personal-tenant",
        description=_SUMMARY,
        epilog=(
            "Dry run is the default; pass --apply to write. Cases, evidence and "
            "knowledge items are never removed — the enterprise is "
            "soft-deleted. See docs/operations/sso-org-provisioning.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="operation", required=True)

    retire_parser = sub.add_parser(
        "retire",
        help="Take a personal tenant out of service",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    retire_parser.add_argument(
        "--subject",
        default=None,
        help="The IdP subject (user_01H…) whose LIVE personal tenant to retire",
    )
    retire_parser.add_argument(
        "--enterprise-id",
        default=None,
        help=(
            "The personal enterprise's id (an id, not a slug). Required once "
            "a retirement has started, because the subject binding is no "
            "longer live."
        ),
    )
    retire_parser.add_argument(
        "--next-login",
        choices=sorted(_NEXT_LOGIN_POLICIES),
        default="refuse",
        help=(
            "The policy to record for an account still anchored to this tenant: "
            "'refuse' (default) gives it no new personal enterprise, 'fresh-tenant' "
            "lets an org-less sign-in give it one. Neither moves the account. It is "
            "recorded on the binding, and a tenant no binding names records none"
        ),
    )
    _add_apply_flags(retire_parser)

    reanchor_parser = sub.add_parser(
        "re-anchor",
        help="Move an account off its personal enterprise onto a company one",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    reanchor_parser.add_argument(
        "--subject", required=True, help="The IdP subject (user_01H…) to move"
    )
    reanchor_parser.add_argument(
        "--enterprise-id",
        required=True,
        help="The mapped company enterprise to move them to (an id, not a slug)",
    )
    _add_apply_flags(reanchor_parser)

    purge_parser = sub.add_parser(
        "purge-idp-org",
        help="Remove a provider-side organization that no tenant claims",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    purge_parser.add_argument(
        "--provider-org-id",
        required=True,
        help="The provider's organization id (org_01H…), named explicitly",
    )
    _add_apply_flags(purge_parser)

    args = parser.parse_args()

    # --dry-run with --apply is a usage error, not a preference. The two
    # invocations differ by one flag, so an operator editing the previous
    # command can end up with both — and silently taking either branch reads as
    # the other.
    if args.dry_run and args.apply:
        parser.error(
            "--dry-run and --apply are mutually exclusive: --apply writes, and "
            "leaving it off is already a dry run."
        )

    if args.operation == "retire" and not args.subject and not args.enterprise_id:
        retire_parser.error(
            "pass --subject, --enterprise-id, or both (naming both is a "
            "cross-check: the command refuses if they disagree)."
        )

    # Once, ahead of all three operations: each one reads the database.
    require_persistent_database_or_exit()

    if args.operation == "retire":
        sys.exit(
            run_with_container(
                retire(
                    subject=args.subject,
                    enterprise_id=args.enterprise_id,
                    next_login=args.next_login,
                    apply=args.apply,
                )
            )
        )

    if args.operation == "purge-idp-org":
        sys.exit(
            run_with_container(
                purge_idp_org(provider_org_id=args.provider_org_id, apply=args.apply)
            )
        )

    sys.exit(
        run_with_container(
            reanchor(
                subject=args.subject,
                enterprise_id=args.enterprise_id,
                apply=args.apply,
            )
        )
    )


if __name__ == "__main__":
    main()
