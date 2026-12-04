"""Which roles send to a model that a thinking-off request may not reach (#3238).

A provider sends thinking off with the control measured for each model.
Anthropic's adapter holds one per measured model (``_THINKING_OFF_CONTROL``).
A model without one is sent no key, because an unmeasured control could 400
every call. Newer Claude models think when ``thinking`` is omitted, so on
those models a thinking-off request, which every tool-less call is, can still
think. claude-sonnet-5-5 did that until its cell was measured: thinking took
3643 of an 8000-token cap and cut the turn's answer. Nothing reported it.

This module answers the question per role that sends, on the model its calls
send to:

* chat: the anchor's base ``{PROVIDER}_MODEL``, which the registry builds the
  provider with (``base_model``), never ``{PROVIDER}_CHAT_MODEL``, which no
  call reads;
* investigation: the tool loop's route (``resolve_investigation_route``:
  ``DA_PROVIDER``, else ``STRUCTURED_OUTPUT_PROVIDER``, else chat);
* structured_output: ``STRUCTURED_OUTPUT_PROVIDER`` whenever it is set. The
  single-shot turn and the no-tools fallback send to it even when a
  ``DA_PROVIDER`` carries the tool loop (``milestone_engine/generation.py``);
* classifier, synthesis and knowledge: their getters, which their call sites
  read. Code and multimodal have no sender, so they are not judged.

The provider is asked whether thinking off reaches that model
(``BaseLLMProvider.thinking_off_delivered``). The boot advisory logs the
answer, and ``GET /admin/config/status`` reports it as
``llm_thinking_off_delivered``, since a boot line rolls out of the logs long
before anyone asks.

It never raises. What it could not judge it returns as ``unknown``, so a
reader can say "cannot be checked" instead of reading silence as success.

The same walk, without the getter roles, answers the adaptive-thinking
question (#3243): which roles send a tool call to a model it reaches with
adaptive thinking and no effort (``BaseLLMProvider.adaptive_effort_bounded``),
reported as ``llm_adaptive_effort_measured``. Adaptive thinking is sent on
tool calls only, and no classifier, synthesis or knowledge call carries
tools: each is a thinking-off call. The verdict shape is shared:
``undelivered`` lists the models whose probe answered False.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, List, Tuple

from faultmaven.config.investigation_capability import (
    base_model,
    provider_label,
    resolve_investigation_route,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: Roles judged through their own provider and model getters.
_GETTER_ROLES = ("classifier", "synthesis", "knowledge")


@dataclass(frozen=True)
class UndeliveredThinkingOff:
    """One (provider, model) a thinking-off request may not reach, and the
    roles that send to it."""

    provider: str
    model: str
    roles: Tuple[str, ...]

    def describe(self) -> str:
        return f"{'/'.join(self.roles)} on {self.provider}/{self.model}"


@dataclass(frozen=True)
class ThinkingOffVerdict:
    """``undelivered``: what a thinking-off request may not reach.
    ``unknown``: what could not be judged (a route that would not resolve, a
    probe that raised), as text naming it."""

    undelivered: Tuple[UndeliveredThinkingOff, ...] = ()
    unknown: Tuple[str, ...] = ()

    @property
    def delivered(self) -> bool:
        return not self.undelivered and not self.unknown


def _sent_routes(llm: Any, getters: bool = True) -> List[Tuple[str, str, str]]:
    """(role, provider, model) for every role that sends; without
    *getters*, for the roles that can send a tool call."""
    anchor = provider_label(llm.provider)
    routes = [("chat", anchor, base_model(llm, anchor))]
    investigation_provider, investigation_model, _ = resolve_investigation_route(llm)
    routes.append(("investigation", investigation_provider, investigation_model))
    if llm.structured_output_provider is not None:
        routes.append(
            (
                "structured_output",
                provider_label(llm.structured_output_provider),
                llm.get_structured_output_model(),
            )
        )
    for role in _GETTER_ROLES if getters else ():
        routes.append(
            (
                role,
                provider_label(getattr(llm, f"get_{role}_provider")()),
                getattr(llm, f"get_{role}_model")(),
            )
        )
    return routes


def resolve_thinking_off(llm: Any, registry: Any) -> ThinkingOffVerdict:
    """Judge every sending role. Only providers the registry built are asked:
    a role pinned to a provider that was not built is inert, and its calls go
    to the chain instead."""
    return _resolve(llm, registry, "thinking_off_delivered", "thinking off")


def resolve_adaptive_effort(llm: Any, registry: Any) -> ThinkingOffVerdict:
    """Judge each role that can send a tool call (chat, investigation,
    structured_output), as :func:`resolve_thinking_off` does, on whether a
    tool call reaches its model with adaptive thinking and no effort
    (#3243)."""
    return _resolve(
        llm, registry, "adaptive_effort_bounded", "adaptive effort", getters=False
    )


def _resolve(
    llm: Any, registry: Any, probe_name: str, what: str, getters: bool = True
) -> ThinkingOffVerdict:
    try:
        built = set(registry.get_provider_status())
        routes = _sent_routes(llm, getters)
    except Exception as exc:  # advisory: never raises
        logger.warning(
            "Could not resolve the roles to check %s against: %s",
            what,
            exception_log_name(exc),
        )
        return ThinkingOffVerdict(unknown=("every role",))

    found: dict[tuple[str, str], list[str]] = {}
    unknown: list[str] = []
    for role, provider_name, model in routes:
        if provider_name not in built or not model:
            continue
        try:
            provider = registry.get_provider(provider_name)
            probe = getattr(provider, probe_name, None)
            undelivered = probe is not None and probe(model) is False
        except Exception as exc:
            logger.warning(
                "Could not tell whether %s reaches %s/%s: %s",
                what,
                provider_name,
                model,
                exception_log_name(exc),
            )
            unknown.append(f"{role} on {provider_name}/{model}")
            continue
        if undelivered:
            found.setdefault((provider_name, model), []).append(role)
    return ThinkingOffVerdict(
        undelivered=tuple(
            UndeliveredThinkingOff(provider_name, model, tuple(roles))
            for (provider_name, model), roles in found.items()
        ),
        unknown=tuple(unknown),
    )


def warn_undelivered_thinking_off(llm: Any, registry: Any) -> None:
    """Advisory startup check: one WARNING per model a thinking-off request
    may not reach. What could not be judged was already logged."""
    for entry in resolve_thinking_off(llm, registry).undelivered:
        logger.warning(
            "Thinking off may not reach %s: the provider has no measured "
            "thinking-off control for this model and sends none, and the "
            "model may think through it. Thinking then counts against the "
            "output cap and the turn budget. Every tool-less call asks for "
            "thinking off.",
            entry.describe(),
        )
