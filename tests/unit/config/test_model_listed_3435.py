"""Whether each role's model is in its provider's list in the model spec (#3435).

``model_listed`` reads the spec the installed settings name (the packaged file
with any operator file over it). ``llm_models_listed`` on
``GET /admin/config/status`` is pinned with the other status features
(``tests/unit/api/test_admin_config_endpoints.py``).
"""

from __future__ import annotations

import logging

import pytest

from faultmaven.config import settings as settings_module
from faultmaven.config.llm_model_spec import load_model_spec
from faultmaven.config.role_routing import (
    model_listed,
    resolve_role_routing,
    unlisted_models,
    warn_unlisted_models,
)
from faultmaven.config.settings import LLM_MODEL_TASKS, LLMSettings

pytestmark = [pytest.mark.unit, pytest.mark.llm]


@pytest.fixture
def llm(monkeypatch):
    """Settings on the shipped defaults: the gemini anchor and its pins."""
    for role in LLM_MODEL_TASKS:
        monkeypatch.delenv(f"{role.upper()}_PROVIDER", raising=False)
        monkeypatch.delenv(f"GEMINI_{role.upper()}_MODEL", raising=False)
    for name in ("GEMINI_MODEL", "OPENAI_MODEL", "LLM_MODEL_SPEC_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "gemini")
    return LLMSettings()


def test_a_listed_model_is_listed():
    assert model_listed("openai", "gpt-6-luna") is True
    assert model_listed("openai", " gpt-6-luna ") is True


def test_a_closed_catalogue_reports_a_model_it_does_not_list():
    assert model_listed("openai", "gpt-0-unlisted") is False
    # The exact id: HuggingFace ids are mixed-case, and a dated Claude id is
    # not the listed one.
    listed = load_model_spec().providers["huggingface"].models[0]
    assert model_listed("huggingface", listed) is True
    assert model_listed("huggingface", listed.lower()) is False
    assert model_listed("anthropic", "claude-sonnet-4-6-20260101") is False


def test_nothing_is_checked_without_a_model_or_on_an_open_catalogue():
    assert model_listed("openai", "") is None
    assert model_listed("openai", "  ") is None
    assert model_listed("azure", "my-deployment") is None
    assert model_listed("local", "llama3.2") is None
    assert model_listed("no-such-provider", "m") is None


def test_an_operator_file_lists_a_deployment(tmp_path):
    path = tmp_path / "spec.toml"
    path.write_text("[providers.azure]\nmodels = ['my-deployment']\n")

    class _Installed:
        class llm:
            model_spec_file = str(path)

    settings_module.install_settings(_Installed)
    try:
        assert model_listed("azure", "my-deployment") is True
        assert model_listed("azure", "other-deployment") is None
    finally:
        settings_module.reset_settings()


def test_every_shipped_default_role_is_listed(llm):
    rows = resolve_role_routing(llm)
    assert {row.role: row.model_listed for row in rows} == {
        role: True for role in LLM_MODEL_TASKS
    }
    assert unlisted_models(llm) == {}


def test_unlisted_models_name_each_pair_once_with_its_roles(llm):
    object.__setattr__(llm, "gemini_model", "gemini-0-unlisted")
    unlisted = unlisted_models(llm)
    [(pair, roles)] = unlisted.items()
    assert pair == ("gemini", "gemini-0-unlisted")
    # The pinned roles keep their own listed models; the ones following the
    # anchor take its base model.
    assert "chat" in roles and "classifier" not in roles
    rows = {row.role: row for row in resolve_role_routing(llm)}
    assert all(rows[role].model_listed is False for role in roles)


def test_chat_is_judged_on_the_model_it_sends(monkeypatch):
    """The registry builds the chat provider with its base model; a leftover
    ``{PROVIDER}_CHAT_MODEL`` is never sent, so it is never judged."""
    monkeypatch.setenv("CHAT_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_CHAT_MODEL", "gemini-0-old")
    llm = LLMSettings()
    chat = {row.role: row for row in resolve_role_routing(llm)}["chat"]
    assert (chat.model, chat.model_listed) == (llm.get_base_model(), True)
    assert ("gemini", "gemini-0-old") not in unlisted_models(llm)


def test_the_boot_advisory_warns_once_per_pair(llm, caplog):
    object.__setattr__(llm, "gemini_model", "gemini-0-unlisted")
    with caplog.at_level(logging.WARNING, logger="faultmaven.config.role_routing"):
        warn_unlisted_models(llm)
    [record] = caplog.records
    assert "gemini-0-unlisted on gemini (chat" in record.getMessage()


def test_the_boot_advisory_is_silent_when_every_model_is_listed(llm, caplog):
    with caplog.at_level(logging.WARNING, logger="faultmaven.config.role_routing"):
        warn_unlisted_models(llm)
    assert caplog.records == []
