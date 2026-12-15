"""LLM cost estimation.

Maps ``(provider, model)`` to per-token USD rates so token consumption can be
expressed in dollars — the unit an operator actually notices when a bill spikes.

**These rates are operator-maintainable ESTIMATES, not billing truth.** Provider
prices change and this table will drift. Two guarantees keep the drift honest:

1. Override any rate at runtime via the ``LLM_PRICING_OVERRIDES`` env var (JSON)
   without touching code — e.g. after a provider price change.
2. An unknown ``(provider, model)`` is reported as *unpriced* (cost ``0.0`` and
   ``priced=False``) rather than guessed. Callers surface unpriced calls on a
   separate counter, so dashboards UNDER-count visibly instead of lying.

Rates are quoted per 1M tokens and split into four disjoint buckets that match
:class:`~faultmaven.infrastructure.llm.providers.base.LLMResponse`:
``input`` (uncached prompt), ``output`` (completion), ``cache_read`` (prompt
tokens served from the provider's prompt cache, billed at a discount) and
``cache_write`` (tokens written to the provider's prompt cache, sometimes billed
at a premium). A model that doesn't do prompt caching simply has ``0`` for the
cache buckets.

The rates themselves are the model spec file's price tables
(``faultmaven/config/llm_model_spec.toml``, with an operator file merged over
it); this module holds the matching rules and the environment override. No
third-party dependencies, so it stays safe to import from the hot path.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date

from faultmaven.config.llm_model_spec import (
    ModelSpec,
    ModelSpecError,
    TokenRates,
    active_model_spec,
)
from faultmaven.infrastructure.llm.claude_model_id import parse_claude_model_id
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

# Env var carrying a JSON object of rate overrides, per provider and model key:
#   {"anthropic": {"claude-sonnet-4-6": {"input": 3.0, "output": 15.0,
#                                        "cache_read": 0.3, "cache_write": 3.75}}}
# Any subset is allowed; provided providers/models are merged over the defaults.
_OVERRIDES_ENV = "LLM_PRICING_OVERRIDES"

# A provider the spec declares zero_cost (self-hosted) prices to $0 with
# priced=True: known free, distinct from an unknown model, which is unpriced so
# cost under-reporting stays visible.
_ZERO_RATES = TokenRates()


def _load_overrides() -> dict[str, dict[str, TokenRates]]:
    raw = os.getenv(_OVERRIDES_ENV)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        logger.warning(
            "Ignoring invalid %s (not JSON): %s",
            _OVERRIDES_ENV,
            exception_log_name(exc),
        )
        return {}
    result: dict[str, dict[str, TokenRates]] = {}
    for provider, models in (parsed or {}).items():
        if not isinstance(models, dict):
            continue
        table: dict[str, TokenRates] = {}
        for model, rates in models.items():
            if not isinstance(rates, dict):
                continue
            table[str(model).lower()] = TokenRates(
                input=float(rates.get("input", 0.0)),
                output=float(rates.get("output", 0.0)),
                cache_read=float(rates.get("cache_read", 0.0)),
                cache_write=float(rates.get("cache_write", 0.0)),
            )
        result[str(provider).lower()] = table
    return result


def _build_rates(today: date | None = None) -> dict[str, dict[str, TokenRates]]:
    """The model spec's price tables on ``today``, with LLM_PRICING_OVERRIDES
    over them: an operator pin always wins, before and after a dated change."""
    rates = active_model_spec().rates_on(today or date.today())
    for provider, models in _load_overrides().items():
        rates.setdefault(provider, {})
        rates[provider].update(models)
    return rates


# Built on the first lookup, so dated changes resolve then, not at import, and
# again when the active spec changes: a lookup made before the settings that
# name an overlay are installed must not keep the packaged prices.
_RATES: dict[str, dict[str, TokenRates]] | None = None
_RATES_SPEC: ModelSpec | None = None


def _rates() -> dict[str, dict[str, TokenRates]]:
    global _RATES, _RATES_SPEC
    spec = active_model_spec()
    if _RATES is None or _RATES_SPEC is not spec:
        _RATES, _RATES_SPEC = _build_rates(), spec
    return _RATES


def reload_rates() -> None:
    """Re-read the spec's prices + LLM_PRICING_OVERRIDES. Primarily for tests."""
    global _RATES
    _RATES = None


def normalize_provider(provider: str | None) -> str:
    """The bare, lowercase provider name a price row and a metric label use.

    The registry tags a kept low-confidence response's provider as e.g.
    "anthropic (low-confidence)"; this returns "anthropic".
    """
    name = (provider or "").lower().strip()
    return name.split(" ", 1)[0]


def lookup_rates(provider: str | None, model: str | None) -> TokenRates | None:
    """Return rates for (provider, model), or None if unpriced."""
    name = normalize_provider(provider)
    if name in active_model_spec().zero_cost_providers():
        return _ZERO_RATES
    return rates_in(_rates().get(name) or {}, model)


def rates_in(table: dict[str, TokenRates], model: str | None) -> TokenRates | None:
    """The row of one provider's price ``table`` that prices ``model``."""
    if not table:
        return None
    model_l = (model or "").lower()
    if model_l in table:
        return table[model_l]
    # A Claude id is priced by its parsed version, never by substring (the
    # spec file's Claude rows): an id that does not parse, or a version with
    # no row, reads as unpriced. Substring matching priced claude-opus-5-5 at
    # claude-opus-5's rate and every dated claude-fable-5 id at
    # claude-fable-5-2's, both with priced=True (#1359, #2881).
    claude_at = model_l.find("claude-")
    if claude_at != -1:
        parsed = parse_claude_model_id(model_l[claude_at:])
        if parsed is None:
            return None
        family, major, minor = parsed
        suffix = "" if minor is None else f"-{minor}"
        return table.get(f"claude-{family}-{major}{suffix}")
    # Substring match handles provider-prefixed or dated model ids. LONGEST
    # matching key wins, so a specific key ("gemini-3.5-flash-lite",
    # "deepseek-v4-flash") beats the shorter key it contains
    # ("gemini-3.5-flash", "deepseek") regardless of dict order — which no
    # ordering discipline could guarantee anyway: LLM_PRICING_OVERRIDES merges
    # via dict.update, appending operator keys after every built-in.
    best_key = None
    best_rates = None
    for key, rates in table.items():
        if key and key in model_l and (best_key is None or len(key) > len(best_key)):
            best_key = key
            best_rates = rates
    return best_rates


def refuse_unpriced_listed_models(spec: ModelSpec) -> None:
    """A closed catalogue lists only models ``spec`` prices, so the picker
    never offers one whose spend reads $0. Raises :class:`ModelSpecError`."""
    tables = spec.rates_on(date.today())
    for name, provider in spec.providers.items():
        if provider.open_catalogue:
            continue
        table = tables.get(name, {})
        unpriced = [m for m in provider.models if rates_in(table, m) is None]
        if unpriced:
            raise ModelSpecError(
                f"{spec.source}: providers.{name}.models: "
                f"no price for {', '.join(unpriced)}"
            )


def rate_status(provider: str | None, model: str | None) -> str:
    """How the RUNNING price table prices ``(provider, model)`` now (#640 Q7).

    ``zero_cost`` for a declared-free provider, ``unpriced`` when no rate
    resolves, else ``priced``. A read-time fact: the stored ``unpriced_calls``
    say what was unpriced when each call was made.
    """
    if normalize_provider(provider) in active_model_spec().zero_cost_providers():
        return "zero_cost"
    return "unpriced" if lookup_rates(provider, model) is None else "priced"


def estimate_cost_usd(
    provider: str | None,
    model: str | None,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> tuple[float, bool]:
    """Estimate USD cost for one call from its disjoint token buckets.

    Returns ``(cost_usd, priced)``. When the model is not in the table,
    returns ``(0.0, False)`` so callers can count the call as *unpriced* rather
    than silently treating it as free.
    """
    rates = lookup_rates(provider, model)
    if rates is None:
        return 0.0, False
    # A row with no published write rate bills a reported write as the
    # ordinary input it is (no premium), never as free: a provider that
    # reports writes for such a model (OpenRouter, an older OpenAI model)
    # must not under-count while still reading as priced.
    write_rate = rates.cache_write or rates.input
    cost = (
        input_tokens * rates.input
        + output_tokens * rates.output
        + cache_read_tokens * rates.cache_read
        + cache_write_tokens * write_rate
    ) / 1_000_000.0
    return cost, True
