"""``fm-finish-deletes``: its refusals and its exit codes (#3566)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.cli import finish_deletes as cli
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.config.settings import DeletionRecordsSettings
from faultmaven.infrastructure.deletion_records.base import Subject

pytestmark = pytest.mark.unit

_STORE = {
    "endpoint": "http://127.0.0.1",
    "bucket": "b",
    "access_key_id": "k",
    "secret_access_key": "s",
    "list_access_key_id": "l",
    "list_secret_access_key": "s",
}


def _settings(tenancy="multi", skip=False, **store):
    return SimpleNamespace(
        providers=SimpleNamespace(tenant_provider=tenancy),
        server=SimpleNamespace(skip_service_checks=skip),
        deletion_records=DeletionRecordsSettings(**{**_STORE, **store}),
    )


@pytest.fixture
def deployment(monkeypatch):
    """What the command composes: one marked case, and a role check that passes."""
    subject = Subject(kind="case", id="case_1", enterprise_id="e1")
    made = SimpleNamespace(
        settings=_settings(),
        records=SimpleNamespace(list_requested=AsyncMock(return_value=[subject])),
        service=SimpleNamespace(
            marked_for_deletion=AsyncMock(return_value={"case_1"}),
            finish_delete=AsyncMock(return_value="finished"),
        ),
        role=AsyncMock(),
        initialize=AsyncMock(),
    )
    container = SimpleNamespace(
        initialize=made.initialize,
        get_service={"deletion_records": made.records}.get,
        get_case_service=lambda: made.service,
    )
    monkeypatch.setattr("faultmaven.container.container", container)
    monkeypatch.setattr(
        "faultmaven.config.settings.get_settings", lambda: made.settings
    )
    guard = "faultmaven.infrastructure.persistence.rls_role_guard"
    monkeypatch.setattr(f"{guard}.assert_app_db_role_enforces_rls", made.role)
    return made


@pytest.mark.parametrize(
    "settings, why",
    [
        ({"tenancy": "single"}, "the API finishes the deletes itself"),
        ({"skip": True}, "SKIP_SERVICE_CHECKS"),
        ({"bucket": None}, "DELETION_RECORDS_BUCKET is not set"),
        ({"list_access_key_id": None}, "DELETION_RECORDS_LIST_ACCESS_KEY_ID"),
        ({"list_secret_access_key": " "}, "DELETION_RECORDS_LIST_SECRET_ACCESS_KEY"),
    ],
    ids=str,
)
async def test_it_refuses_before_it_composes_anything(
    deployment, capsys, settings, why
):
    deployment.settings = _settings(**settings)

    assert await cli.finish_deletes() == 1

    out, err = capsys.readouterr()
    assert why in err and out == ""
    deployment.initialize.assert_not_awaited()


async def test_a_database_role_row_security_does_not_bind_is_refused(
    deployment, capsys
):
    deployment.role.side_effect = DeploymentCoherenceError("the role is a superuser")
    assert await cli.finish_deletes() == 1
    deployment.role.assert_awaited_once_with(is_multi_tenant=True)
    deployment.records.list_requested.assert_not_awaited()
    assert "the role is a superuser" in capsys.readouterr().err


@pytest.mark.parametrize(
    "outcome, code, counted",
    [
        ("finished", 0, "Finished: 1"),
        ("later", 0, "Left for the next run: 1"),
        ("nothing", 0, "Nothing to do: 1"),
        (ConnectionError("s3.internal"), 1, "Failed: 1"),
    ],
    ids=str,
)
async def test_a_pass_exits_1_only_when_a_delete_failed(
    deployment, capsys, outcome, code, counted
):
    deployment.service.finish_delete.side_effect = [outcome]
    assert await cli.finish_deletes() == code
    out = capsys.readouterr().out
    assert counted in out and "s3.internal" not in out


async def test_records_that_cannot_be_listed_exit_1(deployment, capsys):
    deployment.records.list_requested.side_effect = ConnectionError("s3.internal")
    assert await cli.finish_deletes() == 1
    out, err = capsys.readouterr()
    assert out == "" and "could not be listed: ConnectionError" in err
    assert "s3.internal" not in err
