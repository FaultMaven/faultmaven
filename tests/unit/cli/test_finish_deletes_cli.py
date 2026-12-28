"""``fm-finish-deletes``: its refusals and its exit codes (#3566)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.cli import finish_deletes as cli
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.config.settings import (
    AuthMode,
    DeletionRecordsSettings,
    FaultMavenSettings,
)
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


def _settings(tenancy="multi", skip=False, storage="s3", **store):
    """The settings of a coherent cloud deployment, changed as given."""
    made = FaultMavenSettings(_env_file=None)
    made.deployment_mode = "cloud"
    values = {
        "server": {"skip_service_checks": skip},
        "auth": {
            "auth_mode": AuthMode.OAUTH,
            "workos_api_key": "k",
            "workos_client_id": "c",
            "workos_redirect_uri": "https://api.example.com/callback",
        },
        "security": {"jwt_private_key_path": "k", "jwt_public_key_path": "k"},
        "database": {
            "database_url": "postgresql+asyncpg://u:p@db/fm",
            "redis_host": "redis",
            "chromadb_url": "http://chroma",
            "vector_storage_type": "chromadb",
        },
        "providers": {"tenant_provider": tenancy, "storage_backend": storage},
        "evidence_storage": {"s3_bucket_name": "b"},
    }
    for section, fields in values.items():
        for name, value in fields.items():
            setattr(getattr(made, section), name, value)
    made.deletion_records = DeletionRecordsSettings(**{**_STORE, **store})
    return made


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
        knowledge=SimpleNamespace(
            marked_for_deletion=AsyncMock(return_value={"doc_1"}),
            finish_delete=AsyncMock(return_value="finished"),
        ),
        role=AsyncMock(),
        initialize=AsyncMock(),
    )
    container = SimpleNamespace(
        initialize=made.initialize,
        get_service={"deletion_records": made.records}.get,
        get_case_service=lambda: made.service,
        get_knowledge_service=lambda: made.knowledge,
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
        # What the API refuses to start with (``validate_deployment_coherence``).
        ({"storage": "filesystem"}, "Set STORAGE_BACKEND=s3 with S3_BUCKET_NAME"),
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


async def test_a_document_is_finished_by_the_knowledge_service(deployment, capsys):
    document = Subject(kind="document", id="doc_1", enterprise_id="e1")
    deployment.records.list_requested.return_value.append(document)
    assert await cli.finish_deletes() == 0
    assert "Finished: 2" in capsys.readouterr().out
    deployment.knowledge.finish_delete.assert_awaited_once_with("doc_1", "e1")


async def test_records_that_cannot_be_listed_exit_1(deployment, capsys):
    deployment.records.list_requested.side_effect = ConnectionError("s3.internal")
    assert await cli.finish_deletes() == 1
    out, err = capsys.readouterr()
    assert out == "" and "could not be listed: ConnectionError" in err
    assert "s3.internal" not in err
