"""``fm-erase-tenant``: the deployments it refuses (#3569). What it does with a
tenant is in ``tests/integration/test_erase_tenants_3569.py``."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import pytest

from faultmaven.cli import erase_tenant as cli
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.modules.auth.contracts import ISSOTenantRetirementProvider
from tests.unit.cli.test_finish_deletes_cli import _settings

pytestmark = [pytest.mark.unit, pytest.mark.security]


@pytest.fixture
def deployment(monkeypatch):
    """A deployment that can erase, and where to break it."""
    idp = create_autospec(ISSOTenantRetirementProvider, instance=True)
    made = SimpleNamespace(settings=_settings(), idp=idp, role=AsyncMock())
    monkeypatch.setattr(
        "faultmaven.config.settings.get_settings", lambda: made.settings
    )
    monkeypatch.setattr(
        "faultmaven.container.providers.services.create_sso_identity_provider",
        lambda settings: made.idp,
    )
    made.auth = AsyncMock(return_value="auth")
    monkeypatch.setattr(cli, "_resolve_auth_service", made.auth)
    monkeypatch.setattr(cli, "assert_app_db_role_enforces_rls", made.role)
    made.tenants = AsyncMock(side_effect=cli._Refused("nothing to erase"))
    monkeypatch.setattr(cli, "_tenants", made.tenants)
    return made


async def _run(**which):
    which = {"subject": "user_1", "enterprise_id": None, **which}
    return await cli.erase_tenant(**which, erase=None)


@pytest.mark.parametrize(
    "broken, why",
    [
        ({"settings": _settings(tenancy="single")}, "has one tenant"),
        ({"settings": _settings(bucket=None)}, "DELETION_RECORDS_BUCKET is not set"),
        ({"idp": None}, "SSO is not configured"),
        ({"role": AsyncMock(side_effect=DeploymentCoherenceError("it is exempt"))}, 0),
    ],
    ids=["single", "records", "idp", "role"],
)
async def test_a_deployment_that_cannot_erase_is_refused(
    deployment, monkeypatch, capsys, broken, why
):
    for name, value in broken.items():
        setattr(deployment, name, value)
    monkeypatch.setattr(cli, "assert_app_db_role_enforces_rls", deployment.role)

    assert await _run() == 1

    assert (why or "it is exempt") in capsys.readouterr().err
    deployment.tenants.assert_not_awaited()


async def test_the_same_deployment_unbroken_is_not(deployment, capsys):
    """And it needs no key that lists the records, which the API does not have."""
    keys = {"list_access_key_id": None, "list_secret_access_key": None}
    deployment.settings = _settings(**keys)
    assert await _run() == 1
    assert "nothing to erase" in capsys.readouterr().err
    deployment.role.assert_awaited_once_with(is_multi_tenant=True)


async def test_an_empty_subject_is_refused_before_anything(deployment, capsys):
    assert await _run(subject=" ") == 1
    assert "empty" in capsys.readouterr().err
    deployment.auth.assert_not_awaited()
