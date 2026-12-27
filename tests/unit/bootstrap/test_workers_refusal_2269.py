"""Several server processes are refused over a store a process would hold alone (#2269).

The refusal keyed on ``SESSION_STORAGE_TYPE``, a setting no store read, and told
the operator to set ``CASE_STORAGE_TYPE=database``, another one, so following it
never cleared it. Every uvicorn worker composes its own container, and what makes
that wrong is a store held inside the process: the in-process FakeRedis, or a
local ChromaDB ``PersistentClient``.

It is refused at the earliest point that can know it
(``faultmaven/config/worker_stores.py``): before composition, since the
configuration decides it, and when a composition failure would leave a partial
API.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from faultmaven.bootstrap.composition import (
    _refuse_uninitialized_container,
    _wire_composition_root,
    compose_application,
)
from faultmaven.bootstrap.configuration_gates import validate_configuration
from faultmaven.config.persistent_database import NonPersistentDatabaseError
from faultmaven.config.worker_stores import (
    PerProcessStoresError,
    configured_per_process_stores,
    refuse_configured_per_process_stores,
)
from tests.chroma_clients import closed_at_teardown

pytestmark = pytest.mark.unit


@pytest.fixture
def settings_from(monkeypatch):
    """Rebuild the settings singleton from an environment the test names.

    Every store is named by default (a Redis server, a ChromaDB server); a test
    unnames what it is about.
    """
    from faultmaven.config.settings import get_settings, reset_settings

    def build(**environ):
        base = {
            "CONFIG_PRESET": "none",
            "DEPLOYMENT_MODE": "standalone",
            "SKIP_SERVICE_CHECKS": "false",
            "RELOAD": "false",
            "WORKERS": "2",
            "REDIS_URL": "redis://127.0.0.1:6390/0",
            "REDIS_HOST": "",
            "CHROMADB_URL": "http://chroma.internal:8000",
            "VECTOR_STORAGE_TYPE": "chromadb",
            # Several workers need PostgreSQL (#2281); never connected to here.
            "DATABASE_URL": "postgresql+asyncpg://fm@127.0.0.1:1/fm",
        }
        for name, value in {**base, **environ}.items():
            monkeypatch.setenv(name, value)
        reset_settings()
        return get_settings()

    yield build
    reset_settings()


@pytest.fixture
def container(monkeypatch):
    """A container singleton of this test's own; the process one is put back."""
    from faultmaven.container import DIContainer
    from faultmaven.infrastructure.llm import usage_ledger

    monkeypatch.setattr(DIContainer, "_instance", None)
    instance = DIContainer()
    monkeypatch.setattr(
        usage_ledger, "_installed_ledger", usage_ledger.get_installed_usage_ledger()
    )
    monkeypatch.setattr(
        "faultmaven.infrastructure.persistence.database.close_database",
        AsyncMock(),
    )
    return instance


# --- before composition: what the configuration decides ---------------------


def test_skip_service_checks_is_refused_and_named_with_what_clears_it(settings_from):
    settings = settings_from(SKIP_SERVICE_CHECKS="true")

    with pytest.raises(PerProcessStoresError) as refused:
        refuse_configured_per_process_stores(settings)

    message = str(refused.value)
    assert "FakeRedis" in message and "SKIP_SERVICE_CHECKS=true" in message
    assert "SKIP_SERVICE_CHECKS=false with REDIS_URL" in message
    assert "WORKERS=1" in message
    assert "ChromaDB" not in message, "no ChromaDB client is built when skipping"


def test_no_redis_server_named_is_refused(settings_from):
    settings = settings_from(REDIS_URL="", REDIS_HOST="")

    with pytest.raises(PerProcessStoresError, match="neither REDIS_URL nor REDIS_HOST"):
        refuse_configured_per_process_stores(settings)


@pytest.mark.parametrize(
    "environ",
    [{"CHROMADB_URL": ""}, {"VECTOR_STORAGE_TYPE": "inmemory"}],
    ids=["no_chromadb_url", "vector_storage_type_not_chromadb"],
)
def test_no_chromadb_server_selected_is_refused(settings_from, environ):
    settings = settings_from(**environ)

    with pytest.raises(PerProcessStoresError) as refused:
        refuse_configured_per_process_stores(settings)

    assert "PersistentClient" in str(refused.value)
    assert "CHROMADB_URL naming a ChromaDB server" in str(refused.value)
    assert "FakeRedis" not in str(refused.value)


@pytest.mark.parametrize(
    "database_url",
    ["sqlite+aiosqlite:////tmp/fm-2281.db", "sqlite:///relative.db"],
)
def test_several_workers_over_sqlite_are_refused(settings_from, database_url):
    """SQLite is the one-box install and serves one process (#2281, owner
    ruling); several workers need PostgreSQL."""
    settings = settings_from(DATABASE_URL=database_url)

    with pytest.raises(PerProcessStoresError, match="SQLite") as refused:
        refuse_configured_per_process_stores(settings)
    assert "DATABASE_URL" in str(refused.value)


def test_a_database_url_no_engine_opens_is_refused_by_its_own_gate(settings_from):
    """A non-numeric port made the SQLite check raise ``make_url``'s raw
    ``ValueError``; the persistent-database gate, which runs first, refuses it
    by name (#2281)."""
    settings = settings_from(DATABASE_URL="postgresql+asyncpg://fm@127.0.0.1:5432x/fm")

    refuse_configured_per_process_stores(settings)  # not this gate's to refuse
    with pytest.raises(NonPersistentDatabaseError):
        validate_configuration(settings)


@pytest.mark.parametrize("environ", [{"WORKERS": "1"}, {"RELOAD": "true"}])
def test_one_process_over_sqlite_passes(settings_from, environ):
    refuse_configured_per_process_stores(
        settings_from(DATABASE_URL="sqlite+aiosqlite:////tmp/fm-2281.db", **environ)
    )


def test_named_servers_pass_the_configuration_check(settings_from):
    refuse_configured_per_process_stores(settings_from())  # must not raise


@pytest.mark.parametrize(
    "environ",
    [{"WORKERS": "1"}, {"WORKERS": "4", "RELOAD": "true"}],
    ids=["one_worker", "reload_serves_one_process"],
)
def test_one_serving_process_may_hold_every_store_itself(settings_from, environ):
    """Under ``RELOAD`` uvicorn serves one process and ignores ``WORKERS``."""
    settings = settings_from(SKIP_SERVICE_CHECKS="true", CHROMADB_URL="", **environ)

    refuse_configured_per_process_stores(settings)  # must not raise


async def test_the_configuration_check_never_refuses_what_would_be_built_shared(
    settings_from, tmp_path
):
    """Every store the configuration check calls process-local is one the
    container's own factories build process-local, without asking a server."""
    from faultmaven.container.providers.infrastructure import (
        _create_chromadb_client,
        create_redis_client,
    )
    from faultmaven.infrastructure.chroma_client import chroma_client_kind
    from faultmaven.infrastructure.redis_client import is_fakeredis

    for environ in (
        {"SKIP_SERVICE_CHECKS": "true"},
        {"REDIS_URL": "", "REDIS_HOST": ""},
        {"CHROMADB_URL": ""},
        {"VECTOR_STORAGE_TYPE": "inmemory"},
    ):
        settings = settings_from(**environ)
        verdict = {store.what for store in configured_per_process_stores(settings)}
        assert verdict, environ
        if any("FakeRedis" in what for what in verdict):
            assert is_fakeredis(await create_redis_client(settings)), environ
        if any("PersistentClient" in what for what in verdict):
            client = closed_at_teardown(
                _create_chromadb_client(settings, str(tmp_path / "kb"), "KB")
            )
            assert chroma_client_kind(client) == "persistent", environ


async def test_the_lifespan_refuses_before_it_composes_anything(
    settings_from, monkeypatch
):
    """The configuration's verdict is refused before composition: no container,
    no migrations, no admin seed, no data directory, no ChromaDB tree."""
    import faultmaven.bootstrap.lifespan as lifespan_module

    settings_from(SKIP_SERVICE_CHECKS="true")
    compose = AsyncMock()
    resolve_key = MagicMock()
    monkeypatch.setattr(lifespan_module, "compose_application", compose)
    monkeypatch.setattr(
        "faultmaven.infrastructure.security.pseudonym_key.resolve_pseudonym_key",
        resolve_key,
    )

    with pytest.raises(PerProcessStoresError, match="FakeRedis"):
        async with lifespan_module.lifespan(FastAPI()):
            pytest.fail("the lifespan must not yield after a refusal")

    compose.assert_not_called()
    resolve_key.assert_not_called()


# --- after the container builds its clients: one that did not initialize ---


async def test_a_container_that_did_not_initialize_is_refused_before_the_data_layer(
    settings_from, container, monkeypatch
):
    """Outside pytest a failed ``initialize()`` is tolerated, and may have failed
    before building the Redis client a named REDIS_URL describes: naming
    REDIS_URL as the remedy would send the operator to a setting already made.
    A refused process never reaches ``bootstrap_application`` (migrations, the
    admin seed)."""
    monkeypatch.setattr(container, "initialize", AsyncMock())  # left uninitialized
    bootstrap = AsyncMock()
    monkeypatch.setattr("faultmaven.bootstrap.startup.bootstrap_application", bootstrap)

    with pytest.raises(PerProcessStoresError, match="composition failed") as refused:
        await _wire_composition_root(FastAPI(), settings_from())

    assert "REDIS_URL" not in str(refused.value)
    bootstrap.assert_not_called()


@pytest.mark.parametrize("environ", [{"RELOAD": "true"}, {"WORKERS": "1"}])
def test_one_serving_process_skips_the_uninitialized_check(settings_from, environ):
    failed = SimpleNamespace(is_initialized=False)
    _refuse_uninitialized_container(failed, settings_from(**environ))


def test_a_local_chroma_client_is_local_whatever_chroma_server_host_says(
    monkeypatch, tmp_path
):
    """chromadb's ``Settings`` read ``CHROMA_SERVER_HOST`` from the environment
    (and the working directory's ``.env``), so a local client left to them
    claimed a server. The one door for local clients pins the host empty."""
    from faultmaven.api.dependencies import vector_storage_backend_name
    from faultmaven.infrastructure.persistence.chromadb_store import (
        create_persistent_client,
    )

    monkeypatch.setenv("CHROMA_SERVER_HOST", "chroma.internal")
    local = closed_at_teardown(create_persistent_client(str(tmp_path / "kb")))

    assert vector_storage_backend_name(local, None) == (
        "chromadb (kb: persistent, evidence: disabled)"
    )


# --- a composition failure in a mode that permits a partial API ------------


@pytest.mark.parametrize("workers", [1, 2])
async def test_a_partial_api_is_refused_only_across_several_processes(
    container, monkeypatch, workers
):
    failure = ValueError("planted composition failure")
    monkeypatch.setattr(
        "faultmaven.bootstrap.composition._wire_composition_root",
        AsyncMock(side_effect=failure),
    )
    settings = SimpleNamespace(
        must_not_degrade=False,
        is_cloud=False,
        server=SimpleNamespace(workers=workers, reload=False),
    )

    if workers == 1:
        await compose_application(FastAPI(), settings)  # tolerated: partial API
        return
    with pytest.raises(PerProcessStoresError) as refused:
        await compose_application(FastAPI(), settings)
    assert "planted composition failure" in str(refused.value)
    assert refused.value.__cause__ is failure
