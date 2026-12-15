"""The LLM model spec file: packaged and strictly read (#3435)."""

from __future__ import annotations

import copy
import re
import tomllib
import traceback
from datetime import date
from importlib import resources
from pathlib import Path

import pytest

from faultmaven.config import llm_model_spec
from faultmaven.config.llm_model_spec import (
    PACKAGED_SPEC,
    ModelSpecError,
    ModelWindow,
    TokenRates,
    load_model_spec,
)
from faultmaven.config.settings import LLMProvider, LLMSettings
from faultmaven.infrastructure.llm import pricing
from faultmaven.infrastructure.llm.pricing import rates_in
from faultmaven.infrastructure.llm.providers.registry import PROVIDER_SCHEMA

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]


def _packaged_raw() -> dict:
    text = (
        resources.files("faultmaven.config").joinpath(PACKAGED_SPEC).read_text("utf-8")
    )
    return tomllib.loads(text)


def _with(raw: dict, change: dict) -> dict:
    """``raw`` with ``change`` written into it, table by table."""
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(raw.get(key), dict):
            _with(raw[key], value)
        else:
            raw[key] = value
    return raw


# ---------------------------------------------------------------------------
# The packaged file
# ---------------------------------------------------------------------------


def test_packaged_file_ships_in_the_wheel():
    assert _packaged_raw()["providers"]
    package_data = tomllib.loads((_REPO / "pyproject.toml").read_text())["tool"][
        "setuptools"
    ]["package-data"]["faultmaven.config"]
    assert PACKAGED_SPEC in package_data


def test_packaged_providers_are_the_known_providers():
    names = set(load_model_spec().providers)
    assert names == set(PROVIDER_SCHEMA)
    assert names == {p.value for p in LLMProvider} - {LLMProvider.NOT_SET.value}


def test_every_closed_catalogue_offers_its_default_and_prices_its_models():
    """The picker never offers a model whose spend reports as $0, and never
    pre-selects one absent from its own list."""
    spec = load_model_spec()
    tables = spec.rates_on(date.today())
    for name, provider in spec.providers.items():
        if provider.open_catalogue:
            continue
        assert provider.models, name
        assert provider.default_model in provider.models, name
        for model in provider.models:
            assert rates_in(tables[name], model) is not None, (name, model)


def test_every_default_is_priced():
    """A deployment that changed nothing reports its spend, open catalogues
    included."""
    spec = load_model_spec()
    tables = spec.rates_on(date.today())
    for name, provider in spec.providers.items():
        if provider.default_model:
            assert rates_in(tables[name], provider.default_model) is not None, name


def test_open_catalogues_are_the_three_that_cannot_be_enumerated():
    spec = load_model_spec()
    assert {n for n, p in spec.providers.items() if p.open_catalogue} == {
        "azure",
        "openrouter",
        "local",
    }
    assert spec.providers["local"].default_model is None


def test_the_rules_provider_table_names_each_spec_default():
    """The agent rules show each default beside the provider's notes; the
    file owns it, so a changed default fails here until the row follows."""
    rules = (_REPO / ".claude/rules/llm-providers.md").read_text()
    rows = [line.split("|") for line in rules.splitlines() if line.startswith("| ")]
    header = [cell.strip() for cell in rows[0]]
    column = header.index("Default model")
    for name, provider in load_model_spec().providers.items():
        if provider.default_model is None:
            continue
        key = PROVIDER_SCHEMA[name]["api_key_var"]
        row = [r for r in rows if f"`{key}`" in r[2]]
        assert len(row) == 1, name
        assert provider.default_model in row[0][column], (name, row[0][column])


def test_an_inheriting_provider_own_rows_apply_over_the_inherited():
    raw = _with(
        _packaged_raw(),
        {"prices": {"openrouter": {"claude-opus-5-5": {"input": 9.0}}}},
    )
    spec = llm_model_spec._spec_from_raw(raw, "spec.toml")
    table = spec.rates_on(date.today())["openrouter"]
    assert table["claude-opus-5-5"] == TokenRates(input=9.0)
    assert table["claude-sonnet-4-6"] == spec.prices["anthropic"]["claude-sonnet-4-6"]


# ---------------------------------------------------------------------------
# Strict reading: each change below to the packaged table is refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change, reason",
    [
        ("[prices.mistral.'m']\ninput = 1.0\n", "unknown provider(s) mistral"),
        ("[providers.openai]\ncolour = 'blue'\n", "unknown field(s) colour"),
        ("[models]\nx = 1\n", "unknown field(s) models"),
        ("[prices.openai.'gpt-9']\nprice = 1.0\n", "unknown field(s) price"),
        (
            "[context_windows.'gpt-9']\ncontext_window = 9\nwidth = 1\n",
            "unknown field(s) width",
        ),
        # The bare-key trap: unquoted, this is the key "gpt-5" holding "6-luna".
        (
            "[prices.openai]\ngpt-5.6-luna = { input = 1.0 }\n",
            "unknown field(s) 6-luna",
        ),
        ("[prices.openai.'GPT-9']\ninput = 1.0\n", "lower-case"),
        ("[prices.openai.'gpt-9']\ninput = true\n", "must be a number"),
        ("[prices.openai.'gpt-9']\ninput = -1.0\n", "at least 0"),
        ("[prices.openai.'gpt-9']\ninput = nan\n", "at least 0"),
        (
            "[price_changes.openai.'gpt-6-luna'.'2027-1-1']\ninput = 1.0\n",
            "YYYY-MM-DD",
        ),
        (
            "[context_windows.'gpt-9']\ncontext_window = 9000\n"
            "response_reserve = 9000\n",
            "below",
        ),
        ("[context_windows.'gpt-9']\ncontext_window = 1.5\n", "whole number"),
        ("[providers.openai]\nopen_catalogue = 'yes'\n", "true or false"),
        ("[providers.openai]\nmodels = 'gpt-9'\n", "list of non-empty strings"),
        ("[price_inherits]\nazure = 'mistral'\n", "another provider"),
        ("[price_inherits]\nazure = 'openrouter'\n", "another provider"),
        (
            "[providers.openai]\ndefault_model = 'gpt-9'\n",
            "default must be in its models",
        ),
        (
            "[providers.anthropic]\ncontext_window_fallback = 'nope'\n",
            "names no context_windows key",
        ),
    ],
)
def test_a_bad_table_is_refused(change, reason):
    raw = _with(copy.deepcopy(_packaged_raw()), tomllib.loads(change))
    with pytest.raises(ModelSpecError, match=re.escape(reason)) as refused:
        llm_model_spec._spec_from_raw(raw, "spec.toml")
    assert str(refused.value).startswith("spec.toml: ")


def test_a_listed_model_with_no_price_is_refused():
    """The picker never offers a model whose spend reads $0."""
    raw = _with(
        copy.deepcopy(_packaged_raw()),
        {"providers": {"openai": {"models": ["gpt-6-luna", "gpt-9"]}}},
    )
    spec = llm_model_spec._spec_from_raw(raw, "spec.toml")
    reason = "spec.toml: providers.openai.models: no price for gpt-9"
    with pytest.raises(ModelSpecError, match=re.escape(reason)):
        pricing.refuse_unpriced_listed_models(spec)
    pricing.refuse_unpriced_listed_models(load_model_spec())


def test_text_that_is_not_toml_is_refused():
    with pytest.raises(ModelSpecError, match="spec.toml: not valid TOML"):
        llm_model_spec._parse("not = [toml\n", "spec.toml")


# ---------------------------------------------------------------------------
# Settings: defaults come from the spec
# ---------------------------------------------------------------------------


def _settings(monkeypatch, **env):
    names = [f.upper() for f in LLMSettings.model_fields if f.endswith("_model")]
    for name in names + ["LOCAL_LLM_MODEL"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return LLMSettings()


def test_unset_and_blank_models_take_the_spec_default(monkeypatch):
    spec = load_model_spec()
    settings = _settings(monkeypatch, GEMINI_MODEL="", OPENAI_MODEL="gpt-5.4-mini")
    assert settings.gemini_model == spec.providers["gemini"].default_model
    assert settings.anthropic_model == spec.providers["anthropic"].default_model
    assert settings.openai_model == "gpt-5.4-mini"
    assert settings.local_model is None
    # Filled from the file, not set by the operator.
    assert "anthropic_model" not in settings.model_fields_set
    assert "openai_model" in settings.model_fields_set


def test_a_spec_that_cannot_be_used_refuses_the_settings(monkeypatch):
    """Refused as itself, never wrapped into an error echoing the input."""

    def refused():
        raise ModelSpecError("spec.toml: prices: unknown provider(s) mistral")

    monkeypatch.setattr(llm_model_spec, "load_model_spec", refused)
    planted = "-".join(["sk", "planted", str(3435)])  # not in this source text
    with pytest.raises(ModelSpecError, match="unknown provider") as raised:
        _settings(monkeypatch, OPENAI_API_KEY=planted)
    assert planted not in "".join(traceback.format_exception(raised.value))


def test_registry_runs_the_spec_default_behind_an_empty_model(monkeypatch):
    """A dashboard override can store an empty model after validation."""
    from faultmaven.infrastructure.llm.providers.registry import ProviderRegistry

    settings = _settings(monkeypatch, OPENAI_API_KEY="sk-test")

    class _Settings:
        llm = settings

    object.__setattr__(settings, "openai_model", "")
    registry = ProviderRegistry(settings=_Settings)
    config = registry._create_provider_config("openai", PROVIDER_SCHEMA["openai"])
    assert config.default_model == load_model_spec().providers["openai"].default_model


# ---------------------------------------------------------------------------
# The environment still wins over the file
# ---------------------------------------------------------------------------


def test_pricing_env_map_wins_over_the_file(monkeypatch):
    monkeypatch.setenv(
        "LLM_PRICING_OVERRIDES", '{"openai": {"gpt-4o": {"input": 7.0}}}'
    )
    pricing.reload_rates()
    try:
        assert pricing.lookup_rates("openai", "gpt-4o") == TokenRates(input=7.0)
        assert pricing.lookup_rates("openai", "gpt-4o-mini").input == 0.15
    finally:
        monkeypatch.delenv("LLM_PRICING_OVERRIDES")
        pricing.reload_rates()


def test_window_env_map_wins_over_the_file(monkeypatch):
    from faultmaven.utils import model_context

    monkeypatch.setattr(model_context, "_configured_target", lambda: 32_000)
    monkeypatch.setattr(model_context, "_get_overrides", lambda: {})
    budget = model_context.resolve_model_budget("openai", "gpt-4o")
    assert budget.context_window == 128_000
    monkeypatch.setattr(
        model_context, "_get_overrides", lambda: {"gpt-4o": ModelWindow(20_000, 2_000)}
    )
    budget = model_context.resolve_model_budget("openai", "gpt-4o")
    assert (budget.context_window, budget.prompt_target) == (20_000, 18_000)
