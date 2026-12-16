"""A pod's log names what every LLM role runs (#3450).

Startup logged only ``CHAT_PROVIDER``: no role's model, and no other role's
provider, so what a pod ran was visible only through an authenticated
``GET /admin/llm/config`` or an exec into it. One line now gives every role's
provider, model and their sources, in the dashboard's ``role_routing``
vocabulary: once per serving process at startup (standalone and cloud), and
again on every reload that installs a configuration.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from faultmaven.bootstrap import composition, configuration_gates
from faultmaven.config import llm_config_overrides as cfg
from faultmaven.config.llm_gates import LLMConfigurationRefused
from faultmaven.config.role_routing import describe_role_routing
from faultmaven.config.settings import LLMProvider, get_settings, reset_settings
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.infrastructure.persistence import llm_config_repository

pytestmark = pytest.mark.unit

_PREFIX = "LLM role routing: "
_KEY = "azure-key-must-not-be-logged"  # pragma: allowlist secret

#: Chat on azure, classifier
#: and synthesis pinned to gemini with no model, so the spec's role default.
_EXPECTED = (
    "chat=azure/gpt-6-luna-1 (provider env-default, model env-default); "
    "classifier=gemini/gemini-3.5-flash-lite (provider env-default, model spec-default); "
    "synthesis=gemini/gemini-3.5-flash-lite (provider env-default, model spec-default); "
    "knowledge=azure/gpt-6-luna-1 (provider inherited, model env-default); "
    "da=azure/gpt-6-luna-1 (provider inherited, model env-default); "
    "structured_output=azure/gpt-6-luna-1 (provider inherited, model env-default)"
)

_ROLE_ENV = tuple(
    f"{role}_{half}"
    for role in ("CLASSIFIER", "SYNTHESIS", "KNOWLEDGE", "DA", "STRUCTURED_OUTPUT")
    for half in ("PROVIDER", "MODEL")
)


@pytest.fixture
def env(monkeypatch):
    for var in _ROLE_ENV:
        monkeypatch.delenv(var, raising=False)
    for key, value in {
        "FAULTMAVEN_SKIP_DOTENV": "1",
        "CHAT_PROVIDER": "azure",
        "CHAT_MODEL": "gpt-6-luna-1",
        "AZURE_API_KEY": _KEY,
        "AZURE_API_BASE": "https://example.invalid/openai/v1",
        "GEMINI_API_KEY": "gemini-test-key",  # pragma: allowlist secret
        "CLASSIFIER_PROVIDER": "gemini",
        "SYNTHESIS_PROVIDER": "gemini",
        "SKIP_SERVICE_CHECKS": "true",
    }.items():
        monkeypatch.setenv(key, value)
    reset_settings()
    reset_registry()
    yield monkeypatch
    monkeypatch.undo()
    reset_settings()
    reset_registry()


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if _PREFIX in r.getMessage()]


# ── the line ─────────────────────────────────────────────────────────────────


def test_every_role_is_named_with_its_provider_model_and_sources(env):
    assert describe_role_routing(get_settings().llm) == _EXPECTED


def test_a_stored_key_is_reported_as_the_dashboards_override(env):
    line = describe_role_routing(get_settings().llm, {"chat_model"})

    assert line.startswith(
        "chat=azure/gpt-6-luna-1 (provider env-default, model admin-override); "
    )


def test_an_unset_chat_provider_is_named_unset(env):
    llm = get_settings().llm.model_copy(
        update={"chat_provider": LLMProvider.NOT_SET, "chat_model": None}
    )

    assert describe_role_routing(llm).startswith(
        "chat=unset/unset (provider env-default, model spec-default); "
    )


def test_no_credential_reaches_the_line(env):
    assert _KEY not in describe_role_routing(get_settings().llm, {"azure_api_key"})


# ── startup: once per serving process ───────────────────────────────────────


@pytest.mark.parametrize("advisories, logged", [(True, 1), (False, 0)])
def test_a_standalone_start_logs_it_once_and_the_launcher_not_at_all(
    env, caplog, advisories, logged
):
    with (
        patch("faultmaven.config.deployment_coherence.validate_deployment_coherence"),
        patch("faultmaven.config.persistent_database.require_persistent_database"),
        patch("faultmaven.config.worker_stores.refuse_configured_per_process_stores"),
        patch("faultmaven.config.protection.refuse_wildcard_cors_on_a_deployed_box"),
        patch(
            "faultmaven.infrastructure.observability.opik_sdk.refuse_content_capture"
        ),
        patch("faultmaven.infrastructure.security.pseudonym_key.resolve_pseudonym_key"),
        caplog.at_level(logging.INFO),
    ):
        configuration_gates.validate_configuration(
            get_settings(), advisories=advisories
        )

    assert _lines(caplog) == [_PREFIX + _EXPECTED] * logged


async def _finalize(monkeypatch, applied, *, advisories=True):
    """Run the cloud finalize step with the override store replaced and the
    LLM gates skipped: what is judged here is the line, not the gates."""
    monkeypatch.setattr(cfg, "apply_overrides_at_startup", applied)
    monkeypatch.setattr(composition, "_is_test_environment", lambda *a, **k: True)
    monkeypatch.setattr(
        "faultmaven.bootstrap.data_init.ensure_schema_current", AsyncMock()
    )
    settings = SimpleNamespace(is_cloud=True, llm=get_settings().llm)
    return await composition._finalize_llm_settings(settings, advisories=advisories)


@pytest.mark.parametrize("advisories, logged", [(True, 1), (False, 0)])
async def test_a_cloud_start_names_the_keys_the_store_supplied(
    env, caplog, advisories, logged
):
    applied = AsyncMock(return_value=(7, frozenset({"chat_model"})))

    with caplog.at_level(logging.INFO):
        version = await _finalize(env, applied, advisories=advisories)

    assert version == 7
    assert len(_lines(caplog)) == logged
    if logged:
        assert (
            "chat=azure/gpt-6-luna-1 (provider env-default, model admin-override)"
            in (_lines(caplog)[0])
        )


async def test_a_degraded_cloud_start_names_the_environments_routing(env, caplog):
    """The store could not be read and the deployment may degrade: the pod
    serves the environment's settings, and says so."""
    applied = AsyncMock(side_effect=ConnectionError("store down"))

    with (
        patch.object(composition, "unbuilt_where_must_not_degrade"),
        caplog.at_level(logging.INFO),
    ):
        assert await _finalize(env, applied) is None

    assert _lines(caplog) == [_PREFIX + _EXPECTED]


# ── the launcher: silent when it passes, named when it refuses ─────────────


def _refuse(*_args, **_kwargs):
    raise RuntimeError("refused by an LLM gate")


@pytest.mark.parametrize("refused, logged", [(False, 0), (True, 1)])
def test_the_standalone_launcher_names_the_routing_it_refuses(
    env, caplog, refused, logged
):
    """Several workers: the launcher's refusal exits before any worker could
    log the line, so the launcher names it, and only then."""
    gate = _refuse if refused else (lambda *a, **k: None)
    with (
        patch("faultmaven.config.deployment_coherence.validate_deployment_coherence"),
        patch("faultmaven.config.persistent_database.require_persistent_database"),
        patch("faultmaven.config.worker_stores.refuse_configured_per_process_stores"),
        patch("faultmaven.config.protection.refuse_wildcard_cors_on_a_deployed_box"),
        patch(
            "faultmaven.infrastructure.observability.opik_sdk.refuse_content_capture"
        ),
        patch("faultmaven.infrastructure.security.pseudonym_key.resolve_pseudonym_key"),
        patch("faultmaven.config.llm_gates.validate_llm_configuration", gate),
        patch.object(composition, "_is_test_environment", lambda *a, **k: False),
        caplog.at_level(logging.INFO),
    ):
        if refused:
            with pytest.raises(RuntimeError):
                configuration_gates.validate_configuration(
                    get_settings(), advisories=False
                )
        else:
            configuration_gates.validate_configuration(get_settings(), advisories=False)

    assert _lines(caplog) == [_PREFIX + _EXPECTED] * logged


@pytest.mark.parametrize("refused, logged", [(False, 0), (True, 1)])
async def test_the_cloud_launcher_names_the_routing_it_refuses(
    env, caplog, refused, logged
):
    applied = AsyncMock(return_value=(None, frozenset({"chat_model"})))
    env.setattr(cfg, "apply_overrides_at_startup", applied)
    env.setattr("faultmaven.bootstrap.data_init.ensure_schema_current", AsyncMock())
    env.setattr(composition, "_is_test_environment", lambda *a, **k: False)
    gate = _refuse if refused else (lambda *a, **k: None)
    env.setattr("faultmaven.config.llm_gates.validate_llm_configuration", gate)
    settings = SimpleNamespace(is_cloud=True, llm=get_settings().llm)

    with caplog.at_level(logging.INFO):
        if refused:
            with pytest.raises(RuntimeError):
                await composition._finalize_llm_settings(settings, advisories=False)
        else:
            await composition._finalize_llm_settings(settings, advisories=False)

    assert len(_lines(caplog)) == logged
    if logged:
        assert (
            "chat=azure/gpt-6-luna-1 (provider env-default, model admin-override)"
            in (_lines(caplog)[0])
        )


# ── hot reload: the same line, only when a configuration is installed ──────


async def test_an_installed_reload_logs_the_routing_it_installed(env, caplog):
    env.setattr(
        llm_config_repository,
        "get_all_overrides",
        AsyncMock(return_value={"classifier_model": "gemini-3.8-flash"}),
    )

    with caplog.at_level(logging.INFO):
        assert await cfg.reload_llm_config() is None

    (line,) = _lines(caplog)
    assert line.startswith("LLM configuration reloaded from overrides. " + _PREFIX)
    assert (
        "classifier=gemini/gemini-3.8-flash (provider env-default, model admin-override)"
        in line
    )


async def test_a_refused_reload_logs_no_routing(env, caplog):
    env.setattr(llm_config_repository, "get_all_overrides", AsyncMock(return_value={}))

    def refuse(_settings):
        raise LLMConfigurationRefused("refused")

    env.setattr(cfg, "refuse_candidate", refuse)

    with caplog.at_level(logging.INFO):
        assert await cfg.reload_llm_config() == "refused"

    assert _lines(caplog) == []
