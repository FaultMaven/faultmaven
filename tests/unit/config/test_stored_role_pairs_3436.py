"""Every role's pair can be stored, and one strict applier builds the settings
a start, a save, a reload and ``fm-llm-overrides`` judge (#3436 part c, R9,
R10, R11; #3054).

The override store is a real SQLite table (the ``cloud`` fixture of the #3434
tests: cloud, gemini, strict, azure credentials at hand, the LLM gates on).
"""

import asyncio

import pytest
from fastapi import FastAPI, Request

from faultmaven.api.routes.admin_config import get_env_config_status, get_llm_config
from faultmaven.bootstrap import composition
from faultmaven.cli.llm_overrides import llm_overrides
from faultmaven.config import llm_config_overrides as cfg
from faultmaven.config.llm_gates import LLMConfigurationRefused
from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLMProvider, get_settings
from faultmaven.infrastructure.llm.providers import registry as registry_module
from faultmaven.infrastructure.llm.providers.registry import PROVIDER_SCHEMA
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.persistence import llm_config_repository
from tests.unit.bootstrap.test_llm_settings_are_final_3434 import (  # noqa: F401
    _ADMIN,
    cloud,
)

pytestmark = pytest.mark.unit

_KEY = "sk-stored-row-value-1234567890"  # pragma: allowlist secret
_UNKEYED = {"classifier_provider": "openai"}  # OPENAI_API_KEY is unset


@pytest.fixture(autouse=True)
def no_refusal_outlives_the_test(monkeypatch):
    monkeypatch.setattr(cfg, "_reload_refusal", None)


async def _store(rows: dict) -> None:
    await llm_config_repository.set_overrides(rows)


async def _reload_feature():
    app = FastAPI()
    status = await get_env_config_status(
        request=Request({"type": "http", "method": "GET", "path": "/", "app": app}),
        current_user=_ADMIN,
    )
    return status.features["llm_config_reload_applied"]


# ── the applier (R10) ─────────────────────────────────────────────────────


def test_not_set_is_the_one_provider_value_the_schema_lacks():
    """``apply_stored_rows`` refuses ``NOT_SET`` by name and leaves the rest to
    the enum: that is "a provider the schema builds" only while this holds."""
    assert {p.value for p in LLMProvider} - {"NOT_SET"} == set(PROVIDER_SCHEMA)


@pytest.mark.parametrize(
    "row",
    [
        {"classifier_provider": "nope"},
        {"strict_provider_mode": "maybe"},
        {"chat_provider": ""},
        {"da_provider": "not_set"},
    ],
)
async def test_an_invalid_row_is_refused_not_skipped(cloud, row):  # noqa: F811
    """An allowed key with a value the settings refuse stops a start and a
    save; it is never applied as something else or skipped (#3436 R10)."""
    reason = cfg.startup_refusal({**row, "openai_api_key": _KEY})

    assert reason is not None
    assert next(iter(row)) in reason
    assert _KEY not in reason


async def test_an_invalid_rows_value_never_reaches_the_reason(cloud):  # noqa: F811
    with pytest.raises(LLMConfigurationRefused) as refused:
        cfg.apply_stored_rows(get_settings().llm, {"strict_provider_mode": _KEY})

    assert "strict_provider_mode" in str(refused.value)
    assert _KEY not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


async def test_a_start_over_an_invalid_row_refuses_not_degrades(cloud):  # noqa: F811
    await _store({"classifier_provider": "nope"})

    with pytest.raises(LLMConfigurationRefused, match="classifier_provider"):
        await composition._finalize_llm_settings(get_settings())


async def test_a_start_applies_a_stored_role_pair(cloud):  # noqa: F811
    await _store({"classifier_provider": "azure", "classifier_model": "gpt-6-luna-1"})

    await composition._finalize_llm_settings(get_settings())

    route = resolve_role(get_settings().llm, "classifier")
    assert (route.provider, route.model) == ("azure", "gpt-6-luna-1")


async def test_a_stored_blank_provider_follows_chat_over_the_environment(
    cloud, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("CLASSIFIER_PROVIDER", "azure")
    environment = cfg.candidate_settings({})
    assert resolve_role(environment.llm, "classifier").provider == "azure"

    candidate = cfg.candidate_settings({"classifier_provider": ""})

    assert resolve_role(candidate.llm, "classifier").provider == "gemini"


# ── retired keys (R9) ─────────────────────────────────────────────────────


async def test_retired_rows_are_listed_and_never_applied_nor_refused(
    cloud, capsys  # noqa: F811
):
    rows = {
        "primary_provider": "openai",
        "openai_model": "gpt-4o",
        "chat_provider": "azure",
        "da_model": "gpt-6-luna-1",
    }
    await _store(rows)

    candidate = cfg.candidate_settings(rows)
    config = await get_llm_config(current_user=_ADMIN, llm_provider=LLMRouter())

    assert cfg.startup_refusal(rows) is None
    assert resolve_role(candidate.llm, "chat").provider == "azure"
    assert resolve_role(candidate.llm, "da").model == "gpt-6-luna-1"
    assert config.retired_stored_keys == ["openai_model", "primary_provider"]
    assert await llm_overrides(reset=None, dry_run=False) == 0
    shown = capsys.readouterr().out
    assert "primary_provider = openai  (retired, applies to nothing)" in shown
    assert "chat_provider = azure\n" in shown
    assert "refuses" not in shown


async def test_show_reports_a_configuration_a_start_refuses(
    cloud, capsys  # noqa: F811
):
    await _store(_UNKEYED)

    assert await llm_overrides(reset=None, dry_run=False) == 0

    assert "A start refuses this configuration" in capsys.readouterr().out


# ── the reload (R11, #3054) ───────────────────────────────────────────────


async def test_a_reload_installs_only_the_llm_settings(
    cloud, monkeypatch
):  # noqa: F811
    """An environment edited after the start never reaches the installed
    settings through a reload, while the stored LLM rows do (#3054)."""
    installed = get_settings()
    monkeypatch.setenv("JWT_SECRET_KEY", "a-secret-edited-after-the-start-0123456789")
    monkeypatch.setenv("TENANT_PROVIDER", "multi")
    monkeypatch.setenv("DEPLOYMENT_MODE", "standalone")
    await _store({"classifier_provider": "azure", "classifier_model": "gpt-6-luna-1"})

    assert await cfg.reload_llm_config() is None

    reloaded = get_settings()
    assert reloaded is not installed and reloaded.is_cloud
    assert reloaded.security is installed.security
    assert reloaded.providers is installed.providers
    route = resolve_role(reloaded.llm, "classifier")
    assert (route.provider, route.model) == ("azure", "gpt-6-luna-1")


async def test_a_refused_reload_keeps_what_serves_and_says_so(
    cloud, monkeypatch  # noqa: F811
):
    installed = get_settings()
    resets = []
    monkeypatch.setattr(registry_module, "reset_registry", lambda: resets.append(1))
    await _store(_UNKEYED)

    reason = await cfg.reload_llm_config()

    assert "OPENAI_API_KEY" in reason
    assert get_settings() is installed and resets == []
    assert cfg.reload_refusal().reason == reason
    feature = await _reload_feature()
    assert feature.enabled is False and reason in feature.description

    await llm_config_repository.delete_overrides(["classifier_provider"])
    assert await cfg.reload_llm_config() is None
    assert cfg.reload_refusal() is None and resets == [1]
    assert (await _reload_feature()).enabled is True


async def test_a_retired_variable_set_before_a_reload_is_refused_not_raised(
    cloud, monkeypatch  # noqa: F811
):
    installed = get_settings()
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")

    reason = await cfg.reload_llm_config()

    assert "OPENAI_MODEL" in reason
    assert get_settings() is installed


async def test_an_unbuildable_environment_never_puts_its_value_in_the_reason(
    cloud, monkeypatch  # noqa: F811
):
    installed = get_settings()
    monkeypatch.setenv("STRICT_PROVIDER_MODE", _KEY)

    reason = await cfg.reload_llm_config()

    assert reason is not None and _KEY not in reason
    assert get_settings() is installed


async def test_an_older_refused_read_neither_reports_nor_uninstalls(
    cloud, monkeypatch  # noqa: F811
):
    """A (refused rows) is in flight when B installs: A settles nothing."""
    reading, release = asyncio.Event(), asyncio.Event()

    async def refused_rows():
        reading.set()
        await release.wait()
        return dict(_UNKEYED)

    async def no_rows():
        return {}

    monkeypatch.setattr(llm_config_repository, "get_all_overrides", refused_rows)
    older = asyncio.create_task(cfg.reload_llm_config())
    await reading.wait()
    monkeypatch.setattr(llm_config_repository, "get_all_overrides", no_rows)
    assert await cfg.reload_llm_config() is None
    newer = get_settings()

    release.set()

    assert await older is None
    assert get_settings() is newer and cfg.reload_refusal() is None


@pytest.mark.parametrize("outcome", ["refused", "read failed"])
async def test_the_watcher_judges_a_refused_version_once(
    cloud, monkeypatch, outcome  # noqa: F811
):
    """A refusal is that version's verdict; a failed read is retried."""
    await cloud.incr(cfg.CONFIG_VERSION_KEY)
    calls = []

    async def reload():
        calls.append(1)
        if outcome == "read failed":
            raise ConnectionError("db down")
        return "refused"

    monkeypatch.setattr(cfg, "reload_llm_config", reload)
    watcher = asyncio.create_task(
        cfg.watch_config_version(poll_interval=0.001, applied_version=0)
    )
    for _ in range(50):
        await asyncio.sleep(0.002)
    watcher.cancel()

    if outcome == "refused":
        assert len(calls) == 1 and cfg._last_applied_version == 1
    else:
        assert len(calls) >= 3 and cfg._last_applied_version == 0


# ── reset and the read side ───────────────────────────────────────────────


def test_a_provider_reset_takes_its_roles_stored_model_for_every_role():
    stored = {"chat_model": "a", "classifier_model": "b", "da_model": "c"}

    assert cfg.reset_closure(["classifier_provider", "da_provider"], stored) == [
        "classifier_model",
        "classifier_provider",
        "da_model",
        "da_provider",
    ]


async def test_the_cli_reset_of_a_role_provider_removes_its_model(cloud):  # noqa: F811
    await _store({"classifier_provider": "azure", "classifier_model": "gpt-6-luna-1"})

    assert await llm_overrides(reset=["classifier_provider"], dry_run=False) == 0

    assert await llm_config_repository.get_all_overrides() == {}


async def test_the_read_offers_each_providers_choices_and_every_key(
    cloud,  # noqa: F811
):
    await _store({"local_model": "llama"})

    config = await get_llm_config(current_user=_ADMIN, llm_provider=LLMRouter())

    assert config.retired_stored_keys == ["local_model"]
    assert len(config.config_sources) == 22
    spec = active_model_spec().providers
    for name in ("azure", "gemini"):
        detail = config.providers[name]
        assert (detail.open_catalogue, detail.default_model, detail.role_defaults) == (
            spec[name].open_catalogue,
            spec[name].default_model,
            dict(spec[name].role_defaults),
        )
    assert config.providers["azure"].open_catalogue is True
    assert config.providers["gemini"].role_defaults


async def test_a_reload_superseded_by_a_refusal_is_not_reported_applied(
    cloud, monkeypatch  # noqa: F811
):
    """A (acceptable rows) is in flight when B refuses: A reports B's verdict,
    so the save that ran A is not told its configuration applies."""
    reading, release = asyncio.Event(), asyncio.Event()

    async def acceptable_rows():
        reading.set()
        await release.wait()
        return {}

    async def refused_rows():
        return dict(_UNKEYED)

    monkeypatch.setattr(llm_config_repository, "get_all_overrides", acceptable_rows)
    older = asyncio.create_task(cfg.reload_llm_config())
    await reading.wait()
    monkeypatch.setattr(llm_config_repository, "get_all_overrides", refused_rows)
    reason = await cfg.reload_llm_config()

    release.set()

    assert reason and await older == reason
