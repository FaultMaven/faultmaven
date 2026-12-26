"""A sign-in that stops anywhere is finished by the next one (#3553).

A subject retired with ``fresh-tenant`` starts over: the binding and the
account's anchor move to the replacement tenant in one transaction, or neither
moves. The IdP membership follows that commit. The real ``retire``, login service
and repositories run on SQLite; only the identity provider is a double.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from faultmaven.config.settings import TenantProvider
from faultmaven.infrastructure.persistence.sessionless_enterprise_repository import (
    SessionlessEnterpriseRepository,
)
from faultmaven.infrastructure.persistence.user_repository import (
    SessionlessUserRepository,
)
from faultmaven.modules.auth.domain.services import sso_login_service
from faultmaven.modules.auth.domain.services.sso_login_service import (
    ERROR_FAILED,
    ERROR_ORG_UNMAPPED,
    ERROR_USER_INACTIVE,
)
from faultmaven.modules.auth.exceptions import SSOProvisioningError
from faultmaven.modules.auth.infrastructure.repositories import (
    sso_personal_enterprise_repository,
)
from faultmaven.modules.auth.infrastructure.repositories.sso_org_mapping_repository import (  # noqa: E501
    SessionlessSSOOrgMappingRepository,
)
from faultmaven.modules.auth.infrastructure.repositories.sso_personal_enterprise_repository import (  # noqa: E501
    SessionlessSSOPersonalEnterpriseRepository,
)
from tests.unit.cli.test_personal_tenant_cli import (  # noqa: F401
    ENT_A,
    ENT_B,
    ENT_CO,
    SLUG_A,
    SUBJECT_A,
    USER_A,
    _exec,
    _retire,
    _rows,
    _snapshot,
    db,
    sqlite_role_preflight,
)
from tests.unit.modules.auth.test_sso_personal_tenant import (  # noqa: F401
    INDIVIDUAL,
    FakeProvider,
    as_tenant_provider,
    build_service,
    isolate_settings,
    redirect_params,
    run_callback,
    store,
    switch,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.security,
    pytest.mark.usefixtures("restore_tenant_context"),
]


class _Personal(SessionlessSSOPersonalEnterpriseRepository):
    """The real repository, with a step run once before its write or after it."""

    before_write = after_write = None

    async def provision(self, **kwargs):
        step, self.before_write = self.before_write, None
        if step is not None:
            await step()
        written = await super().provision(**kwargs)
        step, self.after_write = self.after_write, None
        if step is not None:
            await step()
        return written


class _Idp(FakeProvider):
    """Reports a member's organization on every later sign-in, as AuthKit does."""

    database = ""

    def ensure_personal_membership(self, *, provider_user_id, organization_id):
        super().ensure_personal_membership(
            provider_user_id=provider_user_id, organization_id=organization_id
        )
        self.identity = dataclasses.replace(
            self.identity, organization_id=organization_id
        )
        with closing(sqlite3.connect(self.database)) as fresh:
            assert fresh.execute(
                "SELECT 1 FROM sso_org_mappings WHERE provider_org_id = ?",
                (organization_id,),
            ).fetchone(), "a member of an organization no committed row maps"


class _ProcessStopped(BaseException):
    """Not an ``Exception``: no handler in the sign-in sees it."""


@pytest.fixture
def service(db, store, as_tenant_provider, switch):  # noqa: F811
    as_tenant_provider(TenantProvider.MULTI)
    switch(True)
    idp = _Idp(dataclasses.replace(INDIVIDUAL, provider_user_id=SUBJECT_A))
    idp.database = db.url.database
    return build_service(
        store,
        provider=idp,
        users=SessionlessUserRepository(),
        mappings=SessionlessSSOOrgMappingRepository(),
        personal=_Personal(),
        enterprises=SessionlessEnterpriseRepository(),
    )


async def _sign_in(service) -> str:
    params = redirect_params(await run_callback(service))
    return "ok" if "code" in params else params["error"]


async def _placement(engine) -> list:
    """The subject's binding, the account's anchor, and the live tenants."""
    return [
        await _rows(engine, sql, {"s": SUBJECT_A, "slug": SLUG_A})
        for sql in (
            "SELECT enterprise_id, retirement_state FROM sso_personal_enterprises "
            "WHERE subject = :s",
            "SELECT enterprise_id FROM users WHERE sso_provider_id = :s",
            "SELECT enterprise_id FROM enterprises "
            "WHERE slug = :slug AND deleted_at IS NULL",
        )
    ]


def _assert_moved_together(placement) -> str:
    """Binding and account both name the one live tenant. Returns its id."""
    binding, account, live = placement
    assert len(live) == 1, "not exactly one replacement tenant"
    assert binding == [(live[0][0], None)]
    assert account == live
    return live[0][0]


async def test_a_fresh_tenant_retirement_provisions_a_new_one(
    db, service  # noqa: F811
):
    await _retire(db, next_login="fresh-tenant")
    bystander = await _snapshot(db, ENT_B)

    assert await _sign_in(service) == "ok"

    assert _assert_moved_together(await _placement(db)) != ENT_A
    assert await _snapshot(db, ENT_B) == bystander


@pytest.mark.parametrize("stop", [SSOProvisioningError("down"), _ProcessStopped()])
async def test_an_interrupted_sign_in_is_finished_by_the_next(
    db, service, stop  # noqa: F811
):
    """Stopped at the first step after the commit: the membership call fails, or
    the process ends there."""
    await _retire(db, next_login="fresh-tenant")

    service._provider.membership_error = stop
    if isinstance(stop, _ProcessStopped):
        with pytest.raises(_ProcessStopped):
            await _sign_in(service)
    else:
        assert await _sign_in(service) == ERROR_FAILED
    service._provider.membership_error = None
    replacement = _assert_moved_together(await _placement(db))

    assert await _sign_in(service) == "ok"
    assert _assert_moved_together(await _placement(db)) == replacement


async def test_a_first_sign_up_whose_write_fails_joins_no_organization(
    db, service, monkeypatch  # noqa: F811
):
    """The database fails with the tenant's rows written but not committed. A
    member would be sent to an unmapped organization on every later sign-in."""
    idp = service._provider
    idp.identity = dataclasses.replace(
        INDIVIDUAL, provider_user_id="user_01NEW", email="new@gmail.com"
    )

    async def _fail(*_args, **_kwargs):
        raise RuntimeError("the database went away")

    with monkeypatch.context() as patched:
        patched.setattr(
            sso_personal_enterprise_repository, "move_anchor_with_binding", _fail
        )
        assert await _sign_in(service) == ERROR_FAILED
    assert idp.membership_calls == []

    assert await _sign_in(service) == "ok"
    assert idp.membership_calls == [("user_01NEW", idp._personal_org_id)]
    assert await _sign_in(service) == "ok", "the mapped sign-in that follows"


#: What makes the account ineligible, and the refusal an ordinary sign-in gets.
_INELIGIBLE = {
    "refuse": (
        "UPDATE sso_personal_enterprises SET retirement_state = 'refuse' "
        "WHERE enterprise_id = :retired",
        ERROR_ORG_UNMAPPED,
    ),
    "unfinished": (
        "INSERT INTO sso_org_mappings (provider, provider_org_id, enterprise_id) "
        "VALUES ('workos', 'org_01LEFT', :retired)",
        ERROR_ORG_UNMAPPED,
    ),
    "company": (
        "UPDATE users SET enterprise_id = :company WHERE enterprise_id = :retired",
        ERROR_ORG_UNMAPPED,
    ),
    "deactivated": (
        "UPDATE users SET is_active = 0 WHERE enterprise_id = :retired",
        ERROR_USER_INACTIVE,
    ),
    "deleted": (
        "UPDATE users SET deleted_at = updated_at WHERE enterprise_id = :retired",
        ERROR_USER_INACTIVE,
    ),
}


@pytest.mark.parametrize("change,refusal", _INELIGIBLE.values(), ids=_INELIGIBLE)
@pytest.mark.parametrize("during", [True, False], ids=["during", "before"])
async def test_an_ineligible_account_is_not_moved(
    db, service, change, refusal, during  # noqa: F811
):
    """Whether it became so before the sign-in or between its check and its
    write, nothing is written and the next sign-in gets the ordinary refusal."""
    await _retire(db, next_login="fresh-tenant")
    after_change = []

    async def _change():
        await _exec(db, change, {"retired": ENT_A, "company": ENT_CO})
        after_change.append(await _placement(db))

    if during:
        service._personal_enterprises.before_write = _change
        assert await _sign_in(service) == ERROR_FAILED
    else:
        await _change()

    assert await _sign_in(service) == refusal
    assert service._provider.membership_calls == []
    assert [await _placement(db)] == after_change
    assert after_change[0][2] == [], "a replacement tenant was stored"


async def test_a_sign_in_overtaken_by_another_adopts_its_tenant(
    db, service  # noqa: F811
):
    """SQLite runs them one after the other; PostgreSQL's lane races them. The
    other stopped before its membership, so this one finishes it, in the
    organization the winner stored and not in one the provider named to it."""
    await _retire(db, next_login="fresh-tenant")
    first = []
    idp = service._provider

    async def _other_sign_in():
        idp._personal_org_id = "org_01WINNER"
        idp.membership_error = SSOProvisioningError("down")
        assert await _sign_in(service) == ERROR_FAILED
        idp.membership_error = None
        idp._personal_org_id = "org_01LATER"
        first.append(_assert_moved_together(await _placement(db)))

    service._personal_enterprises.before_write = _other_sign_in

    assert await _sign_in(service) == "ok"
    assert [_assert_moved_together(await _placement(db))] == first
    assert idp.membership_calls == [(SUBJECT_A, "org_01WINNER")] * 2


async def test_a_tenant_withdrawn_before_its_membership_gets_no_member(
    db, service, monkeypatch  # noqa: F811
):
    """An operator retires the new tenant after its commit. The sign-in is
    refused with a logged reason, and the next one starts over again."""
    await _retire(db, next_login="fresh-tenant")

    async def _withdrawn():
        await _retire(db, next_login="fresh-tenant")

    service._personal_enterprises.after_write = _withdrawn
    log = Mock()
    with monkeypatch.context() as patched:
        patched.setattr(sso_login_service, "logger", log)
        assert await _sign_in(service) == ERROR_FAILED
        assert service._provider.membership_calls == []
        assert await _sign_in(service) == "ok"

    reasons = [call.kwargs.get("reason") for call in log.warning.call_args_list]
    assert reasons.count("personal_tenant_withdrawn") == 1
    _assert_moved_together(await _placement(db))


async def test_a_sign_in_does_not_return_an_account_to_a_retired_tenant(
    db, service, monkeypatch  # noqa: F811
):
    """It resolved the old tenant while that was live. Before it reads the
    account, the tenant is retired and another sign-in starts over."""
    read, users = service._users.get_by_sso, service._users
    started_over = []

    async def _overtaken(provider, subject):
        if not started_over:
            started_over.append(None)
            await _retire(db, next_login="fresh-tenant")
            assert await _sign_in(service) == "ok"
            started_over.append(await _placement(db))
        return await read(provider, subject)

    monkeypatch.setattr(users, "get_by_sso", _overtaken)

    assert await _sign_in(service) == ERROR_FAILED
    assert await _placement(db) == started_over[1]
    _assert_moved_together(started_over[1])
    assert await _sign_in(service) == "ok"


async def test_a_subject_with_no_account_is_created_in_the_new_tenant(
    db, service  # noqa: F811
):
    """The policy is about an account; with none there is no anchor to move."""
    await _retire(db, next_login="refuse")
    await _exec(db, "DELETE FROM users WHERE user_id = :u", {"u": USER_A})

    assert await _sign_in(service) == "ok"
    _assert_moved_together(await _placement(db))
