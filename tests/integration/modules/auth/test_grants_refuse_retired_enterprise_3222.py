"""The token grants refuse a retired enterprise, through their routes (#3222).

Multi-tenant, with the account's enterprise retired after it was issued
credentials: the OAuth code exchange, the OAuth refresh grant and
``POST /auth/refresh`` each answer the mint's refusal in their own vocabulary,
and neither refresh grant claims the presented token. The liveness read itself
is stubbed here; ``test_personal_tenant_retirement.py`` reads a real row.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import Request

from faultmaven.config.settings import TenantProvider
from tests.integration.modules.auth.test_oauth_client_binding import (  # noqa: F401
    COPILOT,
    OAUTH_ENVIRONMENT,
    REFRESH,
    _assert_refused,
    _bound_refresh_token,
    _code,
    _exchange,
    _refresh,
    app,
    env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.usefixtures("oauth_environment"),
]

ENTERPRISE = "44444444-4444-4444-4444-444444444444"
REFUSED = "[ENTERPRISE_UNAVAILABLE] Enterprise is no longer available"


@pytest.fixture
def retired(env, monkeypatch):
    """A multi-tenant account of ENTERPRISE; add ENTERPRISE to retire it.

    Multi-tenant through the settings the gate reads, as ``as_tenant_provider``
    does, so a dead tenant-provider gate fails here.
    """
    from faultmaven.infrastructure.persistence import enterprise_liveness
    from faultmaven.providers.tenancy import factory

    settings = MagicMock()
    settings.providers.tenant_provider = TenantProvider.MULTI
    monkeypatch.setattr(factory, "get_settings", lambda: settings)
    env.user.enterprise_id = ENTERPRISE
    retired_ids: set = set()

    async def _usable(enterprise_id):
        return enterprise_id not in retired_ids

    monkeypatch.setattr(enterprise_liveness, "enterprise_id_is_usable", _usable)
    return retired_ids


async def test_an_access_token_of_a_retired_enterprise_redeems_no_code(
    env, retired, monkeypatch
):
    """The issue's repro: authorize with an unrevoked access token, then exchange."""
    from faultmaven.api.v1.auth_dependencies import require_authentication

    access_token = await env.generator.generate_access_token(
        env.user, state_read_at=datetime.now(timezone.utc)
    )
    retired.add(ENTERPRISE)
    assert await env.generator.validate_access_token(access_token) is not None

    async def bearer(request: Request):
        presented = request.headers["authorization"].removeprefix("Bearer ")
        claims = await env.generator.validate_access_token(presented)
        assert claims is not None and claims["sub"] == env.user.user_id
        return env.user

    app.dependency_overrides[require_authentication] = bearer
    env.client.headers["Authorization"] = f"Bearer {access_token}"
    exchanges = []
    record = env.service._metrics.record_token_exchange

    def spy(**metric):
        # Through the real recorder, which refuses an undeclared code (#2749).
        exchanges.append(metric)
        record(**metric)

    monkeypatch.setattr(env.service._metrics, "record_token_exchange", spy)

    code, verifier = await _code(env.client)
    response = await _exchange(env.client, code, verifier, COPILOT)

    _assert_refused(response, REFUSED)
    assert exchanges[-1]["success"] is False
    assert exchanges[-1]["error_code"] == "ENTERPRISE_UNAVAILABLE"


async def test_the_oauth_refresh_grant_refuses_and_does_not_claim(
    env, retired, monkeypatch
):
    token = await _bound_refresh_token(env.client)
    retired.add(ENTERPRISE)
    refreshes = []
    monkeypatch.setattr(
        env.service._metrics,
        "record_token_refresh",
        lambda **metric: refreshes.append(metric),
    )

    _assert_refused(await _refresh(env.client, token, COPILOT), REFUSED)
    assert await env.generator.validate_refresh_token(token) is not None
    assert refreshes == [
        {
            "client_id": COPILOT,
            "success": False,
            "error_code": "ENTERPRISE_UNAVAILABLE",
        }
    ]


async def test_auth_refresh_refuses_and_does_not_claim(env, retired):
    token = await _bound_refresh_token(env.client)
    retired.add(ENTERPRISE)

    response = await env.client.post(REFRESH, json={"refresh_token": token})

    assert response.status_code == 401, response.text
    assert response.json() == {
        "detail": "The enterprise this session belongs to is no longer "
        "available. Please log in again."
    }
    assert await env.generator.validate_refresh_token(token) is not None
