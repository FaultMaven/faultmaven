"""A cloud start routes by, reports and judges one LLM configuration (#3434).

Startup built the provider registry from the environment and applied the stored
overrides afterwards, so settings named the override's provider while routing
used the environment's; and the LLM gates judged the environment's settings,
which that start did not serve.

The override store here is a real SQLite table. The container is a stub whose
``initialize`` builds the real router and registry, as
``container/providers/infrastructure.py`` does.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis as fakeredis_aio
import pytest
from fastapi import FastAPI, HTTPException, Request

from faultmaven.api.models import LLMConfigUpdateRequest
from faultmaven.api.routes.admin_config import (
    get_env_config_status,
    get_llm_config,
    update_llm_config,
)
from faultmaven.bootstrap import composition, configuration_gates
from faultmaven.cli.llm_overrides import llm_overrides
from faultmaven.config import llm_config_overrides as cfg
from faultmaven.config.investigation_capability import InvestigationToolingError
from faultmaven.config.settings import get_settings, reset_settings
from faultmaven.infrastructure.llm.providers import registry as registry_module
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.persistence import database, llm_config_repository
from faultmaven.infrastructure.persistence.models import Base

pytestmark = pytest.mark.unit

_ADMIN = MagicMock(user_id=None)  # updated_by is a foreign key


@pytest.fixture
async def cloud(monkeypatch, tmp_path):
    """Cloud settings on gemini, strict, with azure credentials at hand, over
    an empty override store."""
    for name, value in {
        "FAULTMAVEN_SKIP_DOTENV": "1",
        "DEPLOYMENT_MODE": "cloud",
        "ENVIRONMENT": "staging",
        "CHAT_PROVIDER": "gemini",
        "STRICT_PROVIDER_MODE": "true",
        "GEMINI_API_KEY": "gemini-test-key",  # pragma: allowlist secret
        "AZURE_API_KEY": "azure-test-key",  # pragma: allowlist secret
        "AZURE_API_BASE": "https://example.invalid/",
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'fm.db'}",
        "RUN_STARTUP_MIGRATIONS": "false",
        "SKIP_SERVICE_CHECKS": "false",
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("WORKERS", "OPENAI_API_KEY", "DA_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    monkeypatch.setattr(cfg, "_last_applied_version", None)
    redis = fakeredis_aio.FakeRedis(decode_responses=True)
    monkeypatch.setattr(cfg, "_get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(cfg, "_aclose", AsyncMock())
    reset_settings()
    registry_module.reset_registry()
    engine = database.get_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield redis
    await engine.dispose()
    await redis.aclose()
    monkeypatch.undo()
    reset_settings()
    registry_module.reset_registry()


def _container() -> MagicMock:
    container = MagicMock(is_initialized=True)

    async def initialize():
        container.llm_provider = LLMRouter()
        container.get_llm_provider.return_value = container.llm_provider
        container.llm_provider.registry.get_fallback_chain()

    container.initialize = AsyncMock(side_effect=initialize)
    return container


async def _compose(app: FastAPI, container: MagicMock) -> None:
    with (
        patch("faultmaven.container.container", container),
        patch("faultmaven.bootstrap.startup.bootstrap_application", new=AsyncMock()),
        patch(
            "faultmaven.infrastructure.persistence.rls_role_guard"
            ".assert_app_db_role_enforces_rls",
            new=AsyncMock(),
        ),
        patch(
            "faultmaven.infrastructure.security.pseudonym_key"
            ".verify_pseudonym_key_agreement",
            new=AsyncMock(),
        ),
        patch("faultmaven.infrastructure.security.pseudonym_key.resolve_pseudonym_key"),
        patch("faultmaven.infrastructure.llm.usage_ledger.install_usage_ledger"),
    ):
        await composition._wire_composition_root(app, get_settings())


@pytest.fixture
def gates_on(monkeypatch):
    """The LLM gates run, as outside pytest."""
    monkeypatch.setattr(composition, "_is_test_environment", lambda *a, **k: False)


async def test_settings_routing_and_both_endpoints_name_the_stored_provider(cloud):
    await llm_config_repository.set_overrides({"chat_provider": "azure"})
    app = FastAPI()
    container = _container()

    try:
        await _compose(app, container)

        router = app.state.llm_provider
        assert get_settings().llm.chat_provider.value == "azure"
        assert router.registry.get_fallback_chain() == ["azure"]
        config = await get_llm_config(current_user=_ADMIN, llm_provider=router)
        status = await get_env_config_status(
            request=Request({"type": "http", "method": "GET", "path": "/", "app": app}),
            current_user=_ADMIN,
        )
        assert (config.primary_provider, status.llm_provider) == ("azure", "azure")
    finally:
        await composition.stop_config_watcher(app)


async def test_the_gates_judge_the_stored_provider_not_the_environments(
    cloud, gates_on, monkeypatch
):
    """The environment's gemini has its key; the stored openai has none."""
    await llm_config_repository.set_overrides({"chat_provider": "openai"})
    container = _container()

    with pytest.raises(ValueError, match="OPENAI_API_KEY is missing"):
        await _compose(FastAPI(), container)

    container.initialize.assert_not_awaited()


async def test_a_key_held_only_by_the_store_satisfies_the_gates(
    cloud, gates_on, monkeypatch
):
    """The environment alone would be refused: its provider has no key. A
    registry an earlier run of this process built is not the one served."""
    monkeypatch.delenv("GEMINI_API_KEY")
    reset_settings()
    assert registry_module.get_registry().get_fallback_chain() == []
    await llm_config_repository.set_overrides(
        {"gemini_api_key": "stored-key"}  # pragma: allowlist secret
    )

    await composition._finalize_llm_settings(get_settings())

    assert registry_module.get_registry().get_fallback_chain() == ["gemini"]


def test_the_configuration_gates_leave_the_llm_to_composition_under_cloud(
    monkeypatch,
):
    """Both callers of ``validate_configuration`` run before the store is read."""
    monkeypatch.setattr(composition, "_is_test_environment", lambda *a, **k: False)
    judged = MagicMock()
    with (
        patch("faultmaven.config.llm_gates.validate_llm_configuration", judged),
        patch("faultmaven.config.deployment_coherence.validate_deployment_coherence"),
        patch("faultmaven.config.persistent_database.require_persistent_database"),
        patch("faultmaven.config.worker_stores.refuse_configured_per_process_stores"),
        patch("faultmaven.config.protection.refuse_wildcard_cors_on_a_deployed_box"),
        patch(
            "faultmaven.infrastructure.observability.opik_sdk.refuse_content_capture"
        ),
        patch("faultmaven.infrastructure.security.pseudonym_key.resolve_pseudonym_key"),
    ):
        configuration_gates.validate_configuration(MagicMock(is_cloud=True))
        judged.assert_not_called()
        configuration_gates.validate_configuration(MagicMock(is_cloud=False))
        judged.assert_called_once()


async def test_a_save_made_while_the_rest_of_startup_runs_is_applied(
    cloud, monkeypatch
):
    """The watcher starts from the version the overrides were read at."""
    reloaded = asyncio.Event()

    async def reload():
        reloaded.set()

    monkeypatch.setattr(cfg, "reload_llm_config", reload)
    version = await composition._finalize_llm_settings(get_settings())
    await cloud.incr(cfg.CONFIG_VERSION_KEY)  # another replica saves

    task = asyncio.create_task(
        cfg.watch_config_version(poll_interval=0.01, applied_version=version)
    )
    try:
        await asyncio.wait_for(reloaded.wait(), timeout=5)
    finally:
        task.cancel()


async def test_a_version_startup_could_not_read_makes_the_watcher_reload(
    cloud, monkeypatch
):
    """Redis fails the startup read, then answers: a save landing in between
    must not be taken for one this replica applied."""
    reloaded = asyncio.Event()

    async def reload():
        reloaded.set()

    monkeypatch.setattr(cfg, "reload_llm_config", reload)
    with patch.object(cfg, "_read_config_version", side_effect=ConnectionError):
        version = await composition._finalize_llm_settings(get_settings())
    assert version is None
    await cloud.incr(cfg.CONFIG_VERSION_KEY)  # another replica saves

    task = asyncio.create_task(
        cfg.watch_config_version(poll_interval=0.01, applied_version=version)
    )
    try:
        await asyncio.wait_for(reloaded.wait(), timeout=5)
    finally:
        task.cancel()


# ── the launcher, which a worker's refusal would not stop ─────────────────


@pytest.mark.parametrize("stored", ["openai", "azure"])
async def test_the_launcher_judges_the_stored_configuration_once(
    cloud, gates_on, stored
):
    """Several workers: refused before uvicorn starts, which would restart a
    refusing worker forever. Run off this loop, as the launcher has none."""
    from faultmaven.server import _prepare_workers

    await llm_config_repository.set_overrides({"chat_provider": stored})
    await database.close_database()
    settings = get_settings()

    with patch("faultmaven.bootstrap.configuration_gates.validate_configuration"):
        if stored == "azure":
            await asyncio.to_thread(_prepare_workers, settings)
        else:
            with pytest.raises(SystemExit) as exited:
                await asyncio.to_thread(_prepare_workers, settings)
            assert exited.value.code == 3  # uvicorn's STARTUP_FAILURE

    assert database._engine is None, "the launcher left its loop's engine open"


# ── the way back from a stored configuration startup refuses ──────────────


async def test_the_operator_command_lifts_a_refused_boot(cloud, gates_on, capsys):
    await llm_config_repository.set_overrides(
        {
            "chat_provider": "openai",
            "azure_api_key": "stored-key",  # pragma: allowlist secret
        }
    )
    with pytest.raises(ValueError):
        await composition._finalize_llm_settings(get_settings())

    assert await llm_overrides(reset=None, dry_run=False) == 0
    assert await llm_overrides(reset=["chat_provider"], dry_run=True) == 0
    assert await llm_overrides(reset=["chat_provider", "nope"], dry_run=False) == 1
    assert len(await llm_config_repository.get_all_overrides()) == 2
    assert await llm_overrides(reset=["chat_provider"], dry_run=False) == 0

    printed = capsys.readouterr().out
    assert "chat_provider = openai" in printed
    assert "azure_api_key = set" in printed and "stored-key" not in printed
    assert await cloud.get(cfg.CONFIG_VERSION_KEY) == "1"
    reset_settings()
    await composition._finalize_llm_settings(get_settings())
    assert get_settings().llm.chat_provider.value == "gemini"


async def test_a_reset_does_not_break_a_configuration_that_works(cloud, capsys):
    """Running replicas would reload the remainder at once, with no gate."""
    works = {
        "chat_provider": "openai",
        "openai_api_key": "stored-key",  # pragma: allowlist secret
    }
    await llm_config_repository.set_overrides(works)

    for dry_run in (True, False):
        assert await llm_overrides(reset=["openai_api_key"], dry_run=dry_run) == 1
        printed = capsys.readouterr().out
        assert "Nothing was removed" in printed and "OPENAI_API_KEY" in printed
    assert await llm_config_repository.get_all_overrides() == works
    assert await cloud.get(cfg.CONFIG_VERSION_KEY) is None

    # Together, what remains is the environment's gemini, which works.
    assert await llm_overrides(reset=list(works), dry_run=False) == 0
    assert await llm_config_repository.get_all_overrides() == {}


async def test_resetting_the_chat_provider_takes_its_model(cloud, capsys):
    """A stored chat model is the stored provider's: left behind, a blank one
    would mask the environment's CHAT_MODEL (#3436)."""
    await llm_config_repository.set_overrides(
        {"chat_provider": "azure", "chat_model": ""}
    )

    assert await llm_overrides(reset=["chat_provider"], dry_run=False) == 0

    assert await llm_config_repository.get_all_overrides() == {}
    assert "Removed chat_model, chat_provider" in capsys.readouterr().out


async def test_saving_the_chat_provider_in_force_keeps_its_model(cloud):
    """The dashboard's Save sends the provider in force: no switch, so the
    stored model stays (#3436)."""
    await llm_config_repository.set_overrides({"chat_model": "gemini-3.5-flash"})

    await _put(primary_provider="gemini")

    assert await llm_config_repository.get_all_overrides() == {
        "chat_provider": "gemini",
        "chat_model": "gemini-3.5-flash",
    }


async def test_a_save_is_judged_against_the_store_not_a_lagging_replica(cloud):
    """Another replica stored azure; this one has not reloaded and still holds
    gemini. Its Save of azure is no switch, and a model saved for azure is the
    chat model's (#3436)."""
    stored = {"chat_provider": "azure", "chat_model": "gpt-6-luna-1"}
    await llm_config_repository.set_overrides(stored)
    assert get_settings().llm.chat_provider.value == "gemini"

    await _put(primary_provider="azure")
    assert await llm_config_repository.get_all_overrides() == stored

    await _put(provider_name="azure", model="gpt-5.4-mini")
    assert (await llm_config_repository.get_all_overrides())["chat_model"] == (
        "gpt-5.4-mini"
    )


async def test_a_refused_configuration_can_be_taken_apart(cloud, capsys):
    await llm_config_repository.set_overrides(
        {"chat_provider": "openai", "chat_model": "gpt-6-luna"}
    )

    assert await llm_overrides(reset=["chat_model"], dry_run=False) == 0

    assert "still refused at startup" in capsys.readouterr().out
    assert await llm_config_repository.get_all_overrides() == {
        "chat_provider": "openai"
    }


async def test_a_reset_redis_did_not_hear_says_to_restart(cloud, capsys, monkeypatch):
    await llm_config_repository.set_overrides({"chat_provider": "azure"})
    monkeypatch.setattr(cfg, "_get_redis", AsyncMock(side_effect=ConnectionError))

    assert await llm_overrides(reset=["chat_provider"], dry_run=False) == 3

    assert "Restart them" in capsys.readouterr().out
    assert await llm_config_repository.get_all_overrides() == {}


# ── a save the next start would refuse ────────────────────────────────────


async def _put(**fields):
    return await update_llm_config(
        request=LLMConfigUpdateRequest(**fields),
        current_user=_ADMIN,
        llm_provider=LLMRouter(),
    )


async def test_a_save_the_next_start_would_refuse_stores_nothing(cloud):
    installed = get_settings()

    with pytest.raises(HTTPException) as refused:
        await _put(primary_provider="openai")

    assert refused.value.status_code == 422
    assert "OPENAI_API_KEY" in refused.value.detail
    assert await llm_config_repository.get_all_overrides() == {}
    assert get_settings() is installed


async def test_a_local_chat_provider_is_saved_with_its_model_or_refused(
    cloud, monkeypatch
):
    """A local server has no default model (#3436): the switch alone is what
    the next start would refuse; the switch with the model it serves is the
    pair stored."""
    monkeypatch.setenv("LOCAL_LLM_URL", "http://127.0.0.1:9/v1")

    with pytest.raises(HTTPException) as refused:
        await _put(primary_provider="local")
    assert refused.value.status_code == 422
    assert "CHAT_PROVIDER=local requires CHAT_MODEL" in refused.value.detail
    assert await llm_config_repository.get_all_overrides() == {}

    await _put(primary_provider="local", provider_name="local", model="llama3.2")
    assert await llm_config_repository.get_all_overrides() == {
        "chat_provider": "local",
        "chat_model": "llama3.2",
    }
    llm = get_settings().llm
    assert (llm.chat_provider.value, llm.chat_model) == ("local", "llama3.2")


async def test_a_save_is_judged_over_the_overrides_already_stored(cloud):
    """The key was stored by an earlier save; the switch alone is complete."""
    await llm_config_repository.set_overrides(
        {"openai_api_key": "stored-key"}  # pragma: allowlist secret
    )

    await _put(primary_provider="openai")

    assert get_settings().llm.chat_provider.value == "openai"


async def test_a_tool_incapable_model_is_refused_at_the_save(cloud, monkeypatch):
    def refuse(settings, registry):
        assert registry.get_fallback_chain() == ["azure"]
        raise InvestigationToolingError("cannot call tools")

    monkeypatch.setattr(
        "faultmaven.config.investigation_capability.validate_investigation_tooling",
        refuse,
    )

    with pytest.raises(HTTPException) as refused:
        await _put(primary_provider="azure")

    assert (refused.value.status_code, refused.value.detail) == (
        422,
        "cannot call tools",
    )


async def test_a_save_is_not_judged_where_startup_skips_the_gates(cloud, monkeypatch):
    monkeypatch.setenv("SKIP_SERVICE_CHECKS", "true")

    await _put(primary_provider="openai")

    assert await llm_config_repository.get_all_overrides() == {
        "chat_provider": "openai",
        "chat_model": "",
    }
