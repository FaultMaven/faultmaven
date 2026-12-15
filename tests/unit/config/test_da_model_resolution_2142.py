"""The investigation model the startup checks judge is the model the turn sends (#2142).

`get_da_model()` once resolved `{PROVIDER}_DA_MODEL` while the tool loop sent
the base model without `DA_PROVIDER`, so the gates judged a model no turn ever
ran. Since #3436 the route is one pair: `DA_MODEL` alone is the da route's
model, the tool loop's router path sends it (`route_kwargs`), and the gates
judge it.
"""

import os
from types import SimpleNamespace as NS

import pytest

from faultmaven.config import settings as settings_module
from faultmaven.config.investigation_capability import (
    InvestigationToolingError,
    resolve_enforcement_classes,
    resolve_investigation_capability,
    validate_investigation_tooling,
    warn_best_effort_enforcement,
)
from faultmaven.config.role_routing import resolve_role, resolve_role_routing
from faultmaven.config.settings import LLMSettings
from faultmaven.container.providers.infrastructure import resolve_da_target
from faultmaven.infrastructure.llm.providers.fireworks_provider import (
    FireworksProvider,
)

pytestmark = [pytest.mark.unit, pytest.mark.llm]

FW_BASE = "accounts/fireworks/models/minimax-m2p7"  # on the tool-calling denylist
FW_DA = "accounts/fireworks/models/deepseek-v4-flash"
AN_BASE = "claude-sonnet-4-6"
AN_DA = "claude-opus-5-5"


class _Provider:
    """Answers tool calling by model id, as the Fireworks denylist does."""

    def supports_tool_calling(self, model=None):
        return model not in FireworksProvider._TOOL_CALLING_DENYLIST

    def get_structured_output_capability(self, model=None):
        return NS(value="best_effort")


class _Registry:
    def get_provider(self, name):
        return _Provider()


@pytest.fixture
def env(monkeypatch):
    """No provider or model variable leaks in; `LLMSettings` reads only the
    process environment (it has no `env_file`)."""
    for var in list(os.environ):
        if var.endswith(("_PROVIDER", "_MODEL")):
            monkeypatch.delenv(var)
    monkeypatch.setenv("CHAT_PROVIDER", "fireworks")
    monkeypatch.setenv("CHAT_MODEL", FW_BASE)
    return monkeypatch


def _investigation_row(llm):
    resolved = resolve_enforcement_classes(NS(llm=llm), _Registry())
    return next(r for r in resolved.roles if r.role.startswith("investigation"))


def test_da_model_alone_is_judged_and_sent(env):
    env.setenv("DA_MODEL", FW_DA)
    llm = LLMSettings()

    route = resolve_role(llm, "da")
    assert (route.provider, route.model) == ("fireworks", FW_DA)
    # The tool loop's router path sends it: no DA provider is built.
    assert route.route_kwargs() == {"model": FW_DA}
    env.setattr(settings_module, "get_settings", lambda: NS(llm=llm))
    assert resolve_da_target() == (None, None)

    capability = resolve_investigation_capability(NS(llm=llm), _Registry())
    assert (capability.model, capability.tool_capable) == (FW_DA, True)
    assert _investigation_row(llm).model == FW_DA

    [da_row] = [r for r in resolve_role_routing(llm) if r.role == "da"]
    assert (da_row.model, da_row.model_key) == (FW_DA, "DA_MODEL")


def test_without_da_variables_the_chat_model_is_judged(env):
    llm = LLMSettings()
    capability = resolve_investigation_capability(NS(llm=llm), _Registry())
    assert (capability.model, capability.tool_capable) == (FW_BASE, False)


@pytest.mark.parametrize(
    ("da_provider", "da_model", "expected"),
    [
        (None, None, FW_BASE),
        (None, FW_DA, FW_DA),
        ("anthropic", None, AN_BASE),  # anthropic's spec default
        ("anthropic", AN_DA, AN_DA),
    ],
)
def test_every_da_combination_judges_the_sent_model(
    env, da_provider, da_model, expected
):
    if da_provider:
        env.setenv("DA_PROVIDER", da_provider)
    if da_model:
        env.setenv("DA_MODEL", da_model)
    llm = LLMSettings()

    assert resolve_role(llm, "da").model == expected
    assert resolve_investigation_capability(NS(llm=llm), _Registry()).model == expected
    assert _investigation_row(llm).model == expected


def test_local_without_da_provider_judges_local_model(env):
    env.setenv("CHAT_PROVIDER", "local")
    env.setenv("CHAT_MODEL", "qwen3:32b")
    assert resolve_role(LLMSettings(), "da").model == "qwen3:32b"


def test_structured_output_provider_carries_the_tool_loop(env):
    """Without DA variables the tool loop sends `provider_override` and the
    structured-output model, so that is the model the gate judges."""
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    env.setenv("STRUCTURED_OUTPUT_MODEL", "gpt-x")
    capability = resolve_investigation_capability(NS(llm=LLMSettings()), _Registry())
    assert (capability.provider, capability.model) == ("openai", "gpt-x")
    assert capability.tool_capable is True
    assert capability.source.startswith("STRUCTURED_OUTPUT_PROVIDER")


def test_a_tool_incapable_structured_output_model_fails_the_gate(env):
    env.setenv("CHAT_PROVIDER", "openai")
    env.setenv("CHAT_MODEL", "gpt-x")
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "fireworks")
    env.setenv("STRUCTURED_OUTPUT_MODEL", FW_BASE)
    with pytest.raises(InvestigationToolingError, match="minimax-m2p7") as exc:
        validate_investigation_tooling(NS(llm=LLMSettings()), _Registry())
    assert "STRUCTURED_OUTPUT_PROVIDER" in str(exc.value)
    assert "CHAT_PROVIDER" not in str(exc.value)


def test_an_uninitialized_structured_output_provider_is_named_as_such(env):
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    with pytest.raises(InvestigationToolingError) as exc:
        validate_investigation_tooling(NS(llm=LLMSettings()), NS(get_provider={}.get))
    assert "'openai' is not initialized" in str(exc.value)
    assert "does not support tool calling" not in str(exc.value)


def test_opt_in_warning_names_an_uninitialized_provider_as_such(env, caplog):
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    env.setenv("STRUCTURED_OUTPUT_MODEL", "gpt-x")
    env.setenv("ALLOW_TOOLLESS_INVESTIGATION", "true")
    with caplog.at_level("WARNING"):
        validate_investigation_tooling(NS(llm=LLMSettings()), NS(get_provider={}.get))
    assert "'openai' is not initialized" in caplog.text
    assert "does not support tool calling" not in caplog.text
    assert "model gpt-x, resolved from STRUCTURED_OUTPUT_PROVIDER" in caplog.text


def test_a_registry_error_is_named_by_class_never_by_text(env, caplog):
    def _raise(name):
        raise RuntimeError("zqxmarker-2142")

    env.setenv("ALLOW_TOOLLESS_INVESTIGATION", "true")
    settings = NS(llm=LLMSettings())
    cap = resolve_investigation_capability(settings, NS(get_provider=_raise))
    assert "RuntimeError" in cap.reason
    assert "zqxmarker" not in cap.reason
    with caplog.at_level("WARNING"):
        validate_investigation_tooling(settings, NS(get_provider=_raise))
    assert caplog.records
    assert not [r for r in caplog.records if "zqxmarker" in r.getMessage()]


@pytest.mark.parametrize("da_var", ["DA_PROVIDER", "DA_MODEL"])
def test_a_tool_incapable_da_route_names_the_da_pair(env, da_var):
    """The remedy names the variable that chose the model, DA_MODEL set alone
    included: CHAT_PROVIDER did not choose it (#3436)."""
    env.setenv("CHAT_MODEL", FW_DA)
    env.setenv(da_var, "fireworks" if da_var == "DA_PROVIDER" else FW_BASE)
    if da_var == "DA_PROVIDER":
        env.setenv("DA_MODEL", FW_BASE)
    with pytest.raises(InvestigationToolingError, match="minimax-m2p7") as exc:
        validate_investigation_tooling(NS(llm=LLMSettings()), _Registry())
    assert "Use a tool-capable DA_MODEL" in str(exc.value)
    assert "tool-capable CHAT_PROVIDER" not in str(exc.value)


def test_a_tool_incapable_structured_output_model_names_its_pair(env):
    env.setenv("CHAT_MODEL", FW_DA)
    env.setenv("STRUCTURED_OUTPUT_MODEL", FW_BASE)
    with pytest.raises(InvestigationToolingError, match="minimax-m2p7") as exc:
        validate_investigation_tooling(NS(llm=LLMSettings()), _Registry())
    assert "Use a tool-capable STRUCTURED_OUTPUT_PROVIDER model" in str(exc.value)


def test_a_da_model_of_its_own_is_not_compensated(env):
    """A strict structured-output route does not carry a tool loop sent to
    DA_MODEL on the chat provider (#3436)."""
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    env.setenv("STRUCTURED_OUTPUT_MODEL", "gpt-x")
    providers = {
        "fireworks": _ClassProvider("best_effort"),
        "openai": _ClassProvider("strict"),
    }
    registry = NS(get_provider=providers.get)
    assert not resolve_enforcement_classes(
        NS(llm=LLMSettings()), registry
    ).degraded_roles
    env.setenv("DA_MODEL", FW_DA)
    resolved = resolve_enforcement_classes(NS(llm=LLMSettings()), registry)
    assert [r.role for r in resolved.degraded_roles] == ["investigation"]


def test_the_da_remedy_names_the_next_route(env):
    env.setenv("DA_PROVIDER", "fireworks")
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    with pytest.raises(InvestigationToolingError) as exc:
        validate_investigation_tooling(NS(llm=LLMSettings()), _Registry())
    assert (
        "its next route (STRUCTURED_OUTPUT_PROVIDER when set, else CHAT_PROVIDER)"
        in str(exc.value)
    )


def test_best_effort_structured_output_route_names_it_as_the_route(env, caplog):
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    with caplog.at_level("WARNING"):
        warn_best_effort_enforcement(NS(llm=LLMSettings()), _Registry())
    [warning] = [
        r.message for r in caplog.records if "investigation model" in r.message
    ]
    assert "change STRUCTURED_OUTPUT_PROVIDER, the route this role runs on" in warning


class _ClassProvider:
    def __init__(self, value):
        self._value = value

    def get_structured_output_capability(self, model=None):
        return NS(value=self._value)


@pytest.mark.parametrize(
    ("chat_class", "so_class", "degraded"),
    [
        ("strict", "strict", []),
        ("strict", "best_effort", ["investigation"]),
        ("best_effort", "strict", []),
        ("best_effort", "best_effort", ["investigation", "chat"]),
    ],
)
def test_enforcement_verdict_judges_the_structured_output_route(
    env, chat_class, so_class, degraded
):
    env.setenv("CHAT_MODEL", FW_DA)
    env.setenv("STRUCTURED_OUTPUT_PROVIDER", "openai")
    env.setenv("STRUCTURED_OUTPUT_MODEL", "gpt-x")
    providers = {
        "fireworks": _ClassProvider(chat_class),
        "openai": _ClassProvider(so_class),
    }
    registry = NS(get_provider=providers.get)
    resolved = resolve_enforcement_classes(NS(llm=LLMSettings()), registry)
    assert [r.role for r in resolved.degraded_roles] == degraded
