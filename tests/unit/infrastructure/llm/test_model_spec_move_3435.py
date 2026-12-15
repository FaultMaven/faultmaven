"""The model spec file answers every price and window question as the code
tables it replaced did (#3435).

``fixtures/model_spec_move_snapshot_3435.json`` was generated from main
33fed8563, before the move, with no ``LLM_PRICING_OVERRIDES`` or
``MODEL_CONTEXT_WINDOWS`` and the default 32K target, by this script::

    DATES = ("2026-12-31", "2027-01-01")
    EXTRA = ["", "my-deployment", "gpt-6-luna-1", "gpt-5.4-mini-1",
             "anthropic/claude-opus-5.5", "anthropic/claude-sonnet-4.6",
             "claude-fable-5-3", "claude-bogus", "claude-3-5-sonnet-20241022",
             "accounts/fireworks/models/deepseek-r1",
             "meta-llama/Llama-3.3-70B-Instruct", "llama3.2", "mistral-large",
             "command-light", "o3-mini", "models/gemini-3.8-flash"]
    PROVIDERS = sorted(set(pricing.DEFAULT_RATES)
                       | {"local", "unknown", "", "anthropic (low-confidence)"})
    forms = lambda key: [key, f"vendor/{key}", f"{key}-20260101", key.upper()]
    keys = every price key of every provider
    ids = every form of every key, plus EXTRA
    for each date d: tables[d] = pricing._build_rates(d), whole;
        lookups[d] = lookup_rates(p, m) for p in PROVIDERS, m in ids, non-None only
    windows = model_context._REGISTRY and _PROVIDER_FALLBACK_KEY, whole
    budgets = resolve_model_budget(p, m).matched_key for every provider
        (PROVIDERS and the fallback keys) and every form of every window key
        plus EXTRA, known windows only (an unknown one was asserted to trust
        the 32K target)

The one key removed by the move: the unreachable ``"google"`` window
fallback. No provider is named ``google``, so it now resolves as an unknown
provider does.
"""

from __future__ import annotations

import json
from dataclasses import astuple
from datetime import date
from pathlib import Path
from unittest import mock

import pytest

from faultmaven.config.llm_model_spec import load_model_spec
from faultmaven.infrastructure.llm import pricing
from faultmaven.utils import model_context

_SNAPSHOT = json.loads(
    (
        Path(__file__).parent / "fixtures" / "model_spec_move_snapshot_3435.json"
    ).read_text()
)
_DATES = ("2026-12-31", "2027-01-01")


def _row(rates):
    return None if rates is None else list(astuple(rates))


@pytest.fixture
def packaged_spec(monkeypatch):
    """The packaged spec, with no environment override."""
    monkeypatch.delenv("LLM_PRICING_OVERRIDES", raising=False)
    yield load_model_spec()
    pricing.reload_rates()


@pytest.mark.unit
@pytest.mark.parametrize("day", _DATES)
def test_price_tables_are_the_tables_they_replaced(packaged_spec, day):
    built = pricing._build_rates(date.fromisoformat(day))
    assert {
        provider: {key: _row(rates) for key, rates in table.items()}
        for provider, table in built.items()
    } == _SNAPSHOT["tables"][day]
    assert sorted(packaged_spec.zero_cost_providers()) == _SNAPSHOT["zero_cost"]


@pytest.mark.unit
@pytest.mark.parametrize("day", _DATES)
def test_every_price_lookup_answers_as_before(packaged_spec, day):
    pricing._RATES = pricing._build_rates(date.fromisoformat(day))
    pricing._RATES_SPEC = packaged_spec
    answers = {
        f"{provider}|{model}": _row(rates)
        for provider in _SNAPSHOT["providers"]
        for model in _SNAPSHOT["ids"]
        if (rates := pricing.lookup_rates(provider, model)) is not None
    }
    assert answers == _SNAPSHOT["lookups"][day]


@pytest.mark.unit
def test_window_table_is_the_table_it_replaced(packaged_spec):
    assert {
        key: list(astuple(window))
        for key, window in packaged_spec.context_windows.items()
    } == _SNAPSHOT["windows"]["registry"]
    fallbacks = {
        name: provider.context_window_fallback
        for name, provider in packaged_spec.providers.items()
        if provider.context_window_fallback
    }
    before = dict(_SNAPSHOT["windows"]["provider_fallback"])
    assert before.pop("google") == "gemini"
    assert fallbacks == before


@pytest.mark.unit
def test_every_window_budget_answers_as_before(packaged_spec):
    windows = packaged_spec.context_windows
    expected = {}
    for pair, key in _SNAPSHOT["budgets"].items():
        provider, model = pair.split("|", 1)
        if provider == "google":
            # The removed fallback: google answers as an unknown provider.
            key = _SNAPSHOT["budgets"].get(f"unknown|{model}")
        if key is not None:
            expected[pair] = key
    answers = {}
    with (
        mock.patch.object(model_context, "_get_overrides", return_value={}),
        mock.patch.object(model_context, "_configured_target", return_value=32_000),
    ):
        for provider in _SNAPSHOT["window_providers"]:
            for model in _SNAPSHOT["window_ids"]:
                budget = model_context.resolve_model_budget(provider, model)
                if not budget.window_known:
                    assert budget.prompt_target == 32_000
                    continue
                window = windows[budget.matched_key]
                assert (budget.context_window, budget.response_reserve) == astuple(
                    window
                )
                assert budget.prompt_target == min(32_000, budget.prompt_budget)
                answers[f"{provider}|{model}"] = budget.matched_key
    assert answers == expected
