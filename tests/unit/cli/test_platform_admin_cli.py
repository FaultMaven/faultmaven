"""``fm-promote-platform-admin`` / ``fm-demote-platform-admin`` behaviour (#887).

These commands are the only way a deployment operator comes into existence
(ADR-012 D9: no login path grants elevated roles), so what they write to an
account is an auth critical path and gets behavioural coverage, not just a
"the entrypoint resolves" smoke test.

The store and container are mocked — the questions here are *which roles end up
on the account* and *what the operator is told* — but the account itself is a
real :class:`DevUser`, so ``__post_init__``'s least-privilege default and the
real field names are in the loop. A dict or SimpleNamespace stand-in would let a
typo in an attribute name pass.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from faultmaven.bootstrap.data_init import DEFAULT_ADMIN_USERNAME
from faultmaven.cli import demote_platform_admin, promote_platform_admin
from faultmaven.exceptions import UserLookupFailed
from faultmaven.models.interfaces_operator_audit import OperatorAction
from faultmaven.modules.auth.contracts import (
    PLATFORM_ADMIN_ROLE,
    PLATFORM_ADMIN_ROLE_SET,
)
from faultmaven.modules.auth.domain.models.auth import DevUser
from faultmaven.modules.auth.exceptions import (
    TokenRevocationIncomplete,
    revocation_outcome,
)

pytestmark = pytest.mark.unit


def _user(username="alice", roles=None) -> DevUser:
    return DevUser(
        user_id="225bae2f-f459-4a54-9c08-2da5c2b3a961",
        username=username,
        email=f"{username}@dev.faultmaven.local",
        display_name=username.title(),
        created_at=datetime.now(timezone.utc),
        roles=roles,
    )


@pytest.fixture
def store():
    """A user store that hands back whatever ``update_user`` was given."""
    store = AsyncMock()
    store.update_user.side_effect = lambda user: user
    return store


@pytest.fixture
def audit(monkeypatch):
    """Capture the operator-role audit calls both CLIs make (fm#1050).

    Substituted rather than allowed through: ``record_operator_role_change``
    opens a real database session, and these are unit tests. The recorder keeps
    the kwargs so tests can assert *what* was recorded, not merely that
    something was.
    """
    recorder = AsyncMock()
    # The grant is audited by its single writer in ``bootstrap.data_init``, not
    # by the promote CLI, so that the startup re-grant is covered too — patch it
    # where it is looked up. The demote path calls it directly.
    monkeypatch.setattr(
        "faultmaven.cli._operator_role_audit.record_operator_role_change", recorder
    )
    monkeypatch.setattr(demote_platform_admin, "record_operator_role_change", recorder)
    return recorder


@pytest.fixture
def auth_service():
    """An auth service whose revocation succeeds and records the watermark."""
    service = AsyncMock()
    service.revoke_user_tokens.return_value = datetime.now(timezone.utc)
    return service


@pytest.fixture
def wire(monkeypatch, store, audit, auth_service):
    """Point both CLI modules' container at ``store``."""

    def _wire(module, user):
        container = AsyncMock()
        container.get_user_store = lambda: store
        container.get_auth_service = lambda: auth_service
        store.get_user_by_username.return_value = user
        monkeypatch.setattr(module, "container", container)
        return store

    return _wire


# =============================================================================
# Promote
# =============================================================================


async def test_promote_grants_exactly_the_missing_operator_roles(wire, store):
    user = _user(roles=["user"])
    wire(promote_platform_admin, user)

    assert await promote_platform_admin.promote_to_platform_admin("alice") is True

    store.update_user.assert_awaited_once()
    written = store.update_user.await_args.args[0]
    # The whole operator set, and nothing beyond it.
    assert set(written.roles) == set(PLATFORM_ADMIN_ROLE_SET)
    # Pre-existing roles are preserved, not replaced.
    assert written.roles[0] == "user"


async def test_promote_repairs_a_partially_granted_account(wire, store):
    """Holding platform_admin without the org-scoped admin is a real state — an
    operator with no authority inside its own organization. The promote path
    must complete the set rather than report "already an admin" and leave it."""
    user = _user(roles=["user", PLATFORM_ADMIN_ROLE])
    wire(promote_platform_admin, user)

    assert await promote_platform_admin.promote_to_platform_admin("alice") is True

    written = store.update_user.await_args.args[0]
    assert set(written.roles) == set(PLATFORM_ADMIN_ROLE_SET)
    assert "admin" in written.roles


async def test_promote_is_idempotent_and_writes_nothing(wire, store, capsys):
    user = _user(roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(promote_platform_admin, user)

    assert await promote_platform_admin.promote_to_platform_admin("alice") is True

    store.update_user.assert_not_awaited()
    assert "already holds every operator role" in capsys.readouterr().out


async def test_promote_reports_not_found_and_writes_nothing(wire, store, capsys):
    wire(promote_platform_admin, None)

    assert await promote_platform_admin.promote_to_platform_admin("ghost") is False

    store.update_user.assert_not_awaited()
    out = capsys.readouterr().out
    assert "not found" in out
    # The hint must be usable where the command runs — a pod has no checkout.
    assert "/api/v1/admin/users" in out


def test_promote_main_exits_1_when_the_user_is_missing(wire, store):
    wire(promote_platform_admin, None)

    with pytest.raises(SystemExit) as exc:
        _run_main(promote_platform_admin, ["fm-promote-platform-admin", "ghost"])
    assert exc.value.code == 1


def test_promote_main_rejects_extra_arguments(wire, store):
    """argparse, not ``len(sys.argv) < 2`` — a second positional is an error,
    not silently ignored."""
    with pytest.raises(SystemExit) as exc:
        _run_main(promote_platform_admin, ["fm-promote-platform-admin", "a", "b"])
    assert exc.value.code == 2  # argparse usage error


def test_promote_main_requires_a_username():
    with pytest.raises(SystemExit) as exc:
        _run_main(promote_platform_admin, ["fm-promote-platform-admin"])
    assert exc.value.code == 2


# =============================================================================
# Demote
# =============================================================================


async def test_demote_removes_everything_promotion_granted(wire, store):
    """Demotion is the inverse of promotion (#1040 item 3).

    It used to remove only `platform_admin` and leave the org-scoped `admin`
    that `PLATFORM_ADMIN_ROLE_SET` grants alongside it, so promote-then-demote
    left the account holding in-org authority it never had — deployment reach
    revoked, org authority silently added and kept. Latent only while org roles
    enforce nothing at the API surface (#1040 item 1); a real privilege residue
    the moment they do.

    The base `user` marker stays: it grants nothing, and an empty role list is
    not a state the rest of the system expects.
    """
    user = _user(username="bob", roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(demote_platform_admin, user)

    assert await demote_platform_admin.demote_from_platform_admin("bob") is True

    written = store.update_user.await_args.args[0]
    assert PLATFORM_ADMIN_ROLE not in written.roles
    assert "admin" not in written.roles
    assert written.roles == ["user"]


async def test_keep_org_admin_leaves_the_org_role_in_place(wire, store, capsys):
    """The escape hatch for an account that held org `admin` independently.

    Nothing records which grant a role came from, so this command cannot tell a
    promotion's `admin` from one the account has held since before it was ever
    an operator. Removing it by default is the safe direction — a wrongly
    stripped org role is re-granted through the audited org-role API, while a
    wrongly retained one is invisible privilege — and this flag is how an
    operator who *does* know says so.
    """
    user = _user(username="bob", roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(demote_platform_admin, user)

    assert (
        await demote_platform_admin.demote_from_platform_admin(
            "bob", keep_org_admin=True
        )
        is True
    )

    written = store.update_user.await_args.args[0]
    assert PLATFORM_ADMIN_ROLE not in written.roles
    assert "admin" in written.roles
    assert "--keep-org-admin" in capsys.readouterr().out


async def test_keep_org_admin_keeps_only_the_org_admin(wire, store, monkeypatch):
    """The flag must stay as narrow as its name, even if the grant set grows.

    Written as "keep everything that is not platform_admin" this passes today —
    the set has exactly two entries — and silently widens the moment a third is
    added, leaving that new grant behind on every demotion. Which is the
    privilege residue #1040 item 3 just removed, arriving through the flag meant
    to be the careful option.

    So the grant set is extended here rather than trusted at its current size.
    """
    monkeypatch.setattr(
        demote_platform_admin,
        "OPERATOR_GRANTED_ROLES",
        ["admin", "some_future_operator_grant", PLATFORM_ADMIN_ROLE],
    )
    user = _user(
        username="bob",
        roles=["user", "admin", "some_future_operator_grant", PLATFORM_ADMIN_ROLE],
    )
    wire(demote_platform_admin, user)

    assert (
        await demote_platform_admin.demote_from_platform_admin(
            "bob", keep_org_admin=True
        )
        is True
    )

    written = store.update_user.await_args.args[0]
    assert "admin" in written.roles, "the flag's whole purpose"
    assert PLATFORM_ADMIN_ROLE not in written.roles
    assert "some_future_operator_grant" not in written.roles, (
        "--keep-org-admin retained a grant that is not the org admin role; the "
        "flag has widened past its name"
    )


async def test_demote_audits_what_was_actually_removed(wire, store, audit):
    """An account that never held the org role must not leave a trail saying it did.

    `roles_changed` is the record a reviewer reads to reconstruct a privilege
    change. Recording the *intent* (both roles) rather than the effect would
    describe a revocation that never happened — on the one table that exists
    precisely because operator privilege changes were going unrecorded (fm#1050).
    """
    wire(
        demote_platform_admin,
        _user(username="bob", roles=["user", PLATFORM_ADMIN_ROLE]),
    )

    assert await demote_platform_admin.demote_from_platform_admin("bob") is True

    kwargs = audit.await_args.kwargs
    assert kwargs["roles_changed"] == [PLATFORM_ADMIN_ROLE]


async def test_demote_is_a_no_op_on_a_non_operator(wire, store, capsys):
    user = _user(username="bob", roles=["user"])
    wire(demote_platform_admin, user)

    assert await demote_platform_admin.demote_from_platform_admin("bob") is True

    store.update_user.assert_not_awaited()
    assert "is not a platform admin" in capsys.readouterr().out


async def test_demoting_the_bootstrap_account_warns_that_startup_re_grants(
    wire, store, monkeypatch, capsys
):
    """``assign_operator_roles`` runs on EVERY startup, so this demotion does
    not survive a restart. Saying so is the contract data_init.py documents —
    reporting a success that quietly reverts would be worse than refusing."""
    user = _user(username=DEFAULT_ADMIN_USERNAME, roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(demote_platform_admin, user)
    monkeypatch.setattr("builtins.input", lambda *_: "yes")

    assert (
        await demote_platform_admin.demote_from_platform_admin(DEFAULT_ADMIN_USERNAME)
        is True
    )

    out = capsys.readouterr().out
    assert "bootstrap operator account" in out
    assert "undone by the next restart" in out
    store.update_user.assert_awaited_once()


async def test_declining_the_bootstrap_prompt_writes_nothing(
    wire, store, monkeypatch, capsys
):
    user = _user(username=DEFAULT_ADMIN_USERNAME, roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(demote_platform_admin, user)
    monkeypatch.setattr("builtins.input", lambda *_: "no")

    assert (
        await demote_platform_admin.demote_from_platform_admin(DEFAULT_ADMIN_USERNAME)
        is False
    )

    store.update_user.assert_not_awaited()
    assert "Cancelled" in capsys.readouterr().out


async def test_demote_reports_not_found_and_writes_nothing(wire, store, capsys):
    wire(demote_platform_admin, None)

    assert await demote_platform_admin.demote_from_platform_admin("ghost") is False

    store.update_user.assert_not_awaited()
    assert "not found" in capsys.readouterr().out


def test_demote_main_rejects_extra_arguments():
    with pytest.raises(SystemExit) as exc:
        _run_main(demote_platform_admin, ["fm-demote-platform-admin", "a", "b"])
    assert exc.value.code == 2


def _run_main(module, argv):
    """Invoke a CLI module's ``main()`` with a given argv."""
    import sys

    original = sys.argv
    sys.argv = argv
    try:
        module.main()
    finally:
        sys.argv = original


# =============================================================================
# Audit trail (fm#1050)
#
# Granting platform_admin is the highest-privilege operation the deployment
# offers, and it recorded nothing: after the fm#819 cutover the audit table held
# one row (SSO JIT provisioning) and none for the promotion.
# =============================================================================


async def test_promote_records_the_grant(wire, store, audit):
    wire(promote_platform_admin, _user(roles=["user"]))

    assert await promote_platform_admin.promote_to_platform_admin("alice") is True

    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["action"] is OperatorAction.ROLE_GRANTED
    assert kwargs["user"].username == "alice"
    assert PLATFORM_ADMIN_ROLE in kwargs["roles_changed"]
    assert kwargs["invoked_via"] == "fm-promote-platform-admin"


async def test_demote_records_the_revocation(wire, store, audit):
    wire(demote_platform_admin, _user(roles=list(PLATFORM_ADMIN_ROLE_SET)))

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True

    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["action"] is OperatorAction.ROLE_REVOKED
    # Both halves of the grant, because this account held both (#1040 item 3).
    assert kwargs["roles_changed"] == ["admin", PLATFORM_ADMIN_ROLE]
    assert kwargs["invoked_via"] == "fm-demote-platform-admin"


async def test_a_no_op_promotion_records_nothing(wire, store, audit):
    """No privilege changed, so there is no privilege change to record.
    Recording one would put an event in the trail that never happened."""
    wire(promote_platform_admin, _user(roles=list(PLATFORM_ADMIN_ROLE_SET)))

    assert await promote_platform_admin.promote_to_platform_admin("alice") is True
    audit.assert_not_awaited()


async def test_a_no_op_demotion_records_nothing(wire, store, audit):
    wire(demote_platform_admin, _user(roles=["user"]))

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True
    audit.assert_not_awaited()


async def test_promote_reports_failure_when_the_grant_cannot_be_recorded(
    wire, store, audit, capsys
):
    """The roles are already persisted, so this cannot un-grant them — but it
    must not report success either. An unrecorded privilege escalation that
    exits 0 is the exact failure fm#1050 is about."""
    wire(promote_platform_admin, _user(roles=["user"]))
    audit.side_effect = RuntimeError("operator_access_audit is unreachable")

    assert await promote_platform_admin.promote_to_platform_admin("alice") is False

    out = capsys.readouterr().out
    assert "audit record failed" in out
    assert "WERE granted" in out, "must not imply the grant was rolled back"
    assert "NOT repair" in out, "a retry is idempotent and would audit nothing"


async def test_demote_revokes_outstanding_tokens(wire, store, auth_service):
    """Access tokens carry `roles` in their claims, so until the user's
    revocation watermark moves the demoted operator keeps cross-tenant reach.
    The HTTP role paths already revoke; this one did not (fm#1050)."""
    user = _user(roles=list(PLATFORM_ADMIN_ROLE_SET))
    wire(demote_platform_admin, user)

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True

    auth_service.revoke_user_tokens.assert_awaited_once_with(user.user_id)


async def test_demote_still_demotes_when_revocation_fails(
    wire, store, auth_service, capsys
):
    """Deliberately the opposite posture to fm-remove-org-member, which refuses.
    The role is already off the account; failing closed here would mean handing
    platform_admin back permanently to avoid a window of one token lifetime."""
    wire(demote_platform_admin, _user(roles=list(PLATFORM_ADMIN_ROLE_SET)))
    auth_service.revoke_user_tokens.side_effect = RuntimeError("redis is down")

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True

    out = capsys.readouterr().out
    assert "token revocation did not complete" in out
    assert "STILL VALID" in out, "the window must be stated"
    assert "redis is down" not in out


async def test_demote_without_an_auth_service_states_the_surviving_claims(
    wire, store, monkeypatch, capsys
):
    """Nothing was revoked, so every access token issued before now is still
    valid, and what it reaches is its own claims until it expires (#3149)."""
    wire(demote_platform_admin, _user(roles=list(PLATFORM_ADMIN_ROLE_SET)))
    demote_platform_admin.container.get_auth_service = lambda: None

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True

    out = capsys.readouterr().out
    assert "Access tokens issued to 'alice' before now are STILL VALID." in out
    assert "a refresh re-reads the account's roles and mints without it" in out
    assert "keeps platform-admin reach" not in out


_WATERMARK = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("code", "watermark"),
    [
        ("REVOCATION_STAMP_LATE", _WATERMARK),
        ("REVOCATION_STAMP_FAILED", _WATERMARK),
        ("REVOCATION_WRITE_FAILED", None),
    ],
)
async def test_a_failed_demote_revocation_states_what_is_in_force(
    wire, store, auth_service, capsys, code, watermark
):
    """#3149: the outcome is read off the exception. A landed watermark refuses
    every token issued up to it, so "STILL VALID" is said only when none
    landed; the reach, the claims of an access token issued before now (a
    refresh re-reads the account's roles), is said only then too."""
    wire(demote_platform_admin, _user(roles=list(PLATFORM_ADMIN_ROLE_SET)))
    auth_service.revoke_user_tokens.side_effect = TokenRevocationIncomplete(
        "secret-detail", error_code=code, watermark_before=watermark
    )

    assert await demote_platform_admin.demote_from_platform_admin("alice") is True

    out = capsys.readouterr().out
    expected = revocation_outcome(
        auth_service.revoke_user_tokens.side_effect,
        "Access tokens issued to 'alice' before now are STILL VALID.",
    )
    assert f"token revocation did not complete: {expected}" in out
    assert f"TokenRevocationIncomplete[{code}]" in out
    assert ("STILL VALID" in out) is (watermark is None)
    if watermark is not None:
        assert f"at or after {watermark.isoformat()} IS in force" in out
    assert ("'platform_admin' included" in out) is (watermark is None)
    assert "keeps platform-admin reach" not in out
    assert "secret-detail" not in out


async def test_the_startup_regrant_is_audited_too(store, audit):
    """The gap that made the trail lie.

    ``assign_operator_roles`` runs on EVERY startup. Auditing in the promote
    CLI left this path silent, so demote + restart produced a trail showing a
    revocation and no re-grant while the account held ``platform_admin`` again.
    """
    from faultmaven.bootstrap.data_init import assign_operator_roles

    user = _user(roles=["user"])

    _user_out, granted, audit_error = await assign_operator_roles(store, user)

    assert granted, "nothing was granted, so the test asserts nothing"
    assert audit_error is None
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["action"] is OperatorAction.ROLE_GRANTED
    assert (
        kwargs["invoked_via"] == "startup-regrant"
    ), "the trail must distinguish an automatic re-grant from a hand-run one"


async def test_a_startup_audit_failure_does_not_break_the_grant(store, audit):
    """Startup must not fail over an audit sink: a standalone deployment with no
    operator is unusable. The error is returned, not raised."""
    from faultmaven.bootstrap.data_init import assign_operator_roles

    audit.side_effect = RuntimeError("operator_access_audit is unreachable")

    user, granted, audit_error = await assign_operator_roles(
        store, _user(roles=["user"])
    )

    assert PLATFORM_ADMIN_ROLE in user.roles, "the grant must still have landed"
    assert granted
    assert isinstance(audit_error, RuntimeError)


# =============================================================================
# The audit writer itself
#
# Everything above substitutes ``record_operator_role_change``, so nothing above
# would notice if its kwargs, its action values, or its deployment-mode
# resolution were wrong. These exercise the real function against a stand-in
# repository.
# =============================================================================


async def test_the_audit_writer_records_the_subject_and_the_roles(monkeypatch):
    from faultmaven.cli import _operator_role_audit as mod

    recorded = {}

    class _Repo:
        async def record_access(self, **kwargs):
            recorded.update(kwargs)

    monkeypatch.setattr(
        "faultmaven.infrastructure.persistence."
        "sessionless_operator_audit_repository.SessionlessOperatorAuditRepository",
        _Repo,
    )

    user = _user(roles=list(PLATFORM_ADMIN_ROLE_SET))
    await mod.record_operator_role_change(
        action=OperatorAction.ROLE_GRANTED,
        user=user,
        roles_changed=[PLATFORM_ADMIN_ROLE],
        invoked_via="fm-promote-platform-admin",
    )

    # The row is keyed on the account whose operator status changed, so
    # list_access(operator_user_id=...) returns their promotion alongside their
    # accesses and their demotion.
    assert recorded["operator_user_id"] == user.user_id
    assert recorded["operator_username"] == user.username
    assert recorded["action"] is OperatorAction.ROLE_GRANTED
    # Deployment-scoped: no organization to name.
    assert recorded["target_enterprise_id"] is None
    assert recorded["details"]["roles_changed"] == [PLATFORM_ADMIN_ROLE]
    assert recorded["details"]["invoked_via"] == "fm-promote-platform-admin"
    # The human who ran kubectl exec is not authenticated; say so rather than
    # leave it to be inferred from a null.
    assert recorded["details"]["actor"] == "unauthenticated_cli"


@pytest.mark.parametrize(
    "action", [OperatorAction.ROLE_GRANTED, OperatorAction.ROLE_REVOKED]
)
def test_the_role_actions_are_values_migration_042_admits(action):
    """The enum and the CHECK constraint must not drift.

    The baseline's ``operator_access_audit_action_valid`` pins ``action`` to the
    four values migrations 035 and 042 arrived at; a value spelled differently in
    Python would be rejected at INSERT time — on the append-only table, during a
    privilege change, which is the worst place to discover it.
    """
    import re
    from pathlib import Path

    migration = next(Path("alembic/versions").glob("*_enterprise_baseline.py"))
    admitted = set(
        re.findall(
            r"'([a-z_]+)'",
            re.search(r'"(action IN \([^)]*\))"', migration.read_text()).group(1),
        )
    )
    assert (
        action.value in admitted
    ), f"{action.value!r} is not in the CHECK constraint {sorted(admitted)}"


# =============================================================================
# A failed lookup is not "not found" (#1043)
# =============================================================================
#
# Both commands used to print `User 'alice' not found` when the user store threw
# — a transient database error, an exhausted pool, a role problem. The operator
# then went looking for the right username while the promotion or demotion they
# came to make had not happened and the real fault was invisible. These are the
# operator paths #1043 names, so they get the assertion.


@pytest.mark.parametrize(
    ("module", "entrypoint"),
    [
        (promote_platform_admin, "promote_to_platform_admin"),
        (demote_platform_admin, "demote_from_platform_admin"),
    ],
    ids=["promote", "demote"],
)
async def test_a_failed_lookup_is_reported_as_a_failure_not_as_not_found(
    wire, store, capsys, module, entrypoint
):
    wire(module, None)
    store.get_user_by_username.side_effect = UserLookupFailed(
        "connection pool exhausted", lookup="username", identifier="alice"
    )

    assert await getattr(module, entrypoint)("alice") is False

    out = capsys.readouterr().out
    assert "FAILED" in out
    assert "not 'user not found'" in out
    assert "nothing was changed" in out
    # The listing hint belongs on the absent-account path only: it tells the
    # operator to go check the username, which is the wrong next step when the
    # store is what is broken.
    assert "/api/v1/admin/users" not in out
    store.update_user.assert_not_awaited()
