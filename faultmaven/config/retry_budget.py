"""Are this deployment's two LLM retry ladders able to finish inside one turn?

A configuration-coherence report, sibling to the startup gates in
``investigation_capability`` — same question shape ("can the engine actually do
what this configuration asks of it"), different axis.

Two independently-configured timeouts decide the answer, and nothing else in the
codebase relates them (#1292):

* ``LLMSettings.request_timeout`` / ``LLM_PROVIDER_TIMEOUT_OVERRIDES`` — what one
  attempt against a hung provider costs (a routed attempt walks the chain).
* ``AgentSettings.agent_request_timeout`` / ``AGENT_PROVIDER_TIMEOUT_OVERRIDES``
  — the turn-wide ``asyncio.wait_for`` ceiling that cancels whatever is running.

The running ladder no longer BREAKS on an incoherent pair — it budgets against
the deadline and stops early with a classified error rather than being cancelled
mid-attempt (``core/investigation/turn_budget``) — so this is a **report, not a
boot gate**. What it tells an operator is how many provider attempts their two
numbers actually buy, which is not derivable from either one alone and which no
other signal in the system states.

Lives in the config layer, not beside the endpoint that serves it, because the
answer is composed from three things the API layer has no business knowing: the
engine's retry configuration, the router's circuit-breaker threshold, and the
two timeout maps. Composition of core and infrastructure belongs below the
route that reports it — the same reason ``investigation_capability`` sits here
rather than in ``main``. (``tests/unit/architecture/test_architecture_boundaries``
enforces that direction for ``faultmaven/api``; ``lint-imports`` does not, so
the test is the one that catches a regression.)

The imports are function-local for the reason ``llm_config_overrides`` does the
same: nothing here is needed to load settings, so keeping them out of module
scope leaves the config package importable without dragging in the LLM stack.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from faultmaven.core.investigation.llm_error_handler import RetryConfig
    from faultmaven.core.investigation.turn_budget import LadderPlan


@dataclass(frozen=True)
class RetryLadderBudget:
    """Both ladders the engine runs, each modelled against one turn (#1294):
    a hung or 504-answering provider's (``2T + 2`` shipped), and a non-504
    5xx's priced at the full ``T`` per attempt (``3T + 14``, which bounds every
    ladder the breaker cuts, a mix of counted failures included). A ladder with
    a throttle 429 (#2793) or a caller remedy (#2858) in it is not cut by the
    breaker at three and can pay one more attempt; ``with_retry``'s turn-budget
    refusal stops that attempt when it would not fit, so the turn is never
    overrun."""

    deadline_shaped: "LadderPlan"
    status_shaped: "LadderPlan"

    @property
    def fits(self) -> bool:
        return self.deadline_shaped.fits and self.status_shaped.fits


def model_retry_ladders(
    *,
    agent_timeout: float,
    attempt_seconds: float,
    config: Optional["RetryConfig"] = None,
) -> RetryLadderBudget:
    """Both ladders for one turn ceiling and one per-attempt ``T``.

    Every count comes from ``RetryConfig``, the object the running ladder
    reads, so the report and the runtime cannot disagree about a ladder's
    length. The breaker threshold is composed in rather than assumed: attempts
    that reach a provider on a ladder the breaker cuts are
    ``min(retries + 1, circuit_breaker_threshold)``,
    so the status-shaped ladder pays 3 attempts and all three backoffs
    (``3T + 14``), while the deadline-shaped one stops at its own cap, under the
    breaker (``2T + 2``). That prices the failures the breaker counts. A ladder
    with a throttle 429 (#2793) or a caller remedy (#2858) in it is not cut by
    the breaker at three and can pay one more attempt, which ``with_retry``'s
    turn-budget refusal stops when it would not fit, so the turn is never
    overrun.
    """
    from faultmaven.core.investigation.llm_error_handler import (
        LLMErrorHandler,
        RetryConfig,
    )
    from faultmaven.core.investigation.turn_budget import worst_case_ladder_plan
    from faultmaven.infrastructure.llm.router import LLM_CIRCUIT_BREAKER_THRESHOLD

    config = config or RetryConfig()
    # One handler, not one per backoff: ``calculate_delay`` is a pure function
    # of the config, and the instance exists only to reach it.
    schedule = LLMErrorHandler(config)

    def plan(retries: int) -> "LadderPlan":
        return worst_case_ladder_plan(
            agent_timeout=agent_timeout,
            attempt_seconds=attempt_seconds,
            paid_attempts=min(retries + 1, LLM_CIRCUIT_BREAKER_THRESHOLD),
            backoffs=[schedule.calculate_delay(n) for n in range(retries)],
        )

    return RetryLadderBudget(
        deadline_shaped=plan(min(config.max_deadline_retries, config.max_retries)),
        status_shaped=plan(config.max_retries),
    )


def routed_attempt_seconds(settings) -> float:
    """What one ladder attempt costs when every provider it reaches hangs (#2983).

    Each attempt of a routed walk runs on its own provider's ``T``. Under
    ``STRICT_PROVIDER_MODE`` the walk is CHAT's provider alone, so its ``T``;
    otherwise the walk tries the whole chain (``registry.fallback_chain`` over
    the providers *settings* configures, read from it alone, so the report
    builds no registry), so the sum of their ``T``. A
    ``STRUCTURED_OUTPUT_PROVIDER`` pin routes the ladder's schema-bound calls to
    that one provider, so the price is the larger of the two. A provider that
    fails fast costs a fraction of this.
    """
    from faultmaven.config.role_routing import provider_models, resolve_role
    from faultmaven.config.settings import unset_llm_variables
    from faultmaven.infrastructure.llm.provider_timeout import provider_timeout
    from faultmaven.infrastructure.llm.providers.registry import (
        PROVIDER_SCHEMA,
        fallback_chain,
        required_env_vars,
    )
    from faultmaven.infrastructure.llm.router import resolve_chat_provider_name

    chat = resolve_chat_provider_name(settings)
    chain = [chat]
    if not settings.llm.strict_provider_mode:
        configured = [
            name
            for name in PROVIDER_SCHEMA
            if not unset_llm_variables(settings.llm, required_env_vars(name))
            and provider_models(settings.llm, name)
        ]
        chain = fallback_chain(chat, configured, strict=False) or chain
    seconds = sum(provider_timeout(name, settings) for name in chain)
    structured = resolve_role(settings.llm, "structured_output")
    if structured.pinned:
        seconds = max(seconds, provider_timeout(structured.provider, settings))
    return seconds


def describe_retry_ladder_budget(settings) -> RetryLadderBudget:
    """Model both retry ladders for *settings*: its turn ceiling, and one
    attempt priced as the routed walk spends it (``routed_attempt_seconds``)."""
    from faultmaven.config.turn_ceiling import resolve_turn_ceiling

    return model_retry_ladders(
        agent_timeout=resolve_turn_ceiling(settings).ceiling_seconds,
        attempt_seconds=routed_attempt_seconds(settings),
    )
