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
from faultmaven.config.settings import LLM_ROLES, LLMSettings
from faultmaven.config.thinking_off import (
    ThinkingOffVerdict,
    UndeliveredThinkingOff,
    resolve_thinking_off,
    warn_undelivered_thinking_off,
)
from faultmaven.infrastructure.llm.claude_model_id import claude_thinking_is_opt_in
from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.openrouter_provider import (
    OpenRouterProvider,
)

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_PAIR_ENV = tuple(
    f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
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
# The shared rule, and the OpenRouter route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model, opt_in",
    [
        ("claude-opus-4-8", True),
        ("claude-sonnet-4-6", True),
        ("claude-sonnet-4.6", True),
        ("claude-haiku-4-5-20251001", True),
        ("claude-3-7-sonnet-20250219", True),
        ("claude-3-5-haiku-latest", True),
        ("claude-3-opus-20240229", True),
        # OpenRouter spells the Claude 3 minor with a dot.
        ("claude-3.7-sonnet", True),
        ("claude-3.5-haiku-20241022", True),
        ("claude-opus-5", False),
        ("claude-sonnet-5", False),
        ("claude-sonnet-5-5", False),
        ("claude-haiku-5-5", False),
        ("claude-fable-5-1", False),
        ("claude-mythos-5", False),
        ("claude-sonnet-4-6-latest", False),
        ("", False),
        (None, False),
    ],
)
def test_thinking_is_opt_in_through_the_documented_versions(model, opt_in):
    assert claude_thinking_is_opt_in(model) is opt_in


def _openrouter(*models: str) -> OpenRouterProvider:
    return OpenRouterProvider(
        ProviderConfig(
            name="openrouter",
            api_key="test-key",
            models=list(models),
            default_model=models[0],
        )
    )


@pytest.mark.parametrize(
    "model, delivered",
    [
        # No control is sent through the gateway, so even a model with a
        # measured Anthropic cell may think there.
        ("anthropic/claude-sonnet-5-5", False),
        ("anthropic/claude-opus-5", False),
        ("anthropic/claude-sonnet-4.6", True),
        ("anthropic/claude-3.7-sonnet", True),
        ("openai/gpt-5", True),
        ("google/gemini-3.8-flash", True),
    ],
)
def test_an_openrouter_claude_route_that_thinks_by_default_is_reported(
    model, delivered
):
    assert _openrouter(model).thinking_off_delivered(model) is delivered


# ---------------------------------------------------------------------------
# Per sending role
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
    """Anthropic as the anchor; every role follows it unless a test sets one."""
    for var in _PAIR_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "anthropic")

    def build(model: str, **env: str) -> LLMSettings:
        monkeypatch.setenv("CHAT_MODEL", model)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return LLMSettings()

    return build


def _registry(**extra):
    return _Registry({"anthropic": _anthropic(), "gemini": _Delivers(), **extra})


def test_roles_on_an_unmeasured_model_are_reported_once_per_model(llm):
    settings = llm(
        "claude-sonnet-5", CLASSIFIER_PROVIDER="gemini", SYNTHESIS_PROVIDER="gemini"
    )
    verdict = resolve_thinking_off(settings, _registry())

    assert verdict.unknown == ()
    (entry,) = verdict.undelivered
    assert (entry.provider, entry.model) == ("anthropic", "claude-sonnet-5")
    assert entry.roles[:2] == ("chat", "investigation")
    # The roles pinned to gemini are not reported: gemini is not judged.
    assert not {"classifier", "synthesis"} & set(entry.roles)
    assert verdict.delivered is False


def test_a_measured_model_reports_nothing(llm):
    verdict = resolve_thinking_off(llm("claude-sonnet-5-5"), _registry())

    assert verdict == ThinkingOffVerdict()
    assert verdict.delivered is True


def test_a_role_is_judged_on_its_own_model(llm):
    """A role's own ``<ROLE>_MODEL`` is what its calls send, so it is judged
    there, apart from chat's."""
    settings = llm("claude-sonnet-5-5", KNOWLEDGE_MODEL="claude-sonnet-5")

    (entry,) = resolve_thinking_off(settings, _registry()).undelivered

    assert (entry.model, entry.roles) == ("claude-sonnet-5", ("knowledge",))


def test_a_structured_output_model_alone_is_judged(llm):
    """``STRUCTURED_OUTPUT_MODEL`` alone moves the schema-bound calls and the
    tool loop off chat's model, on chat's provider (#3436)."""
    settings = llm("claude-sonnet-5-5", STRUCTURED_OUTPUT_MODEL="claude-sonnet-5")

    (entry,) = resolve_thinking_off(settings, _registry()).undelivered

    assert (entry.model, entry.roles) == (
        "claude-sonnet-5",
        ("investigation", "structured_output"),
    )


def test_investigation_follows_the_structured_output_route(llm):
    """No DA_PROVIDER: the tool loop sends to STRUCTURED_OUTPUT_PROVIDER, as
    do the single shot and the no-tools fallback."""
    settings = llm(
        "claude-sonnet-5-5",
        STRUCTURED_OUTPUT_PROVIDER="openrouter",
        STRUCTURED_OUTPUT_MODEL="anthropic/claude-sonnet-5-5",
    )
    registry = _registry(openrouter=_openrouter("anthropic/claude-sonnet-5-5"))

    (entry,) = resolve_thinking_off(settings, registry).undelivered

    assert (entry.provider, entry.roles) == (
        "openrouter",
        ("investigation", "structured_output"),
    )


def test_the_structured_output_route_is_judged_beside_a_da_provider(llm):
    """With DA_PROVIDER set the tool loop goes there, but the single shot and
    the no-tools fallback still send to STRUCTURED_OUTPUT_PROVIDER."""
    settings = llm(
        "claude-sonnet-5-5",
        DA_PROVIDER="anthropic",
        STRUCTURED_OUTPUT_PROVIDER="openrouter",
        STRUCTURED_OUTPUT_MODEL="anthropic/claude-sonnet-5-5",
    )
    registry = _registry(openrouter=_openrouter("anthropic/claude-sonnet-5-5"))

    (entry,) = resolve_thinking_off(settings, registry).undelivered

    assert (entry.provider, entry.roles) == ("openrouter", ("structured_output",))


def test_no_structured_output_role_without_the_override(llm):
    settings = llm("claude-sonnet-5")

    (entry,) = resolve_thinking_off(settings, _registry()).undelivered

    assert "structured_output" not in entry.roles


def test_a_provider_the_registry_did_not_build_is_not_asked(llm):
    """A role pinned to an unbuilt provider is inert: its calls go to the
    chain, so its model is never sent a request."""
    settings = llm("claude-sonnet-5")

    assert resolve_thinking_off(settings, _Registry({"gemini": _Delivers()})) == (
        ThinkingOffVerdict()
    )


def test_a_probe_that_raises_is_unknown_not_delivered(llm, caplog):
    class _Raises:
        def thinking_off_delivered(self, model=None):
            raise RuntimeError("boom")

    settings = llm("claude-sonnet-5")
    registry = _Registry({"anthropic": _Raises(), "gemini": _Delivers()})

    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        verdict = resolve_thinking_off(settings, registry)

    assert verdict.delivered is False
    assert "chat on anthropic/claude-sonnet-5" in verdict.unknown
    assert "RuntimeError" in caplog.text
    assert "boom" not in caplog.text


def test_a_registry_that_raises_is_unknown_for_every_role(llm):
    class _Broken:
        def get_provider_status(self):
            raise RuntimeError("re-initializing")

    verdict = resolve_thinking_off(llm("claude-sonnet-5-5"), _Broken())

    assert verdict.unknown == ("every role",)
    assert verdict.delivered is False


def test_the_boot_advisory_names_the_roles_and_the_model(llm, caplog):
    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        warn_undelivered_thinking_off(llm("claude-sonnet-5"), _registry())

    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert "anthropic/claude-sonnet-5" in record.getMessage()
    assert "Thinking off may not reach chat/investigation" in record.getMessage()


def test_the_boot_advisory_is_silent_when_every_model_receives_it(llm, caplog):
    with caplog.at_level(logging.WARNING, logger=thinking_off.__name__):
        warn_undelivered_thinking_off(llm("claude-sonnet-5-5"), _registry())

    assert caplog.records == []


def test_describe_joins_the_roles():
    entry = UndeliveredThinkingOff("anthropic", "claude-sonnet-5", ("chat", "da"))
    assert entry.describe() == "chat/da on anthropic/claude-sonnet-5"
