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

This module has no third-party dependencies on purpose (no prometheus, no
settings import; its one project import, ``claude_model_id``, is stdlib-only) so it stays trivially unit-testable and safe to import from the
hot path.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import date

from faultmaven.infrastructure.llm.claude_model_id import parse_claude_model_id
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

# Env var carrying a JSON object of rate overrides, shaped like DEFAULT_RATES:
#   {"anthropic": {"claude-sonnet-4-6": {"input": 3.0, "output": 15.0,
#                                        "cache_read": 0.3, "cache_write": 3.75}}}
# Any subset is allowed; provided providers/models are merged over the defaults.
_OVERRIDES_ENV = "LLM_PRICING_OVERRIDES"


@dataclass(frozen=True)
class TokenRates:
    """USD per 1,000,000 tokens, per bucket. All buckets disjoint."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0


# Claude rates per 1M tokens, from Anthropic's pricing page (read 2026-11-17):
# (input, output, cache read, 5-minute cache write). Cache write is 1.25x
# input; cache read is 0.1x input up to the 5.0 generation and lower after it
# (0.05x on Opus 5.5 / Sonnet 5.5, 0.025x on Fable / Mythos 5.1 and 5.2).
#
# Keyed by VERSION, not by substring: lookup_rates parses a Claude id with the
# grammar the Anthropic adapter uses (claude_model_id) and reads exactly the
# key "claude-<family>-<major>[-<minor>]". A dated snapshot, a provider prefix
# ("anthropic/") and OpenRouter's dotted minor ("claude-opus-5.5") resolve to
# their own version, and a version with no row reads as UNPRICED. Substring
# matching priced claude-opus-5-5 at claude-opus-5's rate and every dated
# claude-fable-5 id at claude-fable-5-2's, both with priced=True (#1359, #2881).
_CLAUDE_RATES: dict[str, TokenRates] = {
    # Opus 4 and 4.1 were $15 / $75; Opus repriced to $5 / $25 at 4.5.
    "claude-opus-4": TokenRates(15.0, 75.0, 1.50, 18.75),
    "claude-opus-4-1": TokenRates(15.0, 75.0, 1.50, 18.75),
    "claude-opus-4-5": TokenRates(5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-6": TokenRates(5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-7": TokenRates(5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-8": TokenRates(5.0, 25.0, 0.50, 6.25),
    "claude-opus-5": TokenRates(5.0, 25.0, 0.50, 6.25),
    "claude-opus-5-5": TokenRates(4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-4-5": TokenRates(3.0, 15.0, 0.30, 3.75),
    "claude-sonnet-4-6": TokenRates(3.0, 15.0, 0.30, 3.75),
    "claude-sonnet-5": TokenRates(2.0, 10.0, 0.20, 2.50),
    "claude-sonnet-5-5": TokenRates(2.0, 10.0, 0.10, 2.50),
    "claude-haiku-4-5": TokenRates(1.0, 5.0, 0.10, 1.25),
    # Haiku 5.5 bills by prompt size. This is the tier for prompts of 100K
    # tokens or fewer; above 100K every bucket is 5x. Investigation prompts
    # target 36K (PROMPT_TARGET_TOKENS), but a tool-loop call at its soft cap
    # (target + observation allowance + tools) is about 66K estimated tokens,
    # roughly 105K as Claude counts them: over the tier line. A deployment that
    # runs investigations on Haiku 5.5 should override via LLM_PRICING_OVERRIDES.
    "claude-haiku-5-5": TokenRates(0.10, 0.50, 0.01, 0.125),
    "claude-fable-5": TokenRates(10.0, 50.0, 1.0, 12.50),
    "claude-fable-5-1": TokenRates(10.0, 50.0, 0.25, 12.50),
    "claude-fable-5-2": TokenRates(8.0, 40.0, 0.20, 10.0),
    "claude-mythos-5": TokenRates(10.0, 50.0, 1.0, 12.50),
    "claude-mythos-5-1": TokenRates(10.0, 50.0, 0.25, 12.50),
    "claude-mythos-5-2": TokenRates(8.0, 40.0, 0.20, 10.0),
}

# Best-effort published rates for the models FaultMaven ships with (see
# .claude/rules/llm-providers.md "Supported LLM Providers"). Keys other than
# Claude's are lowercased and matched by substring, so a key also matches a
# provider-prefixed or dated model id.
# OpenAI-family cached input is 0.1x input on the gpt-5/gpt-6 rows (0.25-0.5x
# on gpt-4.x); a cache-write rate is set only where one is published.
#
# A key that names no version is a TRAP, because the failure it produces is
# the invisible one: it keeps matching the next generation and bills it at the
# old rate, staying priced=True and so never reaching the unpriced counter.
# Prefer a versioned key and let an unknown generation read as unpriced.
# Known version-blind keys REMAINING after #1359, deliberately left because
# nothing in PROVIDER_SCHEMA offers a model that would be mis-keyed by them
# today: fireworks "deepseek" (a genuine catch-all beside the specific
# deepseek-v3/v4-flash rows) and cohere "command-r-plus"/"command-r" (which
# would capture a future dated or re-priced Command R). Price them
# specifically the moment either provider ships a generation at a new rate.
DEFAULT_RATES: dict[str, dict[str, TokenRates]] = {
    "anthropic": dict(_CLAUDE_RATES),
    "openai": {
        # gpt-5.6-luna, the previous luna generation. SHORT-CONTEXT
        # rates ($0.20 in / $1.20 out / $0.02 cache read / $0.25 cache write
        # per 1M). OpenAI bills a LONG-CONTEXT tier (2x in / 1.5x out) on
        # requests whose input exceeds 272K tokens; the flat rate here is the
        # short tier because PROMPT_TARGET_TOKENS defaults to 36K — an order of
        # magnitude below the threshold even after the tool loop accumulates.
        # A deployment that raises the budget near 272K should override via
        # LLM_PRICING_OVERRIDES rather than trust this row.
        "gpt-5.6-luna": TokenRates(0.20, 1.20, 0.02, 0.25),
        # gpt-6-luna, FaultMaven's default OpenAI and Azure model: $0.10 in /
        # $0.50 out / $0.01 cache read / $0.125 cache write (1.25x input, as
        # gpt-5.6-luna's write is) per 1M, short tier. Long tier (input over 272K): $0.20 in
        # / $0.75 out. Rates as of 2026-11-15 from price trackers that agree
        # with each other and with Microsoft's Foundry announcement on the
        # long tier; override via LLM_PRICING_OVERRIDES if the price list
        # differs. The OpenAI adapter reads cache writes from
        # prompt_tokens_details.cache_write_tokens.
        "gpt-6-luna": TokenRates(0.10, 0.50, 0.01, 0.125),
        # gpt-5.4-mini stays a supported non-default (reasoning; #644).
        # Corrected 2026-08-26 against developers.openai.com/api/docs/pricing:
        # the entry read 0.15/0.60/0.075, which is gpt-4o-mini's row — a
        # copy-paste that under-reported this model 5x on input and 7.5x on
        # output. Real rates: $0.75 in / $4.50 out, cached input $0.075/1M.
        "gpt-5.4-mini": TokenRates(0.75, 4.50, 0.075, 0.0),
        # gpt-4.1-mini stays a supported non-default (non-reasoning) option.
        # Public rates: $0.40 input / $1.60 output per 1M, cached input $0.10/1M.
        "gpt-4.1-mini": TokenRates(0.40, 1.60, 0.10, 0.0),
        "gpt-4o-mini": TokenRates(0.15, 0.60, 0.075, 0.0),
        "gpt-4o": TokenRates(2.50, 10.0, 1.25, 0.0),
    },
    "gemini": {
        # Gemini output rates INCLUDE thinking tokens (the provider folds
        # thoughtsTokenCount into output_tokens), so uncapped thinking bills at
        # the full output rate — one more reason thinkingLevel stays at "low".
        #
        # gemini-3.7-flash: Google's INTRODUCTORY rate ($0.75 in / $3.75 out,
        # cache read $0.075), valid through 2026-12-31. The switch to standard
        # pricing on 2027-01-01 is MECHANIZED in _SCHEDULED_RATE_CHANGES below
        # — resolved against today's date at load, so a process started in
        # 2027 prices correctly without a code change. (A process running
        # across the boundary keeps the load-time rate until restart or
        # reload_rates().)
        "gemini-3.7-flash": TokenRates(0.75, 3.75, 0.075, 0.0),
        # gemini-3.8-flash (GA 2026-09-02): the same introductory rate and the
        # same 2027-01-01 switch, per Google's pricing page (read 2026-11-10).
        "gemini-3.8-flash": TokenRates(0.75, 3.75, 0.075, 0.0),
        "gemini-3.5-flash-lite": TokenRates(0.30, 2.50, 0.03, 0.0),
        "gemini-3.5-flash": TokenRates(1.50, 9.0, 0.15, 0.0),
        "gemini-3.1-flash-lite": TokenRates(0.25, 1.50, 0.025, 0.0),
        "gemini-1.5-flash": TokenRates(0.075, 0.30, 0.01875, 0.0),
        "gemini-1.5-pro": TokenRates(1.25, 5.0, 0.3125, 0.0),
    },
    "fireworks": {
        # Specific deepseek-v4-flash key beside the generic "deepseek"
        # fallback — the substring scan is LONGEST-match-wins (see
        # lookup_rates), so the specific key beats the generic one regardless
        # of dict order, including when an operator override appends keys
        # after all built-ins. Standard serverless tier
        # ($0.14 in / $0.28 out / $0.03 cached in per 1M; Priority is higher).
        "deepseek-v4-flash": TokenRates(0.14, 0.28, 0.03, 0.0),
        "deepseek-v3": TokenRates(0.90, 0.90, 0.0, 0.0),
        "deepseek": TokenRates(0.90, 0.90, 0.0, 0.0),
    },
    "groq": {
        "llama-3.3-70b": TokenRates(0.59, 0.79, 0.0, 0.0),
        "llama-3.1-8b": TokenRates(0.05, 0.08, 0.0, 0.0),
        # Groq's only STRICT structured-output models, and therefore the only
        # ones here fit to be CHAT_PROVIDER. Keys are the bare model names so
        # they also match the "openai/"-prefixed ids the picker and GROQ_MODEL
        # use — the same substring convention as the claude-* keys. Groq
        # bills cached input at half the input rate on these models and no
        # separate cache write.
        "gpt-oss-120b": TokenRates(0.15, 0.60, 0.075, 0.0),
        "gpt-oss-20b": TokenRates(0.075, 0.30, 0.0375, 0.0),
    },
    "cohere": {
        "command-r-plus": TokenRates(2.50, 10.0, 0.0, 0.0),
        "command-r": TokenRates(0.15, 0.60, 0.0, 0.0),
    },
    "huggingface": {
        # The router passes the serving provider's rate through, and which
        # provider serves a call is not fixed. So the row is the HIGHEST live
        # published rate for the model (ovhcloud; novita $0.135/$0.40),
        # read 2026-11-16 from the router's /v1/models listing: an upper bound
        # that never under-reports (#2111).
        "llama-3.3-70b-instruct": TokenRates(0.74, 0.74),
    },
    # OpenRouter passes Anthropic's rates through: a Claude model routed
    # through the gateway is the same model at the same published rate.
    "openrouter": dict(_CLAUDE_RATES),
    "azure": {
        # Keyed by the model a deployment is named after (the default
        # AZURE_MODEL). Mirrors the openai row: Azure's Global Standard
        # deployments bill OpenAI's list rate. Regional / Data Zone
        # deployments bill a premium, and a non-OpenAI Foundry model has no
        # row here (it reports unpriced) — set either via
        # LLM_PRICING_OVERRIDES. Keys match by substring, so a deployment
        # named "gpt-5.4-mini-1" takes the gpt-5.4-mini row and one named
        # "gpt-6-luna-1" the gpt-6-luna row.
        "gpt-5.6-luna": TokenRates(0.20, 1.20, 0.02, 0.25),
        "gpt-6-luna": TokenRates(0.10, 0.50, 0.01, 0.125),
        "gpt-5.4-mini": TokenRates(0.75, 4.50, 0.075, 0.0),
    },
}

# Rates with a KNOWN future change date, applied by _build_rates the moment
# ``date.today()`` reaches ``effective``. This keeps a published price change
# from depending on someone editing DEFAULT_RATES in the right month — the
# failure the module docstring calls out ("this table will drift"): the model
# stays priced=True, so the unpriced counter (the designed drift alarm) never
# fires for a stale-but-present entry. Entries are (provider, model,
# effective, rates); pure literals, stdlib date only.
_SCHEDULED_RATE_CHANGES: tuple = (
    # gemini-3.7-flash introductory pricing ends 2026-12-31; standard rate
    # from 2027-01-01 ($1.50 in / $7.50 out / $0.15 cache read per 1M).
    ("gemini", "gemini-3.7-flash", date(2027, 1, 1), TokenRates(1.50, 7.50, 0.15, 0.0)),
    # gemini-3.8-flash: the same introductory window and standard rate.
    ("gemini", "gemini-3.8-flash", date(2027, 1, 1), TokenRates(1.50, 7.50, 0.15, 0.0)),
)

# Providers with no per-token cost (self-hosted). These are KNOWN to be free, so
# they price to $0 with priced=True — distinct from an unknown model, which is
# unpriced=True so cost under-reporting stays visible. HuggingFace is not one:
# its router bills each call through the provider that serves it (#2111).
_ZERO_COST_PROVIDERS = frozenset({"local"})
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
    today = today or date.today()
    rates = {p: dict(models) for p, models in DEFAULT_RATES.items()}
    # Scheduled changes apply over the defaults, operator overrides over both
    # — an operator pin always wins, before and after a scheduled date.
    for provider, model, effective, new_rates in _SCHEDULED_RATE_CHANGES:
        if today >= effective:
            rates.setdefault(provider, {})[model] = new_rates
    for provider, models in _load_overrides().items():
        rates.setdefault(provider, {})
        rates[provider].update(models)
    return rates


# Resolved once at import; call reload_rates() in tests after mutating the env.
_RATES: dict[str, dict[str, TokenRates]] = _build_rates()


def reload_rates() -> None:
    """Re-read DEFAULT_RATES + LLM_PRICING_OVERRIDES. Primarily for tests."""
    global _RATES
    _RATES = _build_rates()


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
    if name in _ZERO_COST_PROVIDERS:
        return _ZERO_RATES
    table = _RATES.get(name)
    if not table:
        return None
    model_l = (model or "").lower()
    if model_l in table:
        return table[model_l]
    # A Claude id is priced by its parsed version, never by substring (see
    # _CLAUDE_RATES): an id that does not parse, or a version with no row,
    # reads as unpriced.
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


def rate_status(provider: str | None, model: str | None) -> str:
    """How the RUNNING price table prices ``(provider, model)`` now (#640 Q7).

    ``zero_cost`` for a declared-free provider, ``unpriced`` when no rate
    resolves, else ``priced``. A read-time fact: the stored ``unpriced_calls``
    say what was unpriced when each call was made.
    """
    if normalize_provider(provider) in _ZERO_COST_PROVIDERS:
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
