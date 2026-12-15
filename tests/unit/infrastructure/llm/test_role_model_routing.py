"""Per-role (provider, model) routing must actually reach the provider.

Per-role models (once a `{PROVIDER}_{TASK}_MODEL` matrix, since #3436 the
`<ROLE>_PROVIDER` / `<ROLE>_MODEL` pairs) were silently unhonoured downstream:

  - the registry built every provider with ``models=[<base model>]``, and
  - ``BaseLLMProvider.get_effective_model`` honours a requested model ONLY if
    it is in ``config.models``,

so every per-task model override was quietly replaced by the base model at
call time. Two roles could never run different models on one provider — the
brief's §1 problem — while the configuration surface claimed they could.

Pins (the models a provider is built with, `provider_models`, are pinned in
`tests/unit/config/test_resolve_role_3436.py`):
  2. a role is pinned (``resolve_role(...).pinned``) ONLY when the operator
     explicitly set the role provider (unpinned = follow CHAT_PROVIDER);
  3. the registry folds role models into ``config.models`` with the chat
     model still first (``default_model`` derives from models[0], so
     no-override calls are unchanged);
  4. `get_effective_model` honours a configured per-task model, and a model it
     must discard falls back LOUDLY (warning log), never silently.
"""

import logging

import pytest

from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLMProvider, LLMSettings
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.openai_provider import OpenAIProvider

# Every env var these tests touch, cleared up front. `LLMSettings` reads the
# process environment only (it has no `env_file`, #2140), so clearing it
# isolates each construction, which exact-list assertions like
# `config.models == [...]` depend on.
_ENV_VARS = (
    "CHAT_PROVIDER",
    "CHAT_MODEL",
    "DA_PROVIDER",
    "DA_MODEL",
    "CLASSIFIER_PROVIDER",
    "CLASSIFIER_MODEL",
    "SYNTHESIS_PROVIDER",
    "SYNTHESIS_MODEL",
    "OPENAI_API_KEY",
)


@pytest.fixture
def clean_env(monkeypatch):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _pin(settings, role):
    """The provider a role is landed on with ``provider_override``, or None."""
    route = resolve_role(settings, role)
    return route.provider if route.pinned else None


@pytest.mark.unit
@pytest.mark.llm
class TestExplicitRoleProvider:
    def test_none_for_roles_that_follow_chat_by_default(self, clean_env):
        """Every role ships UNSET (#3436, R4), so it follows CHAT_PROVIDER —
        ``None`` is what tells the call site not to pass a provider_override."""
        settings = LLMSettings()
        for role in (
            "da",
            "knowledge",
            "structured_output",
            "classifier",
            "synthesis",
        ):
            assert _pin(settings, role) is None, role

    def test_explicitly_unset_pin_falls_back_to_chat(self, clean_env):
        """A role provider set to None follows CHAT_PROVIDER, which is what
        commenting the key out in .env does."""
        settings = LLMSettings(classifier_provider=None)
        assert _pin(settings, "classifier") is None

    def test_name_when_role_provider_set(self, clean_env):
        clean_env.setenv("CLASSIFIER_PROVIDER", "groq")
        settings = LLMSettings()
        assert _pin(settings, "classifier") == "groq"

    def test_chat_is_the_primary_provider_field(self, clean_env):
        clean_env.setenv("CHAT_PROVIDER", "gemini")
        settings = LLMSettings()
        assert resolve_role(settings, "chat").provider == "gemini"

    def test_unknown_role_is_none(self, clean_env):
        # An unknown role follows chat; it must not raise in a call site.
        assert _pin(LLMSettings(), "nonexistent") is None


@pytest.mark.unit
@pytest.mark.llm
class TestRegistryFoldsTaskModelsIntoProviderConfig:
    """The registry must configure a provider for EVERY model a role can
    resolve to — that list membership is what `get_effective_model` honours."""

    def _create_config(self, monkeypatch):
        from types import SimpleNamespace

        from faultmaven.infrastructure.llm.providers.registry import (
            PROVIDER_SCHEMA,
            ProviderRegistry,
        )

        # `_create_provider_config` reads only `self.settings.llm`; a
        # namespace around a fresh LLMSettings keeps the global settings
        # singleton out of the test.
        registry = ProviderRegistry(settings=SimpleNamespace(llm=LLMSettings()))
        return registry._create_provider_config("openai", PROVIDER_SCHEMA["openai"])

    def test_models_list_carries_chat_plus_role_models(self, clean_env):
        clean_env.setenv("CHAT_PROVIDER", "openai")
        clean_env.setenv("OPENAI_API_KEY", "sk-test")
        clean_env.setenv("CHAT_MODEL", "gpt-5.6-luna")
        clean_env.setenv("CLASSIFIER_MODEL", "gpt-5.4-mini")
        config = self._create_config(clean_env)
        assert config is not None
        assert config.models == ["gpt-5.6-luna", "gpt-5.4-mini"]
        # The chat model stays models[0] → default_model → no-override calls
        # are byte-identical to before.
        assert config.default_model == "gpt-5.6-luna"

    def test_role_model_equal_to_chat_not_duplicated(self, clean_env):
        clean_env.setenv("CHAT_PROVIDER", "openai")
        clean_env.setenv("OPENAI_API_KEY", "sk-test")
        clean_env.setenv("CHAT_MODEL", "gpt-5.6-luna")
        clean_env.setenv("DA_MODEL", "gpt-5.6-luna")
        config = self._create_config(clean_env)
        assert config.models == ["gpt-5.6-luna"]


@pytest.mark.unit
@pytest.mark.llm
class TestGetEffectiveModelHonoursConfiguredTaskModel:
    def _provider(self):
        return OpenAIProvider(
            ProviderConfig(
                name="openai",
                api_key="sk-test",
                models=["gpt-5.6-luna", "gpt-5.4-mini"],
            )
        )

    def test_per_task_model_is_honoured(self):
        provider = self._provider()
        assert provider.get_effective_model("gpt-5.4-mini") == "gpt-5.4-mini"

    def test_no_request_uses_default(self):
        provider = self._provider()
        assert provider.get_effective_model(None) == "gpt-5.6-luna"

    def test_foreign_model_falls_back_loudly(self, caplog):
        """A model this provider is not configured for still falls back (the
        safe behavior — it is typically another provider's model arriving via
        the fallback chain) but must WARN: the silent version of this exact
        fallback is what made the per-task matrix a no-op."""
        provider = self._provider()
        with caplog.at_level(logging.WARNING):
            effective = provider.get_effective_model("llama-3.3-70b-versatile")
        assert effective == "gpt-5.6-luna"
        assert any(
            "llama-3.3-70b-versatile" in r.message and "falling back" in r.message
            for r in caplog.records
        ), "discarding a requested model must not be silent"

    def test_repeat_of_the_same_foreign_model_warns_once(self, caplog):
        """The registry hands the SAME requested model to every provider in the
        routing order, so one call on a fallback chain already produces a line
        per non-owning provider — and the condition is documented as normal.
        Warning per call on top of that is log volume proportional to request
        rate. The FIRST warning stays: it is what makes a genuine per-task
        misconfiguration visible."""
        provider = self._provider()
        with caplog.at_level(logging.WARNING):
            for _ in range(4):
                provider.get_effective_model("llama-3.3-70b-versatile")
        assert (
            len([r for r in caplog.records if "llama-3.3-70b-versatile" in r.message])
            == 1
        )

    def test_a_different_foreign_model_still_warns(self, caplog):
        """Memoized per requested model, not "warned once and done" — a second,
        different misconfiguration must still be visible."""
        provider = self._provider()
        with caplog.at_level(logging.WARNING):
            provider.get_effective_model("llama-3.3-70b-versatile")
            provider.get_effective_model("claude-sonnet-4-6")
        assert any("llama-3.3-70b-versatile" in r.message for r in caplog.records)
        assert any("claude-sonnet-4-6" in r.message for r in caplog.records)

    def test_memo_is_per_provider_instance(self, caplog):
        """A fresh provider has its own memo — otherwise a process-wide cache
        would silence the warning for every deployment after the first."""
        with caplog.at_level(logging.WARNING):
            self._provider().get_effective_model("llama-3.3-70b-versatile")
            self._provider().get_effective_model("llama-3.3-70b-versatile")
        assert (
            len([r for r in caplog.records if "llama-3.3-70b-versatile" in r.message])
            == 2
        )
