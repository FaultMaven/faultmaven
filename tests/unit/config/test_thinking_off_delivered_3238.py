"""Which roles run on a model that a thinking-off request may not reach (#3238).

claude-sonnet-5-5 had no measured thinking-off control, so a thinking-off
request reached it with no ``thinking`` key. On that model omission means
adaptive thinking at the documented default effort, and thinking took 3643 of
an 8000-token cap and cut the turn's answer. Nothing said so: no boot line, no
status field. These tests pin the predicate the provider answers, the
per-role resolution and the boot advisory. ``GET /admin/config/status``'s
``llm_thinking_off_delivered`` is pinned beside the other status features
(``tests/unit/api/test_admin_config_endpoints.py``).
"""

import logging

import pytest

from faultmaven.config import thinking_off
from faultmaven.config.settings import LLM_MODEL_TASKS, LLMSettings
from faultmaven.config.thinking_off import (
    UndeliveredThinkingOff,
    resolve_undelivered_thinking_off,
    warn_undelivered_thinking_off,
)
from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_ROLE_ENV = tuple(f"{role.upper()}_PROVIDER" for role in LLM_MODEL_TASKS)
_MODEL_ENV = ("ANTHROPIC_MODEL", "GEMINI_MODEL") + tuple(
    f"ANTHROPIC_{role.upper()}_MODEL" for role in LLM_MODEL_TASKS
)


def _anthropic() -> AnthropicProvider:
    return AnthropicProvider(
        ProviderConfig(
            name="anthropic",
            api_key="test-key",
            models=["claude-sonnet-4-6"],
            default_model="claude-sonnet-4-6",
        )
    )


# ---------------------------------------------------------------------------
# The provider's answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        # A measured cell.
        "claude-opus-5",
        "claude-opus-5-5",
        "claude-fable-5-1",
        "claude-sonnet-5-5",
        "claude-sonnet-5-5-20261201",
        # Thinking opt-in per the model docs: no key is off.
        "claude-opus-4-8",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
        "claude-opus-4-20250514",
    ],
)
def test_a_measured_or_opt_in_model_receives_thinking_off(model):
    assert _anthropic().thinking_off_delivered(model) is True


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-5",
        "claude-haiku-5-5",
        "claude-fable-5-2",
        "claude-mythos-5-1",
        "claude-opus-6",
        "not-a-claude-id",
    ],
)
def test_an_unmeasured_model_that_thinks_by_default_does_not(model):
    assert _anthropic().thinking_off_delivered(model) is False


def test_the_configured_default_is_judged_when_no_model_is_named():
    assert _anthropic().thinking_off_delivered() is True


def test_an_opt_in_model_is_not_labelled_unmeasured():
    """The starvation-guard warnings name the control; on an opt-in model
    "it may still think" would be false."""
    control = AnthropicProvider._thinking_off_control("claude-sonnet-4-6", None)
    assert control.body == {}
    assert "opt-in" in control.label
    unmeasured = AnthropicProvider._thinking_off_control("claude-sonnet-5", None)
    assert unmeasured.body == {}
    assert "may still think" in unmeasured.label


# ---------------------------------------------------------------------------
# Per role
# ---------------------------------------------------------------------------


class _Registry:
    """The two registry reads the resolver makes."""

    def __init__(self, providers):
        self._providers = providers

    def get_provider_status(self):
        return {name: {} for name in self._providers}

    def get_provider(self, name):
        return self._providers.get(name)


class _Delivers:
    def thinking_off_delivered(self, model=None):
        return True


@pytest.fixture
def llm(monkeypatch):
    """Anthropic as the anchor; the shipped gemini pins stay on gemini."""
    for var in _ROLE_ENV + _MODEL_ENV + ("CHAT_PROVIDER",):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "anthropic")

    def build(model: str) -> LLMSettings:
        monkeypatch.setenv("ANTHROPIC_MODEL", model)
        return LLMSettings()

    return build


def test_roles_on_an_unmeasured_model_are_reported_once_per_model(llm):
    settings = llm("claude-sonnet-5")
    registry = _Registry({"anthropic": _anthropic(), "gemini": _Delivers()})

    found = resolve_undelivered_thinking_off(settings, registry)

    assert len(found) == 1
    (entry,) = found
    assert (entry.provider, entry.model) == ("anthropic", "claude-sonnet-5")
    assert "chat" in entry.roles
    # The pinned roles run on gemini, which is not reported.
    assert not {"classifier", "synthesis", "multimodal"} & set(entry.roles)
    assert entry.describe().startswith("chat/")


def test_a_measured_model_reports_nothing(llm):
    settings = llm("claude-sonnet-5-5")
    registry = _Registry({"anthropic": _anthropic(), "gemini": _Delivers()})

    assert resolve_undelivered_thinking_off(settings, registry) == ()


def test_a_provider_the_registry_did_not_build_is_not_asked(llm):
    """A role pinned to an unbuilt provider is inert: its calls go to the
    chain, so its model is never sent a request."""
    settings = llm("claude-sonnet-5")
    registry = _Registry({"gemini": _Delivers()})

    assert resolve_undelivered_thinking_off(settings, registry) == ()


def test_a_probe_that_raises_is_logged_and_judged_unknown(llm, caplog):
    class _Raises:
        def thinking_off_delivered(self, model=None):
            raise RuntimeError("boom")

    settings = llm("claude-sonnet-5")
    registry = _Registry({"anthropic": _Raises(), "gemini": _Delivers()})

    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        assert resolve_undelivered_thinking_off(settings, registry) == ()

    assert "RuntimeError" in caplog.text
    assert "boom" not in caplog.text


def test_the_boot_advisory_names_the_roles_and_the_model(llm, caplog):
    settings = llm("claude-sonnet-5")
    registry = _Registry({"anthropic": _anthropic(), "gemini": _Delivers()})

    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        warn_undelivered_thinking_off(settings, registry)

    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert "anthropic/claude-sonnet-5" in record.getMessage()
    assert "Thinking off may not reach chat/" in record.getMessage()


def test_the_boot_advisory_is_silent_when_every_model_receives_it(llm, caplog):
    settings = llm("claude-sonnet-5-5")
    registry = _Registry({"anthropic": _anthropic(), "gemini": _Delivers()})

    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        warn_undelivered_thinking_off(settings, registry)

    assert caplog.records == []


def test_describe_joins_the_roles():
    entry = UndeliveredThinkingOff("anthropic", "claude-sonnet-5", ("chat", "da"))
    assert entry.describe() == "chat/da on anthropic/claude-sonnet-5"
