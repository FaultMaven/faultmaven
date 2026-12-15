"""What #3436 b2 refuses, and the preset pairing it keeps (R3, R9).

A retired LLM variable refuses every settings build, naming its replacement
and never its value; a role on ``local`` with no model refuses startup, since
a local server has no default model; and a preset's ``CHAT_MODEL`` names a
model of the preset's ``CHAT_PROVIDER`` only.
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.llm_validation import (
    validate_llm_provider_credentials,
    validate_role_providers,
)
from faultmaven.config.retired_llm_variables import (
    RETIRED_LLM_VARIABLES,
    RetiredLLMVariableError,
    refuse_retired_llm_variables,
    retired_llm_variables,
)
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLM_ROLES, LLMSettings
from faultmaven.models.exceptions import ConfigurationError

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_PAIR_VARS = tuple(
    f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
)


def test_every_retired_name_is_counted():
    """Nine ``<P>_MODEL``, the 63 names of the ``<P>_<ROLE>_MODEL`` grammar
    (61 of them were fields), ``LOCAL_LLM_MODEL`` and the two removed roles."""
    assert len(RETIRED_LLM_VARIABLES) == 9 + 9 * 7 + 3
    assert {"GEMINI_MODEL", "OPENAI_DA_MODEL", "AZURE_CHAT_MODEL"} <= set(
        RETIRED_LLM_VARIABLES
    )
    assert {"LOCAL_LLM_MODEL", "CODE_PROVIDER", "MULTIMODAL_PROVIDER"} <= set(
        RETIRED_LLM_VARIABLES
    )
    assert not set(_PAIR_VARS) & set(RETIRED_LLM_VARIABLES)


@pytest.mark.parametrize("name", sorted(RETIRED_LLM_VARIABLES))
def test_each_retired_name_refuses_naming_its_replacement(name):
    with pytest.raises(RetiredLLMVariableError) as refused:
        refuse_retired_llm_variables({name: "secret-looking-value"})
    message = str(refused.value)
    assert name in message
    assert RETIRED_LLM_VARIABLES[name] in message
    assert "secret-looking-value" not in message


def test_any_letter_case_is_the_variable_and_blank_sets_nothing():
    assert retired_llm_variables({"gemini_model": "x"}) == [
        ("gemini_model", RETIRED_LLM_VARIABLES["GEMINI_MODEL"])
    ]
    assert retired_llm_variables({"GEMINI_MODEL": "  ", "OPENAI_MODEL": ""}) == []
    assert retired_llm_variables({"CHAT_MODEL": "x", "DA_MODEL": "y"}) == []


def test_the_replacement_names_the_role_pair():
    assert RETIRED_LLM_VARIABLES["OPENAI_DA_MODEL"] == (
        "DA_MODEL with DA_PROVIDER=openai"
    )
    assert "CHAT_MODEL" in RETIRED_LLM_VARIABLES["GEMINI_MODEL"]


def test_build_settings_refuses_a_retired_variable(monkeypatch):
    """The refusal is in ``build_settings``, so the API, the migration Job,
    every ``fm-*`` command and a reload refuse alike."""
    from faultmaven.config import settings as settings_module

    monkeypatch.setenv("FAULTMAVEN_SKIP_DOTENV", "1")
    monkeypatch.setenv("GEMINI_CLASSIFIER_MODEL", "gemini-3.5-flash")
    with pytest.raises(ConfigurationError, match="GEMINI_CLASSIFIER_MODEL"):
        settings_module.build_settings()


# ---------------------------------------------------------------------------
# A role on local names its model
# ---------------------------------------------------------------------------


@pytest.fixture
def pairs(monkeypatch):
    for var in _PAIR_VARS:
        monkeypatch.delenv(var, raising=False)

    def build(**env: str) -> SimpleNamespace:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return SimpleNamespace(llm=LLMSettings())

    return build


class _Built:
    def get_provider(self, name):
        return object()


def test_chat_on_local_without_a_model_refuses(pairs):
    settings = pairs(CHAT_PROVIDER="local", LOCAL_LLM_URL="http://localhost:9/v1")
    with pytest.raises(ValueError, match="CHAT_PROVIDER=local requires CHAT_MODEL"):
        validate_llm_provider_credentials(settings)

    settings = pairs(CHAT_MODEL="llama3.2")
    validate_llm_provider_credentials(settings)


def test_a_role_on_local_without_a_model_refuses(pairs, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    settings = pairs(
        CHAT_PROVIDER="openai",
        CLASSIFIER_PROVIDER="local",
        LOCAL_LLM_URL="http://localhost:9/v1",
    )
    with pytest.raises(ValueError, match="CLASSIFIER_MODEL"):
        validate_role_providers(settings, _Built())

    settings = pairs(CLASSIFIER_MODEL="small")
    validate_role_providers(settings, _Built())


# ---------------------------------------------------------------------------
# The preset's CHAT_MODEL goes with its CHAT_PROVIDER
# ---------------------------------------------------------------------------


def _preset_env(**env: str) -> dict:
    """``os.environ`` after the local preset applies over *env*."""
    from faultmaven.config.presets import apply_preset_defaults

    with patch.dict(os.environ, {"CONFIG_PRESET": "local", **env}, clear=True):
        apply_preset_defaults()
        return dict(os.environ)


def test_the_local_preset_supplies_its_chat_model():
    env = _preset_env()
    assert (env["CHAT_PROVIDER"], env["CHAT_MODEL"]) == ("local", "llama2")


def test_the_operators_chat_provider_is_not_sent_the_presets_model(monkeypatch):
    """``CONFIG_PRESET=local`` with ``CHAT_PROVIDER=openai`` (the override the
    presets document): llama2 would be sent to openai."""
    env = _preset_env(CHAT_PROVIDER="openai")
    assert "CHAT_MODEL" not in env

    for var in _PAIR_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "openai")
    chat = resolve_role(LLMSettings(), "chat")
    assert (chat.provider, chat.model) == (
        "openai",
        active_model_spec().providers["openai"].default_model,
    )
