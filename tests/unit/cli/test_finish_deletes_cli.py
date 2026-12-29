"""``fm-finish-deletes``: its refusals and its exit codes (#3566)."""

from __future__ import annotations

import contextlib
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from faultmaven.bootstrap.data_init import verify_schema_tables as _VERIFY_SCHEMA
from faultmaven.cli import finish_deletes as cli
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.config.settings import (
    AuthMode,
    DeletionRecordsSettings,
    DeletionReplaySettings,
    FaultMavenSettings,
)
from faultmaven.infrastructure.deletion_records.base import (
    BeforeStart,
    Completed,
    Erasure,
    Subject,
)
from faultmaven.infrastructure.tasks import erase_tenants as tenants
from tests.integration.test_alembic_migrations import prepare_database
from tests.integration.test_deletion_records import _REQUIRES_BOTO3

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
        records=SimpleNamespace(
            list_requested=AsyncMock(return_value=[subject]),
            list_completed=AsyncMock(return_value=[]),
            list_erasures=AsyncMock(return_value=[]),
        ),
        service=SimpleNamespace(
            marked_for_deletion=AsyncMock(return_value={"case_1"}),
            finish_delete=AsyncMock(return_value="finished"),
            replay_delete=AsyncMock(return_value="nothing"),
            probe_stores=AsyncMock(),
            is_closed=AsyncMock(return_value=True),
        ),
        knowledge=SimpleNamespace(
            marked_for_deletion=AsyncMock(return_value={"doc_1"}),
            finish_delete=AsyncMock(return_value="finished"),
            probe_stores=AsyncMock(),
        ),
        role=AsyncMock(),
        initialize=AsyncMock(),
        schema=AsyncMock(),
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
    monkeypatch.setattr(
        "faultmaven.bootstrap.data_init.verify_schema_tables", made.schema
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


@pytest.mark.parametrize("listing", ["list_requested", "list_erasures"])
async def test_records_that_cannot_be_listed_exit_1(deployment, capsys, listing):
    getattr(deployment.records, listing).side_effect = ConnectionError("s3.internal")
    assert await cli.finish_deletes() == 1
    out, err = capsys.readouterr()
    assert out == "" and "could not be read: ConnectionError" in err
    assert "s3.internal" not in err


_DOWN = ConnectionError("s3.internal")


@pytest.mark.parametrize(
    "faults, before_start, scheduled, said",
    [
        ({}, 0, 0, "Replayed: 1"),
        ({"replay_delete": _DOWN}, 0, 1, "Failed: 1"),
        ({"replay_delete": _DOWN, "is_closed": [False]}, 1, 1, "could not be closed"),
        ({"replay_delete": _DOWN, "is_closed": _DOWN}, 1, 1, "could not be closed"),
        ({"replay_delete": _DOWN, "probe_stores": _DOWN}, 1, 1, "cannot be used"),
        ({"list_completed": _DOWN}, 1, 1, "could not be read: ConnectionError"),
    ],
    ids=str,
)
async def test_what_a_replay_exits_with(
    deployment, capsys, faults, before_start, scheduled, said
):
    """The same failures before a start and on the schedule, which finishes first."""
    records, service = deployment.records, deployment.service
    records.list_completed.return_value = [
        Completed(Subject(kind="case", id="case_2", enterprise_id="e1"))
    ]
    for name, fault in faults.items():
        owner = records if name == "list_completed" else service
        getattr(owner, name).side_effect = fault
    composing = Mock()

    assert await cli.finish_deletes(composing) == before_start

    said_before_start = "".join(capsys.readouterr())
    assert said in said_before_start and "s3.internal" not in said_before_start
    composing.cancel.assert_called_once_with()
    records.list_requested.assert_not_awaited()
    assert await cli.finish_deletes() == scheduled
    service.finish_delete.assert_awaited_once_with("case_1", "e1")
    assert "Finished: 1" in capsys.readouterr().out


@pytest.fixture
def tenant(deployment, monkeypatch):
    """One tenant to erase, how each half of its pass ends, and what ran in turn."""
    subject = Subject(kind="enterprise", id="e9", enterprise_id="e9")
    deployment.records.list_erasures.return_value = [Erasure(subject)]
    made = SimpleNamespace(closed=tenants.End("closed"), end=tenants.End("erased"))
    made.ran, made.start = [], None

    async def close(erasures, revoke, start=None):
        made.ran.append("close")
        made.start = start
        return {e.subject.id: made.closed for e in erasures}

    async def erase(erasures, closed, erasers):
        made.ran.append("erase")
        assert erasers.records is deployment.records
        return {id: made.end for id in closed}

    def in_turn(name, answer):
        async def run(*_):
            made.ran.append(name)
            return answer

        return run

    monkeypatch.setattr(tenants, "close_tenants", close)
    monkeypatch.setattr(tenants, "erase_tenants", erase)
    case = Completed(Subject(kind="case", id="case_2", enterprise_id="e1"))
    deployment.records.list_completed.return_value = [case]
    service = deployment.service
    service.finish_delete.side_effect = in_turn("finish", "finished")
    service.replay_delete.side_effect = in_turn("replay", "nothing")
    return made


@pytest.mark.parametrize("failed", [False, True])
async def test_a_schedule_closes_first_and_erases_last(
    deployment, tenant, capsys, failed
):
    tenant.end = tenants.End("how it ended", failed)
    assert await cli.finish_deletes() == int(failed)
    assert tenant.ran == ["close", "finish", "replay", "erase"]
    assert "Tenant e9: how it ended" in capsys.readouterr().out


async def test_a_replay_that_stops_keeps_no_tenant_open(deployment, tenant, capsys):
    deployment.service.replay_delete.side_effect = _DOWN
    deployment.service.probe_stores.side_effect = _DOWN
    assert await cli.finish_deletes() == 1
    assert tenant.ran == ["close", "finish"]
    assert "Tenant e9: closed" in capsys.readouterr().out


@pytest.mark.parametrize("failed", [False, True])
async def test_a_start_only_closes_and_needs_every_tenant_closed(
    deployment, tenant, capsys, failed
):
    tenant.closed = tenants.End("how it ended", failed)
    assert await cli.finish_deletes(Mock()) == int(failed)
    assert tenant.ran == (["close"] if failed else ["close", "replay"])
    assert isinstance(tenant.start, BeforeStart)
    assert "Tenant e9: how it ended" in capsys.readouterr().out


@pytest.mark.parametrize("composing, code", [(None, 1), (Mock(), 0)])
async def test_a_void_record_fails_the_schedule_and_stops_no_start(
    deployment, monkeypatch, capsys, composing, code
):
    subject = Subject(kind="enterprise", id="e9", enterprise_id="e9")
    deployment.records.list_erasures.return_value = [Erasure(subject)]

    @contextlib.asynccontextmanager
    async def session():
        company = Mock(all=lambda: [("e9", "personal-acme")])
        yield SimpleNamespace(execute=AsyncMock(return_value=company))

    monkeypatch.setattr(tenants, "get_db_session", session)
    assert await cli.finish_deletes(composing) == code
    assert "Tenant e9: refused: not a personal tenant" in capsys.readouterr().out


@pytest.mark.parametrize(
    "hours, reason, code, said",
    [
        (None, "", None, ""),
        (1, "the store is down", 0, "by order: the store is down"),
        (-1, "the store was down", None, "lapsed"),
        (1, " ", 1, "Refusing"),
        (None, "the store is down", 1, "Refusing"),
        (25, "the store is down", 1, "Refusing"),
        ("tomorrow", "the store is down", 1, "Refusing"),
        ("2020-01-01T00:00:00", "no offset", 1, "Refusing"),
    ],
)
def test_an_operators_order_passes_a_start_before_anything_opens(
    monkeypatch, capsys, hours, reason, code, said
):
    """A wrong one is refused here, and nowhere else."""
    until = hours if isinstance(hours, str) else ""
    if isinstance(hours, int):
        until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    monkeypatch.setenv("DELETION_REPLAY_SKIP_UNTIL", until)
    monkeypatch.setenv("DELETION_REPLAY_SKIP_REASON", reason)
    settings = FaultMavenSettings(_env_file=None)
    assert isinstance(settings.deletion_replay, DeletionReplaySettings)
    monkeypatch.setattr("faultmaven.config.settings.get_settings", lambda: settings)
    ran = []
    monkeypatch.setattr(cli, "require_persistent_database_or_exit", Mock())
    monkeypatch.setattr(cli, "_end_within", Mock())
    monkeypatch.setattr(cli, "run_with_container", lambda c: ran.append(c.close()))

    for argv, exits in ((["--before-start"], code), ([], None)):
        ran.clear()
        monkeypatch.setattr(sys, "argv", ["fm-finish-deletes", *argv])
        with pytest.raises(SystemExit) as exit:
            cli.main()
        assert exit.value.code == exits
        assert bool(ran) is (exits is None)
        shown = "".join(capsys.readouterr())
        assert (said in shown) if argv else (shown == "")


async def test_a_schema_behind_the_models_stops_a_start_before_any_store(
    deployment, monkeypatch, capsys, tmp_path
):
    """A restored database older than this release: the newest revision before a
    declared column. The API refuses it too, and starts by itself once migrated."""
    url = f"sqlite:///{tmp_path / 'restored.db'}"
    prepare_database("4492ab088c62", url)
    database = SimpleNamespace(database_url=url.replace("sqlite:", "sqlite+aiosqlite:"))
    behind = SimpleNamespace(database=database)

    async def check():
        with monkeypatch.context() as patch:
            patch.setattr("faultmaven.config.settings.get_settings", lambda: behind)
            await _VERIFY_SCHEMA()

    deployment.schema.side_effect = check

    assert await cli.finish_deletes(Mock()) == 1

    said = capsys.readouterr().err
    assert "Database schema is behind the models" in said
    assert "cases.deleting_since" in said and "alembic upgrade head" in said
    deployment.initialize.assert_not_awaited()
    deployment.records.list_completed.assert_not_awaited()
    assert await cli.finish_deletes() == 0  # the scheduled run does not ask
    deployment.schema.assert_awaited_once_with()


async def test_a_start_bounds_the_whole_read_of_the_records(deployment, monkeypatch):
    """From the stores composed to ``list_completed`` returned. A schedule does not."""
    ends = Mock()
    monkeypatch.setattr(cli, "_end_within", ends)
    composing = Mock()

    async def listing():
        composing.cancel.assert_called_once_with()
        ends.assert_called_once()
        assert ends.call_args.args[:2] == (120, 1)
        ends.return_value.cancel.assert_not_called()
        return []

    deployment.records.list_completed.side_effect = listing
    assert await cli.finish_deletes(composing) == 0
    ends.return_value.cancel.assert_called_once_with()
    deployment.records.list_completed.side_effect = None
    assert await cli.finish_deletes() == 0
    ends.assert_called_once()


#: The command, whole, over a server that accepts a connection and never answers,
#: or answers one byte at a time.
_SILENT = """
import asyncio, functools, socket, sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import chromadb
from faultmaven import container
from faultmaven.bootstrap import data_init
from faultmaven.cli import finish_deletes as cli
from faultmaven.config import deployment_coherence
from faultmaven.config.settings import DeletionRecordsSettings, get_settings
from faultmaven.infrastructure import chroma_client
from faultmaven.infrastructure.deletion_records import base
from faultmaven.infrastructure.persistence import rls_role_guard
from faultmaven.modules.case.domain.services.case_service import CaseService

port, hangs = int(sys.argv.pop()), sys.argv.pop()


class Store:
    store_name = "uploads"

    async def erase_case(self, case_id, enterprise_id):
        await asyncio.to_thread(socket.create_connection(("127.0.0.1", port)).recv, 1)


async def initialize():
    if hangs == "composition":  # on the event loop, as the container builds it
        address = {"host": "127.0.0.1", "port": port, "ssl": False}
        chroma_client.build_http_client(get_settings(), **address)


repository = SimpleNamespace(
    mark_deleting=AsyncMock(), list_marked_case_ids=AsyncMock(return_value=set())
)
service = CaseService(repository, store_erasers=[Store()])
subject = base.Subject(kind="case", id="case_1", enterprise_id="e1")
listed = AsyncMock(return_value=[base.Completed(subject)])
if hangs == "records":
    from faultmaven.infrastructure.deletion_records import object_store

    keys = "access_key_id secret_access_key list_access_key_id list_secret_access_key"
    store = {"endpoint": f"http://127.0.0.1:{port}", "bucket": "b"}
    store |= dict.fromkeys(keys.split(), "k")
    settings = DeletionRecordsSettings(**store)
    listed = object_store.ObjectStoreDeletionRecords(settings).list_completed
container.container = SimpleNamespace(
    initialize=initialize,
    shutdown=AsyncMock(return_value=True),
    get_service=lambda name: SimpleNamespace(
        list_completed=listed, list_erasures=AsyncMock(return_value=[])
    ),
    get_case_service=lambda: service,
    get_knowledge_service=lambda: SimpleNamespace(probe_stores=AsyncMock()),
)
cli.refusal = lambda settings: None
data_init.verify_schema_tables = AsyncMock()
cli.require_persistent_database_or_exit = lambda: None
deployment_coherence.validate_deployment_coherence = lambda settings: None
rls_role_guard.assert_app_db_role_enforces_rls = AsyncMock()
base.BeforeStart = functools.partial(base.BeforeStart, store_seconds=0.2)
cli.EXIT_SECONDS, cli.READ_SECONDS = 1, 3
if hangs == "composition":
    cli.COMPOSE_SECONDS = 3
cli.main()
"""


def _trickle(server):
    """Answer one request, a byte at a time, for as long as the client reads."""
    connection, _ = server.accept()
    with connection, contextlib.suppress(OSError):
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        while True:
            connection.sendall(b" ")
            time.sleep(0.2)


@pytest.mark.parametrize(
    "hangs, said",
    [
        ("composition", "The stores were not composed in time"),
        ("store", "The replay stopped: a store cannot be used: TimeoutError"),
        pytest.param(
            "records",
            "The deletion records were not read in time",
            marks=_REQUIRES_BOTO3,
        ),
    ],
)
def test_a_store_that_never_answers_ends_the_command(hangs, said):
    with socket.create_server(("127.0.0.1", 0)) as silent:
        if hangs == "records":
            threading.Thread(target=_trickle, args=(silent,), daemon=True).start()
        port = str(silent.getsockname()[1])
        command = [sys.executable, "-c", _SILENT, "--before-start", hangs, port]
        # The timeout only ends a run that hangs.
        done = subprocess.run(command, capture_output=True, text=True, timeout=300)
        if hangs != "records":
            silent.settimeout(1)
            silent.accept()[0].close()  # it was reached
    assert done.returncode == 1, done.stderr
    assert said in done.stderr
