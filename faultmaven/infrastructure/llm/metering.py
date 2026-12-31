"""Central LLM spend metering.

Every billed provider API call funnels through :func:`record_provider_call`,
which is invoked once per real provider send (``dispatch.send_to_model``) at
the routing chokepoint (``registry.route_request``) — *including* fallback /
low-confidence attempts the caller ends up discarding. That is the whole point: the fallback multiplier is
the single most likely cause of a token-cost spike, and metering only the winning
response (as a naive router-level hook would) makes it invisible.

Responsibilities, all best-effort (a metering failure must never break a call):

* Emit fine-grained Prometheus counters: tokens by type, USD cost, per-call
  count by disposition, and an unpriced-call counter so cost under-reporting is
  visible rather than silent.
* Accumulate per-turn spend into the :class:`TurnTokenTracker` bound to the
  current async context (set by the investigation engine around a turn), which
  the turn flushes to the usage ledger when it ends.
* Hand a call that no live turn will flush — made outside any turn, or after
  its turn already flushed — to the usage ledger as a row of its own
  (:mod:`faultmaven.infrastructure.llm.usage_ledger`, #640), so every billed
  call is persisted exactly once.
* Emit a structured ``llm_call`` log line for per-call forensics.

Token buckets are DISJOINT (``input`` excludes cached prompt tokens; those live
in ``cache_read``) so summing them is correct and matches the cost computation.
Providers are responsible for normalizing to that shape.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from faultmaven.config.tenant_context import get_current_actor_user_id
from faultmaven.infrastructure.llm.pricing import estimate_cost_usd, normalize_provider
from faultmaven.infrastructure.llm.usage_ledger import (
    CallBucket,
    UsageAttribution,
    schedule_call_write,
)
from faultmaven.infrastructure.shims import (
    llm_call_tokens,
    llm_cost_usd,
    llm_investigation_call_tokens,
    llm_provider_calls,
    llm_unpriced_calls,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

# Bound by the investigation engine for the duration of a single turn, so every
# LLM call made while handling that turn (main generation, tool loop,
# case-evidence answers, classifier, and any fallback attempts) accrues to one tracker.
active_token_tracker: ContextVar[TurnTokenTracker | None] = ContextVar(
    "active_token_tracker", default=None
)


def _token_buckets(response: Any) -> Dict[str, int]:
    """A response's four disjoint token buckets, keyed by ``token_type`` label."""
    return {
        token_type: int(getattr(response, attr, 0) or 0)
        for token_type, attr in (
            ("input", "input_tokens"),
            ("output", "output_tokens"),
            ("cache_read", "cache_read_tokens"),
            ("cache_write", "cache_write_tokens"),
        )
    }


@dataclass
class TurnTokenTracker:
    """Accumulates true spend for one investigation turn.

    Buckets are disjoint, so ``total_tokens`` is a correct sum. ``cost_usd`` is
    accumulated from the same price table used by the Prometheus cost metric, so
    the per-turn log and the dashboards agree. ``total_calls`` counts every
    billed provider call in the turn — a call-amplification signal on its own.

    ``buckets`` splits the same calls by ``(provider, model, outcome)``: they
    become the turn's ``llm_usage_daily`` increments when the turn is flushed.
    ``actor_user_id`` and ``attribution`` are captured when the turn begins, in
    the context its calls run in; ``attribution_failed`` records that capturing
    them raised, so the flush counts the turn as ``attribution_error`` rather
    than ``no_tenant``. After the flush (``flushed``), a call that
    still reaches this tracker — a task the turn spawned and did not await —
    writes a row of its own instead (``record_provider_call``), so it is
    neither lost nor added to a total already written.

    ``add`` is NOT idempotent: every billed call must be fed exactly once. The
    metering architecture guarantees this — each provider call is metered at the
    single registry chokepoint, or (for a dedicated concrete DA provider that
    bypasses the registry) at that one direct call site — never both. We
    deliberately do not de-dupe by ``id(response)``: short-lived response objects
    can share an id after garbage collection, which would silently drop counts.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    total_calls: int = 0
    unpriced_calls: int = 0
    low_confidence_calls: int = 0
    buckets: Dict[Tuple[str, str, str], CallBucket] = field(default_factory=dict)
    actor_user_id: str = ""
    attribution: Optional[UsageAttribution] = None
    attribution_failed: bool = False
    flushed: bool = False

    def add(
        self,
        response: Any,
        *,
        provider: str,
        model: str,
        outcome: str,
        cost_usd: float,
        priced: bool,
    ) -> None:
        if response is None:
            return
        tokens = _token_buckets(response)
        input_tokens = tokens["input"]
        output_tokens = tokens["output"]
        cache_read = tokens["cache_read"]
        cache_write = tokens["cache_write"]
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_read_tokens += cache_read
        self.cache_write_tokens += cache_write
        self.cost_usd += cost_usd
        self.total_calls += 1
        if not priced:
            self.unpriced_calls += 1
        if outcome == "low_confidence":
            self.low_confidence_calls += 1
        key = (provider, model, outcome)
        bucket = self.buckets.get(key)
        if bucket is None:
            bucket = self.buckets[key] = CallBucket(provider, model, outcome)
        bucket.add(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost_usd=cost_usd,
            priced=priced,
        )

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    @property
    def spend_weighted_tokens(self) -> int:
        """Cost-equivalent token count: cache-read tokens are real bytes in the
        window but billed at a fraction (~0.1x Anthropic, ~0.5x OpenAI), so they
        are down-weighted for the per-turn SPEND guards (per-CALL size is enforced
        separately). A conservative 0.25 weight so the ceiling tracks cost, not
        raw byte count — otherwise a cheap, heavily-cached tool loop would trip a
        cost-motivated abort. cache_write (~1.25x) is counted in full.
        """
        return int(
            self.input_tokens
            + self.output_tokens
            + self.cache_write_tokens
            + 0.25 * self.cache_read_tokens
        )


def record_provider_call(
    provider: str,
    model: str,
    response: Any,
    latency_ms: float,
    *,
    outcome: str = "kept",
) -> None:
    """Meter one real, billed provider API call. Best-effort; never raises.

    Args:
        provider: Provider name (e.g. "anthropic"). Bounded label.
        model: Model id actually used. Bounded-ish label.
        response: The ``LLMResponse`` the provider's send returned.
        latency_ms: Wall-clock latency of the call.
        outcome: "kept" (returned to caller) or "low_confidence" (billed then
            discarded by the fallback chain — pure waste worth alerting on).
    """
    try:
        provider = provider or "unknown"
        model = model or getattr(response, "model", None) or "unknown"

        tokens = _token_buckets(response)
        input_tokens = tokens["input"]
        output_tokens = tokens["output"]
        cache_read = tokens["cache_read"]
        cache_write = tokens["cache_write"]

        cost_usd, priced = estimate_cost_usd(
            provider,
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )

        # Prometheus — bounded labels only (never case_id/user_id/etc.).
        llm_provider_calls.labels(provider=provider, model=model, outcome=outcome).inc()
        for token_type, amount in tokens.items():
            if amount:
                llm_call_tokens.labels(
                    provider=provider, model=model, token_type=token_type
                ).inc(amount)
        if priced:
            if cost_usd:
                llm_cost_usd.labels(provider=provider, model=model).inc(cost_usd)
        else:
            llm_unpriced_calls.labels(provider=provider, model=model).inc()

        # Persistence (#640). Inside a live turn the call accrues to the turn's
        # tracker, which the turn flushes once. Anything else — no turn, or a
        # turn that has already flushed — is written as a row of its own, so
        # no billed call is lost and none is counted twice. A ``None`` response
        # is persisted by neither arm: there is no call to record, which is
        # also what ``TurnTokenTracker.add`` concludes on its own.
        tracker = active_token_tracker.get()
        if response is not None:
            if tracker is not None and not tracker.flushed:
                tracker.add(
                    response,
                    provider=provider,
                    model=model,
                    outcome=outcome,
                    cost_usd=cost_usd,
                    priced=priced,
                )
            else:
                call = CallBucket(provider, model, outcome)
                call.add(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    cost_usd=cost_usd,
                    priced=priced,
                )
                schedule_call_write(
                    call,
                    actor_user_id=(
                        tracker.actor_user_id
                        if tracker is not None
                        else get_current_actor_user_id() or ""
                    ),
                )

        # Per-call structured forensics. DEBUG, not INFO: this fires on every
        # billed call (dozens per turn once tool loops and fallback are counted),
        # so it would flood INFO logs. The per-turn turn_token_spend aggregate is
        # logged at INFO by the engine; enable DEBUG for per-call diagnosis.
        logger.debug(
            "llm_call",
            extra={
                "provider": provider,
                "model": model,
                "outcome": outcome,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
                # A PART of output_tokens, never added to it; None when the
                # provider reported no figure (#1800).
                "thinking_tokens": getattr(response, "thinking_tokens", None),
                "total_tokens": int(getattr(response, "tokens_used", 0) or 0),
                "prompt_cache_hit": bool(getattr(response, "prompt_cache_hit", False)),
                "estimated_cost_usd": round(cost_usd, 6),
                "cost_priced": priced,
                "latency_ms": round(latency_ms, 1),
            },
        )
    except Exception as exc:  # metering must never break a request
        logger.warning(
            "record_provider_call failed (non-fatal): %s",
            exception_log_name(exc),
            exc_info=True,
        )


def record_investigation_call(
    response: Any, *, path: str, position: str, model: str | None = None
) -> None:
    """Count the tokens of one response the investigation engine received.

    Best-effort; never raises. ``path`` is ``tool_loop`` or ``single_shot``;
    ``position`` is ``first`` (the turn's first tool-loop iteration and its
    re-issues, and every single-shot call) or ``later``. ``model`` is the model
    the call asked for, when it named one: the spend counters take the same
    ``model or response.model`` (:func:`record_provider_call`), so the two
    series join. A response-cache hit (``cached``) billed nothing and is
    skipped. Spend and persistence stay with :func:`record_provider_call`,
    which every billed attempt already reached.
    """
    try:
        if response is None or isinstance(response, str):
            return
        if getattr(response, "cached", False):
            return
        provider = normalize_provider(getattr(response, "provider", None)) or "unknown"
        model = model or getattr(response, "model", None) or "unknown"
        for token_type, amount in _token_buckets(response).items():
            if amount:
                llm_investigation_call_tokens.labels(
                    provider=provider,
                    model=model,
                    path=path,
                    position=position,
                    token_type=token_type,
                ).inc(amount)
    except Exception as exc:  # metering must never break a request
        logger.warning(
            "record_investigation_call failed (non-fatal): %s",
            exception_log_name(exc),
            exc_info=True,
        )
