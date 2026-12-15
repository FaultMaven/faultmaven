"""A role set to a provider that cannot run is refused, never rerouted (#3436, R4).

No role ships pinned: an unset role follows ``CHAT_PROVIDER``. A role whose
own ``<ROLE>_PROVIDER`` is set sends there and nowhere else, so startup and a
save refuse one whose provider lacks what it needs or was not built. Built
from real ``LLMSettings`` read from the environment, never a ``Mock``.
"""

import os
import re
from types import SimpleNamespace

import pytest

from faultmaven.config import llm_config_overrides
from faultmaven.config.llm_gates import refuse_unusable_llm_configuration
from faultmaven.config.llm_validation import validate_role_providers
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import build_settings, reset_settings
from faultmaven.container.providers.infrastructure import resolve_da_target
from faultmaven.exceptions import LLM_CONFIG_ERROR
from faultmaven.infrastructure.llm.providers.registry import (
    ProviderRegistry,
    reset_registry,
)
from faultmaven.models.exceptions import LLMProviderError
from tests.utils import sockets_refused

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_ROLE_VARS = re.compile(r"^([A-Z]+_)?(PROVIDER|MODEL|[A-Z_]+_MODEL|[A-Z_]+_PROVIDER)$")
_KEYS = re.compile(r"^[A-Z]+_API_KEY$")

ROLES = ("classifier", "synthesis", "knowledge", "da", "structured_output")


@pytest.fixture
def env(monkeypatch):
    """OpenAI anchor with its key and nothing else configured."""
    for var in list(os.environ):
        if _ROLE_VARS.match(var) or _KEYS.match(var) or var == "LOCAL_LLM_MODEL":
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    monkeypatch.setenv("SKIP_SERVICE_CHECKS", "false")
    reset_settings()
    reset_registry()
    with sockets_refused():
        yield monkeypatch
    monkeypatch.undo()
    reset_settings()
    reset_registry()


def _gate():
    settings = build_settings()
    refuse_unusable_llm_configuration(settings, ProviderRegistry(settings))


@pytest.mark.parametrize("role", ROLES)
def test_an_unset_role_follows_chat_and_needs_no_other_key(env, role):
    """Classifier and synthesis no longer ship on gemini: with only the
    anchor's key, every role resolves to it and the role gate passes."""
    settings = build_settings()
    route = resolve_role(settings.llm, role)
    assert route.provider == "openai"
    validate_role_providers(settings, ProviderRegistry(settings))


@pytest.mark.parametrize("role", ROLES)
def test_a_role_on_a_provider_without_its_key_refuses_startup(env, role):
    variable = f"{role.upper()}_PROVIDER"
    env.setenv(variable, "groq")
    with pytest.raises(
        ValueError,
        match=rf"{variable}='groq' requires GROQ_API_KEY.*unset {variable} to "
        "follow CHAT_PROVIDER",
    ):
        _gate()


def test_a_role_on_a_provider_missing_more_than_its_key_refuses(env):
    """Azure needs its endpoint as well as its key; the key alone refuses."""
    env.setenv("SYNTHESIS_PROVIDER", "azure")
    env.setenv("AZURE_API_KEY", "z-key")
    with pytest.raises(ValueError, match=r"SYNTHESIS_PROVIDER='azure' requires"):
        _gate()


def test_a_role_on_a_provider_the_registry_did_not_build_refuses(env):
    env.setenv("CLASSIFIER_PROVIDER", "groq")
    env.setenv("GROQ_API_KEY", "q-key")
    settings = build_settings()
    unbuilt = SimpleNamespace(get_provider=lambda name: None)
    with pytest.raises(ValueError, match=r"CLASSIFIER_PROVIDER='groq' names a "):
        validate_role_providers(settings, unbuilt)


def test_a_role_on_a_configured_provider_passes(env):
    env.setenv("CLASSIFIER_PROVIDER", "groq")
    env.setenv("GROQ_API_KEY", "q-key")
    settings = build_settings()
    validate_role_providers(settings, ProviderRegistry(settings))


def test_a_save_is_judged_by_the_same_refusal(env):
    """``startup_refusal`` judges what a save would leave stored by the gate
    startup runs, so the role refusal reaches the save too."""
    assert llm_config_overrides.startup_refusal({}) is None
    env.setenv("SYNTHESIS_PROVIDER", "groq")
    reason = llm_config_overrides.startup_refusal({})
    assert reason is not None and "SYNTHESIS_PROVIDER='groq'" in reason


def test_an_unbuilt_da_provider_raises_rather_than_using_the_router(env):
    """A DA turn is sent to its provider or not at all: before R4 an
    unavailable DA provider gave (None, None) and the turn ran on the router."""
    env.setenv("DA_PROVIDER", "groq")
    reset_settings()
    reset_registry()
    with pytest.raises(LLMProviderError, match="DA_PROVIDER='groq'") as raised:
        resolve_da_target()
    assert raised.value.error_code == LLM_CONFIG_ERROR

    env.setenv("GROQ_API_KEY", "q-key")
    reset_settings()
    reset_registry()
    provider, _ = resolve_da_target()
    assert provider.provider_name == "groq"
