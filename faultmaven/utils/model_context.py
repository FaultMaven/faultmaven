"""Model context-window registry (GAP-1).

The prompt budget FaultMaven sends is **operator-owned**: it is a flat target
(``PROMPT_TARGET_TOKENS``, default 32K in ``.env.example``) driven by what the
investigation task needs — NOT a fraction of the model window. Prompt tokens are
a scarce resource budget-allocated programmatically; a flat target protects
fleet cost on big-window models and forces the agent onto RAG tools instead of
lazy context-dumping.

This module is therefore deliberately a *thin, optional safety net*, not an
authority anyone must maintain:

- The **budget** is ``PROMPT_TARGET_TOKENS``. Full stop.
- The model window enters only as a best-effort **downward clamp** for the small
  number of models we happen to know: ``prompt_target = min(target, window −
  reserve)``. On the curated big-window flagships this clamp never binds; on a
  small/local model it trims the target to fit.
- **Unknown / uncurated model → we silently trust the configured target.** No
  warning, no conservative clamp. This is the *expected* case for local/custom
  models, not a failure — so the window table being incomplete is harmless and
  nobody has to keep it accurate.

The windows are the model spec file's ``context_windows`` table and each
provider's ``context_window_fallback`` (``faultmaven/config/llm_model_spec.toml``,
with an operator file merged over it); this module holds the matching rules.

Resolution order for a (provider, model):

1. Operator override map (``MODEL_CONTEXT_WINDOWS`` env / settings), exact id.
2. The spec's window table, exact id.
3. The spec's window table, longest matching family prefix.
4. The provider's window fallback (known provider, new/blank model id).
5. Unknown → window unknown, trust the target (``window_known=False``).

Operators owning a small/local model serve it with a window that holds
``PROMPT_TARGET_TOKENS``; a target below the template's size puts every
investigating turn on the fallback prompt (``.env.example``, budget doc §7).
They never touch a window table.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

from faultmaven.config.llm_model_spec import (
    DEFAULT_RESPONSE_RESERVE,
    ModelWindow,
    active_model_spec,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


# Floor so a tiny/misconfigured window can never yield a non-positive budget.
MIN_PROMPT_BUDGET = 2_000
# Mirrors ModelContextSettings.prompt_target_tokens so the module is usable
# without a settings load (tests / internal callers).
_DEFAULT_PROMPT_TARGET = 32_000


@dataclass(frozen=True)
class ResolvedBudget:
    """Result of resolving a (provider, model) to a token budget.

    - ``prompt_target`` — the **budget**: what FaultMaven actually fills, the
      operator-owned flat ``PROMPT_TARGET_TOKENS`` clamped down to the model's
      hard ceiling *when that ceiling is known*. This is what the
      section/evidence fills are sized against and is always populated.
    - ``prompt_budget`` / ``context_window`` / ``response_reserve`` — the
      **hard ceiling** and its inputs, populated only when the model's window is
      known (``window_known=True``); ``None`` otherwise. The GAP-3 overflow
      backstop uses ``prompt_budget`` when present and skips the window check
      when it is ``None`` (we trust the operator's target).
    - ``window_known`` — ``False`` for unknown/uncurated models. Not an error:
      the budget is still the configured target; we simply could not verify the
      window. Surfaced in ``/debug`` so an operator can see it.
    """

    provider: str
    model: Optional[str]
    prompt_target: int
    context_window: Optional[int]
    response_reserve: Optional[int]
    prompt_budget: Optional[int]
    matched_key: Optional[str]
    window_known: bool


def _normalize(text: Optional[str]) -> str:
    return text.lower().strip() if text else ""


def _lookup(
    registry: Mapping[str, ModelWindow], model_lower: str
) -> Tuple[Optional[str], Optional[ModelWindow]]:
    """Exact match, then longest matching prefix. Returns (key, window)."""
    if not model_lower:
        return None, None
    if model_lower in registry:
        return model_lower, registry[model_lower]
    # Longest prefix match — prefer the most specific family entry.
    best_key: Optional[str] = None
    for key in registry:
        if model_lower.startswith(key) and (
            best_key is None or len(key) > len(best_key)
        ):
            best_key = key
    if best_key is not None:
        return best_key, registry[best_key]
    return None, None


def _get_overrides() -> Dict[str, ModelWindow]:
    """Read operator overrides from settings (best-effort, cached).

    Override format (env ``MODEL_CONTEXT_WINDOWS`` as JSON, see settings):
    ``{"my-model": {"context_window": 200000, "response_reserve": 8000}}``.
    """
    try:
        from faultmaven.config.settings import get_settings

        raw = get_settings().model_context.window_overrides
    except Exception:
        return {}
    out: Dict[str, ModelWindow] = {}
    for key, val in (raw or {}).items():
        try:
            out[key.lower().strip()] = ModelWindow(
                context_window=int(val["context_window"]),
                response_reserve=int(
                    val.get("response_reserve", DEFAULT_RESPONSE_RESERVE)
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "Ignoring malformed MODEL_CONTEXT_WINDOWS override for %r: %s",
                key,
                exception_log_name(exc),
            )
    return out


def _configured_target() -> int:
    """The operator-owned flat prompt target (``PROMPT_TARGET_TOKENS``).

    Falls back to ``_DEFAULT_PROMPT_TARGET`` when settings are unavailable
    (tests / internal callers).
    """
    try:
        from faultmaven.config.settings import get_settings

        return get_settings().model_context.prompt_target_tokens
    except Exception:
        return _DEFAULT_PROMPT_TARGET


def prompt_sizing_identity(
    llm_provider, role: str = "structured_output"
) -> Tuple[Optional[str], Optional[str]]:
    """The (provider, model) a turn's prompt is sized for when it is sent
    through ``llm_provider`` (#3418).

    A provider that names itself is its own receiver: its name and default
    model. The LLM router names nothing, so a send through it is sized for the
    route the engine asks for (``resolve_role(llm, role)``; the tool loop's da): the
    ``STRUCTURED_OUTPUT_PROVIDER`` pin and its model, else the chat provider and
    its base model. The engine's builds, ``/admin/config/status`` and
    ``/debug/llm-providers`` all read it here, so none reports a ceiling the
    engine does not apply.

    Sized for what the call asks for, not where it lands: a pin whose provider
    is not initialized is routed to the chain, and health or sticky routing can
    land a call on a fallback provider; the context-length retry to the minimal
    prompt is the net there."""
    provider_name = getattr(llm_provider, "provider_name", None)
    if isinstance(provider_name, str) and provider_name:
        config = getattr(llm_provider, "config", None)
        model_name = getattr(config, "default_model", None) if config else None
        return provider_name, model_name if isinstance(model_name, str) else None
    from faultmaven.config.role_routing import resolve_role
    from faultmaven.config.settings import get_settings

    route = resolve_role(get_settings().llm, role)
    return route.provider, route.model


def resolve_model_budget(
    provider_name: Optional[str], model_name: Optional[str] = None
) -> ResolvedBudget:
    """Resolve a (provider, model) to its prompt budget.

    See module docstring for the resolution order. Never raises. The budget is
    always the operator-owned ``PROMPT_TARGET_TOKENS``; the model window only
    clamps it down when we happen to know it. An unknown/uncurated model is NOT
    an error — we trust the configured target and set ``window_known=False``.
    """
    provider_lower = _normalize(provider_name)
    model_lower = _normalize(model_name)
    target = _configured_target()

    # 1. Operator overrides (exact id), then 2/3. the spec (exact, then prefix).
    spec = active_model_spec()
    windows = spec.context_windows
    overrides = _get_overrides()
    key, window = _lookup(overrides, model_lower)
    if window is None:
        key, window = _lookup(windows, model_lower)

    # 4. Provider-family fallback: known provider, new/blank model id.
    if window is None:
        provider = spec.providers.get(provider_lower)
        fallback_key = provider.context_window_fallback if provider else None
        if fallback_key:
            key, window = fallback_key, windows[fallback_key]
            logger.debug(
                "Model %r not in the window table for provider %r; using family "
                "fallback %r (window=%d) for the overflow safety net.",
                model_name,
                provider_name,
                fallback_key,
                window.context_window,
            )

    # 5. Unknown / uncurated → trust the configured target (no clamp, no warn).
    if window is None:
        logger.debug(
            "Window unknown for provider %r model %r; trusting configured "
            "PROMPT_TARGET_TOKENS=%d. Serve a small model with a window that "
            "holds it; a lower target puts turns on the fallback prompt.",
            provider_name,
            model_name,
            target,
        )
        return ResolvedBudget(
            provider=provider_lower or "unknown",
            model=model_name,
            prompt_target=max(MIN_PROMPT_BUDGET, target),
            context_window=None,
            response_reserve=None,
            prompt_budget=None,
            matched_key=None,
            window_known=False,
        )

    # Known model: clamp the flat target down to the hard ceiling (free safety).
    prompt_budget = max(
        MIN_PROMPT_BUDGET, window.context_window - window.response_reserve
    )
    prompt_target = max(MIN_PROMPT_BUDGET, min(target, prompt_budget))
    return ResolvedBudget(
        provider=provider_lower or "unknown",
        model=model_name,
        prompt_target=prompt_target,
        context_window=window.context_window,
        response_reserve=window.response_reserve,
        prompt_budget=prompt_budget,
        matched_key=key,
        window_known=True,
    )
