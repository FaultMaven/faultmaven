"""A subject retired with ``fresh-tenant`` starts over (#3553).

The subject's binding and the account's anchor move to the replacement tenant in
one transaction, or neither moves. The real ``retire``, login service and
repositories run on SQLite; only the identity provider is a double.
"""

from __future__ import annotations

import dataclasses

import pytest

from faultmaven.config.settings import TenantProvider
from faultmaven.infrastructure.persistence.sessionless_enterprise_repository import (
    SessionlessEnterpriseRepository,
)
from faultmaven.infrastructure.persistence.user_repository import (
    SessionlessUserRepository,
)
from faultmaven.modules.auth.domain.services.sso_login_service import (
    ERROR_FAILED,
    ERROR_ORG_UNMAPPED,
    ERROR_USER_INACTIVE,
)
from faultmaven.modules.auth.exceptions import SSOProvisioningError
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
    """The real repository, with a step run once between check and write."""

    before_write = None

    async def provision(self, **kwargs):
        step, self.before_write = self.before_write, None
        if step is not None:
            await step()
        return await super().provision(**kwargs)


class _ProcessStopped(BaseException):
    """Not an ``Exception``: no handler in the sign-in sees it."""


@pytest.fixture
def service(db, store, as_tenant_provider, switch):  # noqa: F811
    as_tenant_provider(TenantProvider.MULTI)
    switch(True)
    return build_service(
        store,
        provider=FakeProvider(
            dataclasses.replace(INDIVIDUAL, provider_user_id=SUBJECT_A)
        ),
        users=SessionlessUserRepository(),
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
    db, service, monkeypatch, stop  # noqa: F811
):
    """Stopped at the first step after the commit: the membership call fails, or
    the process ends there."""
    await _retire(db, next_login="fresh-tenant")

    async def _stop(_identity):
        raise stop

    with monkeypatch.context() as patched:
        patched.setattr(service, "_confirm_personal_membership", _stop)
        if isinstance(stop, _ProcessStopped):
            with pytest.raises(_ProcessStopped):
                await _sign_in(service)
        else:
            assert await _sign_in(service) == ERROR_FAILED
    replacement = _assert_moved_together(await _placement(db))

    assert await _sign_in(service) == "ok"
    assert _assert_moved_together(await _placement(db)) == replacement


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
    assert [await _placement(db)] == after_change
    assert after_change[0][2] == [], "a replacement tenant was stored"


async def test_a_sign_in_overtaken_by_another_adopts_its_tenant(
    db, service  # noqa: F811
):
    """SQLite runs them one after the other; PostgreSQL's lane races them."""
    await _retire(db, next_login="fresh-tenant")
    first = []

    async def _other_sign_in():
        assert await _sign_in(service) == "ok"
        first.append(_assert_moved_together(await _placement(db)))

    service._personal_enterprises.before_write = _other_sign_in

    assert await _sign_in(service) == "ok"
    assert [_assert_moved_together(await _placement(db))] == first


async def test_a_subject_with_no_account_is_created_in_the_new_tenant(
    db, service  # noqa: F811
):
    """The policy is about an account; with none there is no anchor to move."""
    await _retire(db, next_login="refuse")
    await _exec(db, "DELETE FROM users WHERE user_id = :u", {"u": USER_A})

    assert await _sign_in(service) == "ok"
    _assert_moved_together(await _placement(db))
