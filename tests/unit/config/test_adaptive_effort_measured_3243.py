"""Which roles send tool calls to a model reached with adaptive thinking and
no effort (#3243).

Under ``ANTHROPIC_THINKING_MODE=adaptive`` a tool call carries the effort
measured for its model (``_ADAPTIVE_EFFORT``). A model without one runs its
default effort, bounded only by ``max_tokens``: measured on sonnet-5-5 and
opus-5-5, that cut the answer on most calls. ``llm_adaptive_effort_measured``
on ``GET /admin/config/status`` is pinned beside the other status features
(``tests/unit/api/test_admin_config_endpoints.py``).
"""

import pytest

from faultmaven.config.thinking_off import resolve_adaptive_effort
from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.openrouter_provider import (
    OpenRouterProvider,
)
from faultmaven.infrastructure.llm.providers.registry import PROVIDER_SCHEMA
from tests.unit.config.test_thinking_off_delivered_3238 import (  # noqa: F401
    _Registry,
    llm,
)

pytestmark = pytest.mark.unit


def _provider(mode):
    return AnthropicProvider(
        ProviderConfig(name="anthropic", api_key="k", models=["m"], thinking_mode=mode)
    )


class _Bounded:
    def adaptive_effort_bounded(self, model=None):
        return True


@pytest.mark.parametrize(
    "model,mode,bounded",
    [
        ("claude-sonnet-5-5", "adaptive", True),
        ("claude-opus-5-5-20261001", "adaptive", True),
        ("claude-fable-5-1", "adaptive", False),
        # `enabled` on a model that rejects budget_tokens is sent adaptive.
        ("claude-fable-5-1", "enabled", False),
        ("claude-opus-5-5", "enabled", True),
        # A model that keeps budget_tokens is sent `enabled`, not adaptive.
        ("claude-sonnet-4-6", "enabled", True),
        # A model that rejects adaptive is sent `enabled` instead.
        ("claude-sonnet-4-5", "adaptive", True),
        # An unparseable id is sent the configured mode, with no cell.
        ("my-claude-deployment", "adaptive", False),
        ("my-claude-deployment", "enabled", True),
        ("claude-fable-5-1", "off", True),
    ],
)
def test_the_provider_says_whether_adaptive_thinking_carries_an_effort(
    model, mode, bounded
):
    assert _provider(mode).adaptive_effort_bounded(model) is bounded


def test_roles_on_a_model_without_a_cell_are_reported(llm):
    registry = _Registry({"anthropic": _provider("adaptive"), "gemini": _Bounded()})

    verdict = resolve_adaptive_effort(llm("claude-fable-5-1"), registry)

    (entry,) = verdict.undelivered
    assert (entry.provider, entry.model) == ("anthropic", "claude-fable-5-1")
    assert entry.roles[:2] == ("chat", "investigation")
    assert verdict.delivered is False


@pytest.mark.parametrize(
    "model,mode", [("claude-opus-5-5", "adaptive"), ("claude-fable-5-1", "off")]
)
def test_a_measured_or_non_adaptive_model_reports_nothing(llm, model, mode):
    registry = _Registry({"anthropic": _provider(mode), "gemini": _Bounded()})

    verdict = resolve_adaptive_effort(llm(model), registry)

    assert verdict.undelivered == () and verdict.unknown == ()


def test_a_provider_that_sends_no_adaptive_thinking_is_bounded():
    """Gemini, the shipped default, and an OpenRouter route send no adaptive
    thinking control, so this question does not apply to them; thinking off
    on an OpenRouter Claude route is ``llm_thinking_off_delivered``'s."""
    route = "anthropic/claude-fable-5-1"
    openrouter = OpenRouterProvider(
        ProviderConfig(
            name="openrouter", api_key="k", models=[route], default_model=route
        )
    )
    assert openrouter.adaptive_effort_bounded(route) is True
    gemini_class = PROVIDER_SCHEMA["gemini"]["provider_class"]
    gemini = gemini_class(
        ProviderConfig(name="gemini", api_key="k", models=["gemini-3.8-flash"])
    )
    assert gemini.adaptive_effort_bounded("gemini-3.8-flash") is True


def test_the_getter_roles_are_not_judged(llm):
    """Classifier, synthesis and knowledge calls carry no tools, so each is a
    thinking-off call whatever the mode; pinned to an unmeasured model they
    are not reported here."""
    settings = llm(
        "claude-sonnet-5-5",
        CLASSIFIER_PROVIDER="anthropic",
        SYNTHESIS_PROVIDER="anthropic",
        KNOWLEDGE_PROVIDER="anthropic",
        ANTHROPIC_CLASSIFIER_MODEL="claude-fable-5-1",
        ANTHROPIC_SYNTHESIS_MODEL="claude-fable-5-1",
        ANTHROPIC_KNOWLEDGE_MODEL="claude-fable-5-1",
    )
    registry = _Registry({"anthropic": _provider("adaptive")})

    assert resolve_adaptive_effort(settings, registry).undelivered == ()


def test_a_probe_that_raises_is_unknown(llm):
    class _Raises:
        def adaptive_effort_bounded(self, model=None):
            raise RuntimeError("boom")

    registry = _Registry({"anthropic": _Raises(), "gemini": _Bounded()})

    verdict = resolve_adaptive_effort(llm("claude-fable-5-1"), registry)

    assert "chat on anthropic/claude-fable-5-1" in verdict.unknown
    assert verdict.delivered is False


def test_a_registry_that_raises_is_unknown_for_every_role(llm):
    class _Broken:
        def get_provider_status(self):
            raise RuntimeError("re-initializing")

    verdict = resolve_adaptive_effort(llm("claude-sonnet-5-5"), _Broken())

    assert verdict.unknown == ("every role",)
