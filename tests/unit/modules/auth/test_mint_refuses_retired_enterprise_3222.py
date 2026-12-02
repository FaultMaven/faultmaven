"""Every access and refresh mint refuses an account of a retired enterprise (#3222).

The refusal lives in ``_tenancy_claims``, the step all six public mint methods
run, so no grant can forget it. Each grant answers it in its own vocabulary; the
OAuth grants and ``/auth/refresh`` are driven through their routes in
``tests/integration/modules/auth/test_grants_refuse_retired_enterprise_3222.py``.
The enterprise-liveness read is the autouse ``retired_enterprises`` stub
(``conftest.py``), except where a test restores the real predicate.
"""

from datetime import datetime, timezone

import pytest

from faultmaven.config.settings import TenantProvider
from faultmaven.exceptions import EnterpriseUnavailableError
from faultmaven.infrastructure.persistence import enterprise_liveness
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    ServiceAccountProvisioningError,
    provision_service_account_credential,
)
from tests.unit.modules.auth.test_jwt_tenancy_claims import (  # noqa: F401
    GENERATORS,
    _hs256_generator,
    _user,
    as_tenant_provider,
)
from tests.unit.modules.auth.test_service_account_provisioning import (
    _FakeUserStore,
)
from tests.unit.modules.auth.test_service_account_provisioning import (
    _user as _service_user,
)
from tests.unit.modules.auth.test_sso_login_service import (  # noqa: F401
    FakeSessionService,
    _login_and_get_code,
    build_service,
    make_user,
    store,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

ENTERPRISE = "33333333-3333-3333-3333-333333333333"
REAL_PREDICATE = enterprise_liveness.enterprise_id_is_usable
MINT_METHODS = [
    "generate_access_token",
    "generate_token_pair",
    "generate_refresh_token",
]


async def _mint(generator, method, user):
    return await getattr(generator, method)(
        user, state_read_at=datetime.now(timezone.utc)
    )


@pytest.mark.parametrize("build_generator", GENERATORS)
@pytest.mark.parametrize("method", MINT_METHODS)
async def test_every_mint_method_refuses_a_retired_enterprise(
    as_tenant_provider, retired_enterprises, build_generator, method
):
    as_tenant_provider(TenantProvider.MULTI)
    generator, _ = build_generator()
    user = _user(enterprise_id=ENTERPRISE)
    assert await _mint(generator, method, user)  # live: mints

    retired_enterprises.add(ENTERPRISE)

    with pytest.raises(EnterpriseUnavailableError) as refused:
        await _mint(generator, method, user)
    assert refused.value.error_code == "ENTERPRISE_UNAVAILABLE"
    assert ENTERPRISE not in str(refused.value)  # the 403 handler echoes it


async def test_the_enterprise_refusal_comes_before_the_account_refusal(
    as_tenant_provider, retired_enterprises
):
    """The untranslated fallback's order, as ``_tenancy_claims`` states it."""
    as_tenant_provider(TenantProvider.MULTI)
    retired_enterprises.add(ENTERPRISE)
    user = _user(enterprise_id=ENTERPRISE)
    user.is_active = False
    generator, _ = _hs256_generator()

    with pytest.raises(EnterpriseUnavailableError):
        await _mint(generator, "generate_token_pair", user)


async def test_single_tenant_reads_no_enterprise_row(as_tenant_provider, monkeypatch):
    async def must_not_be_read(enterprise_id):
        raise AssertionError("single-tenant read the enterprise row")

    monkeypatch.setattr(
        enterprise_liveness, "enterprise_id_is_usable", must_not_be_read
    )
    as_tenant_provider(TenantProvider.SINGLE)
    generator, _ = _hs256_generator()

    assert await _mint(generator, "generate_token_pair", _user(enterprise_id=None))


async def test_a_failed_liveness_lookup_still_mints(as_tenant_provider, monkeypatch):
    """The predicate's fail-open, through the real predicate and a failed read."""
    from faultmaven.infrastructure.persistence import database

    def unreachable():
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(enterprise_liveness, "enterprise_id_is_usable", REAL_PREDICATE)
    monkeypatch.setattr(database, "get_db_session", unreachable)
    as_tenant_provider(TenantProvider.MULTI)
    generator, _ = _hs256_generator()

    assert await _mint(
        generator, "generate_token_pair", _user(enterprise_id=ENTERPRISE)
    )


async def test_the_sso_exchange_of_a_code_issued_before_the_fence_returns_none(
    as_tenant_provider, retired_enterprises, store
):
    """The callback leg runs single-tenant (it is not the subject: under multi
    it needs an IdP organization mapping); the exchange is multi-tenant."""
    as_tenant_provider(TenantProvider.SINGLE)
    user = make_user(enterprise_id=ENTERPRISE)
    sessions = FakeSessionService()
    service = build_service(
        store,
        users_by_subject={("workos", "user_wos_123"): user},
        users_by_id={"u-1": user},
        session_service=sessions,
    )
    service._tokens, _ = _hs256_generator()  # the real mint, not the fake
    code = await _login_and_get_code(service, store)

    as_tenant_provider(TenantProvider.MULTI)
    retired_enterprises.add(ENTERPRISE)

    assert await service.exchange(code) is None
    assert sessions.created == []


async def test_service_account_provisioning_refuses_a_retired_enterprise(
    as_tenant_provider, retired_enterprises
):
    as_tenant_provider(TenantProvider.MULTI)
    retired_enterprises.add(ENTERPRISE)
    generator, _ = _hs256_generator()
    user_store = _FakeUserStore(_service_user())  # anchored elsewhere: a correction

    with pytest.raises(ServiceAccountProvisioningError, match="is retired"):
        await provision_service_account_credential(
            username="slack-agent",
            user_store=user_store,
            token_generator=generator,
            enterprise_id=ENTERPRISE,
        )
    assert user_store.created == [] and user_store.updated == []
