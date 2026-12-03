"""Which roles run on a model that a thinking-off request may not reach (#3238).

A provider sends thinking off with the control measured for each model.
Anthropic's adapter holds one per measured model (``_THINKING_OFF_CONTROL``).
A model without one is sent no key, because an unmeasured control could 400
every call. Newer Claude models think when ``thinking`` is omitted, so on
those models a thinking-off request, which every tool-less call is, can still
think. claude-sonnet-5-5 did that until its cell was measured: thinking took
3643 of an 8000-token cap and cut the turn's answer. Nothing reported it.

This module answers the question per resolved role: the provider the role
runs on, and whether that provider says thinking off reaches the role's model
(``BaseLLMProvider.thinking_off_delivered``). The boot advisory logs it, and
``GET /admin/config/status`` reports it as ``llm_thinking_off_delivered``,
since a boot line rolls out of the logs long before anyone asks.

Pure and read-only. It never raises: a role it cannot judge is left out
(fail open on ignorance, as the enforcement advisory in
``investigation_capability`` does), and a probe that raises is logged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Tuple

from faultmaven.config.role_routing import resolve_role_routing
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UndeliveredThinkingOff:
    """One (provider, model) a thinking-off request may not reach, and the
    roles that run on it."""

    provider: str
    model: str
    roles: Tuple[str, ...]

    def describe(self) -> str:
        return f"{'/'.join(self.roles)} on {self.provider}/{self.model}"


def resolve_undelivered_thinking_off(
    llm: Any, registry: Any
) -> Tuple[UndeliveredThinkingOff, ...]:
    """Every (provider, model) a resolved role runs on whose provider reports
    thinking off as not delivered, in role order.

    Only providers the registry built are asked: a role pinned to a provider
    that was not built is inert, and its calls go to the chain instead.
    """
    try:
        initialized = registry.get_provider_status().keys()
        rows = resolve_role_routing(llm, initialized_providers=initialized)
    except Exception as exc:  # advisory: never raises
        logger.warning(
            "Could not resolve the roles to check thinking off against: %s",
            exception_log_name(exc),
        )
        return ()

    found: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        if not row.provider_initialized or not row.model:
            continue
        if not _undelivered(registry, row.provider, row.model):
            continue
        found.setdefault((row.provider, row.model), []).append(row.role)
    return tuple(
        UndeliveredThinkingOff(provider, model, tuple(roles))
        for (provider, model), roles in found.items()
    )


def _undelivered(registry: Any, provider_name: str, model: str) -> bool:
    try:
        provider = registry.get_provider(provider_name)
        probe = getattr(provider, "thinking_off_delivered", None)
        return probe is not None and probe(model) is False
    except Exception as exc:
        logger.warning(
            "Could not tell whether thinking off reaches %s/%s: %s",
            provider_name,
            model,
            exception_log_name(exc),
        )
        return False


def warn_undelivered_thinking_off(llm: Any, registry: Any) -> None:
    """Advisory startup check: one WARNING per model a thinking-off request
    may not reach."""
    for entry in resolve_undelivered_thinking_off(llm, registry):
        logger.warning(
            "Thinking off may not reach %s: the adapter has no measured "
            "thinking-off control for this model and sends none, and the model "
            "may think through it. Thinking then counts against the output cap "
            "and the turn budget. Every tool-less call asks for thinking off.",
            entry.describe(),
        )
