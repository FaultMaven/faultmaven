"""Startup fail-fast gates for investigation model capability.

Two gates, one per axis — see the summary at the end of this docstring. Axis 1
(tool calling) is described first because it is the older and larger of the two.

The investigation engine's Directed Analysis tools (``search_file``,
``deep_analysis``, KB lookups) are how it **gathers evidence**, and they require
the model to support function/tool calling. A tool-incapable investigation model
can't reach the evidence — yet the engine will still emit conclusions from
whatever is already in context. That is exactly the *premature / unfounded
conclusion* FaultMaven guarantees against (inadequate data → keep engaging and
name the gap, never conclude early).

So this gate refuses to boot when the **resolved investigation model**
(``DA_PROVIDER``, else ``STRUCTURED_OUTPUT_PROVIDER``, else ``CHAT_PROVIDER``:
``resolve_investigation_route``) is tool-incapable —
*unless* the operator explicitly opts in via ``ALLOW_TOOLLESS_INVESTIGATION``
(a knowing choice to run degraded/offline, e.g. a local model — never an
accident). When opted in, the gate logs a loud warning instead of failing; the
``/health`` endpoint then reports ``degraded`` so the state stays visible.

Companion to the per-turn runtime fallback in ``milestone_engine`` (which still
catches transient tool failures on a normally-capable model) and to the
deployment-coherence / LLM-credential gates — all three are explicit, fail-fast
checks called from the lifespan.

This module gates two independent axes, each with its own resolved provider:

1. **Tool calling** on the investigation route's model
   (``validate_investigation_tooling``) — can the engine *reach* the evidence.
2. **Response-schema capacity** on the STRUCTURED_OUTPUT→CHAT model
   (``validate_structured_output_capacity``) — can the engine *record what it
   found*. A constrained-decoding backend compiles the response schema into a
   state machine and can reject the engine's larger stage schemas outright
   (Gemini: ``400 ... too many states for serving``). That rejection is
   deterministic per model, so it is a capability, not a transient fault.

Axis 2 is gated because the failure is otherwise both late and total: the DIAGNOSIS
schema is only sent once a case reaches that stage, so an incompatible model
serves several turns of a live investigation and *then* fails every remaining
turn. Boot is the honest place to say "this model cannot run this engine".

The structured-output provider's *tool calling* is gated only where it carries
the tool loop (no ``DA_PROVIDER``, #2142). Its schema-bound calls use
``json_schema`` / ``response_format``, which does not require tool calling.

The registry is passed in (not imported) so this config-layer module stays free
of an infrastructure import; the gate is skipped in test environments, matching
the other startup service gates.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from faultmaven.utils.exception_name import exception_log_name

if TYPE_CHECKING:
    from faultmaven.config.settings import Settings

logger = logging.getLogger(__name__)


class InvestigationToolingError(RuntimeError):
    """Raised at startup when the investigation model can't do tool calling and
    ``ALLOW_TOOLLESS_INVESTIGATION`` is not set."""


class StructuredOutputCapacityError(RuntimeError):
    """Raised at startup when the resolved structured-output model is known to
    reject the investigation engine's response schemas.

    Deliberately has no opt-out flag. ``ALLOW_TOOLLESS_INVESTIGATION`` exists
    because toolless operation is a *coherent degraded mode* — the engine still
    runs, on less evidence. There is no equivalent degraded mode here: every
    investigating turn needs the stage schema, so the engine cannot record state
    at all. Booting anyway would only defer an unavoidable failure to the first
    real case."""


@dataclass(frozen=True)
class InvestigationCapability:
    """Resolved tool-calling capability of the investigation route's model.

    ``tool_capable`` is the load-bearing field. ``source`` records where the
    provider was resolved from (``resolve_investigation_route``) so messages are
    actionable; ``reason`` is a human-readable explanation when not capable.
    """

    tool_capable: bool
    provider: str
    model: str
    source: str
    reason: Optional[str] = None


_SO_ROUTE_SOURCE = (
    "STRUCTURED_OUTPUT_PROVIDER (carries the tool loop when no DA_PROVIDER is set)"
)


def resolve_investigation_route(llm: Any) -> tuple[str, str, str]:
    """``(provider, model, source)`` the investigation tool loop sends to.

    Mirrors ``milestone_engine`` (#2142): a set ``DA_PROVIDER`` is called
    directly; without one the router path applies ``STRUCTURED_OUTPUT_PROVIDER``
    when set, and otherwise the chat provider answers with its base model.
    """
    if llm.da_provider is not None:
        return (
            provider_label(llm.get_da_provider()),
            llm.get_da_model(),
            "DA_PROVIDER",
        )
    provider, model = resolve_schema_route(llm)
    pinned = getattr(llm, "structured_output_provider", None) is not None
    return (
        provider,
        model,
        _SO_ROUTE_SOURCE if pinned else "CHAT_PROVIDER (no DA_PROVIDER override set)",
    )


def resolve_schema_route(llm: Any) -> tuple[str, str]:
    """``(provider, model)`` a schema-bound call through the router asks for.

    The engine's sends through the router (the single shot, and the tool loop
    without a DA provider) pass ``STRUCTURED_OUTPUT_PROVIDER`` and its model
    when that is set, and otherwise no override, so the chat provider answers
    with its base model. A turn's prompt is sized for this pair
    (``model_context.prompt_sizing_identity``, #3418).
    """
    so_provider = getattr(llm, "structured_output_provider", None)
    if so_provider is not None:
        return provider_label(so_provider), llm.get_structured_output_model()
    return provider_label(llm.provider), llm.get_base_model()


def resolve_investigation_capability(
    settings: "Settings", registry: Any
) -> InvestigationCapability:
    """Resolve whether the investigation model supports tool calling.

    Pure (never raises): used by both the startup gate and ``/health``.
    ``registry`` is any object exposing ``get_provider(name)`` returning a
    provider with ``supports_tool_calling(model)`` (or ``None`` if uninitialized).
    """
    provider_name, model, source = resolve_investigation_route(settings.llm)

    provider = None
    try:
        provider = registry.get_provider(provider_name)
    except Exception as exc:  # registry not ready / unknown provider
        return InvestigationCapability(
            tool_capable=False,
            provider=provider_name,
            model=model,
            source=source,
            reason=(
                f"could not resolve provider {provider_name!r} "
                f"({exception_log_name(exc)}); model {model}, resolved from {source}"
            ),
        )

    if provider is None:
        return InvestigationCapability(
            tool_capable=False,
            provider=provider_name,
            model=model,
            source=source,
            reason=(
                f"provider {provider_name!r} is not initialized "
                "(missing credential, or the provider failed to initialize); "
                f"model {model}, resolved from {source}"
            ),
        )

    capable = bool(provider.supports_tool_calling(model))
    reason = (
        None
        if capable
        else (
            f"{provider_name}/{model} does not support tool calling "
            f"(resolved from {source})"
        )
    )
    return InvestigationCapability(
        tool_capable=capable,
        provider=provider_name,
        model=model,
        source=source,
        reason=reason,
    )


@dataclass(frozen=True)
class SchemaCapacity:
    """Resolved response-schema capacity of the structured-output model.

    ``can_serve_schemas`` is the load-bearing field. ``inconclusive`` marks the
    cases where capacity could not be determined (registry not ready, provider
    uninitialized, provider predates the capability method) — those must never be
    read as a failure, so the gate fails OPEN on them rather than blocking boot on
    ignorance.
    """

    can_serve_schemas: bool
    provider: str
    model: str
    source: str
    inconclusive: bool = False
    reason: Optional[str] = None


def resolve_schema_capacity(settings: "Settings", registry: Any) -> SchemaCapacity:
    """Resolve whether the structured-output model can serve the engine's schemas.

    Pure (never raises): usable by both the startup gate and ``/health``.
    ``registry`` is any object exposing ``get_provider(name)``; the provider is
    consulted via ``supports_engine_response_schemas(model)``.
    """
    llm = settings.llm
    provider_enum = llm.get_structured_output_provider()
    model = llm.get_structured_output_model()
    provider_name = (
        provider_enum.value if hasattr(provider_enum, "value") else str(provider_enum)
    )
    source = (
        "STRUCTURED_OUTPUT_PROVIDER"
        if llm.structured_output_provider is not None
        else "CHAT_PROVIDER (no STRUCTURED_OUTPUT_PROVIDER override set)"
    )

    def _inconclusive(reason: str) -> SchemaCapacity:
        return SchemaCapacity(
            can_serve_schemas=True,
            provider=provider_name,
            model=model,
            source=source,
            inconclusive=True,
            reason=reason,
        )

    try:
        provider = registry.get_provider(provider_name)
    except Exception as exc:
        return _inconclusive(
            f"could not resolve provider {provider_name!r}: {exception_log_name(exc)}"
        )

    if provider is None:
        return _inconclusive(
            f"provider {provider_name!r} is not initialized (missing credential, "
            "or the provider failed to initialize)"
        )

    probe = getattr(provider, "supports_engine_response_schemas", None)
    if probe is None:
        # A provider that predates the capability says nothing either way. The
        # credential and tooling gates already ran; don't invent a verdict.
        return _inconclusive(
            f"provider {provider_name!r} does not report response-schema capacity"
        )

    try:
        capable = bool(probe(model))
    except Exception as exc:
        return _inconclusive(
            f"capacity probe raised for {provider_name}/{model}: "
            f"{exception_log_name(exc)}"
        )

    return SchemaCapacity(
        can_serve_schemas=capable,
        provider=provider_name,
        model=model,
        source=source,
        reason=(
            None
            if capable
            else (
                f"{provider_name}/{model} rejects the investigation engine's "
                f"response schemas (resolved from {source})"
            )
        ),
    )


def validate_structured_output_capacity(settings: "Settings", registry: Any) -> None:
    """Fail-fast gate: refuse to boot when the resolved structured-output model is
    known to reject the engine's response schemas.

    Fails OPEN when capacity is inconclusive — an unknown model is assumed capable
    and allowed to boot, because the alternative (blocking on ignorance) would
    refuse every provider that hasn't been measured.

    Raises:
        StructuredOutputCapacityError: the model has a measured, reproducible
            incompatibility with the engine's schemas.
    """
    cap = resolve_schema_capacity(settings, registry)
    if cap.inconclusive:
        logger.debug(
            "Structured-output schema capacity inconclusive for %s/%s: %s — "
            "assuming capable.",
            cap.provider,
            cap.model,
            cap.reason,
        )
        return
    if cap.can_serve_schemas:
        return

    raise StructuredOutputCapacityError(
        f"Structured-output model {cap.provider}/{cap.model} cannot serve the "
        f"investigation engine's response schemas (resolved from {cap.source}). "
        f"The engine sends a per-stage schema on every investigating turn; this "
        f"model accepts the small INQUIRY schema and rejects the larger DIAGNOSIS "
        f"one, so a case would advance a few turns and then fail every remaining "
        f"turn. Use a model with a larger constrained-decoding budget (for "
        f"{cap.provider}, gemini-3.5-flash is the documented default), or set "
        f"STRUCTURED_OUTPUT_PROVIDER to route schema-bound calls to a different "
        f"provider while keeping this one for chat."
    )


def validate_investigation_tooling(settings: "Settings", registry: Any) -> None:
    """Fail-fast gate: refuse to boot on a tool-incapable investigation model
    unless ``ALLOW_TOOLLESS_INVESTIGATION`` is set.

    Raises:
        InvestigationToolingError: tool-incapable investigation model and no
            explicit opt-in.
    """
    cap = resolve_investigation_capability(settings, registry)
    if cap.tool_capable:
        return

    # The remedy is provider-shaped: a self-hosted endpoint is the operator's
    # own infrastructure, so "adopt a cloud vendor" is not a remedy there — it
    # is an instruction to abandon the deployment model FaultMaven advertises
    # as supported (#1356). Two causes have a fix on the operator's side of the
    # wire.
    if cap.provider == "local":
        remedy = (
            "For a self-hosted endpoint the fix is on your side of the wire, "
            "and two causes are yours to fix. (1) LOCAL_LLM_URL ends "
            "in /api, /api/chat or /api/generate, which names Ollama's native API — "
            "FaultMaven's transport for it does not carry tool calls, so no "
            "model can do tool calling over it. Drop the suffix (use http://HOST:11434, or "
            "http://HOST:11434/v1): the same port also serves the "
            "OpenAI-compatible API, which does carry tool calls. (2) You set "
            "LOCAL_LLM_TOOL_CALLING=false — clear it if the serving stack does "
            "support tools (vLLM with --enable-auto-tool-choice, llama.cpp with "
            "a tool-capable chat template). Failing both, set DA_PROVIDER to "
            "route just the investigation calls to a tool-capable provider, or "
            "set ALLOW_TOOLLESS_INVESTIGATION=true to run in degraded mode "
            "(no search_file/deep_analysis; responses limited to "
            "structural-index summaries)."
        )
    elif cap.source == _SO_ROUTE_SOURCE:
        remedy = (
            "Use a tool-capable STRUCTURED_OUTPUT_PROVIDER model — or set "
            "DA_PROVIDER to take the investigation tool loop — or "
            "set ALLOW_TOOLLESS_INVESTIGATION=true to run in degraded mode "
            "(no search_file/deep_analysis; responses limited to "
            "structural-index summaries)."
        )
    elif cap.source == "DA_PROVIDER":
        remedy = (
            "Use a tool-capable DA_PROVIDER model, or unset DA_PROVIDER so the "
            "investigation runs on its next route (STRUCTURED_OUTPUT_PROVIDER "
            "when set, else CHAT_PROVIDER) — or set "
            "ALLOW_TOOLLESS_INVESTIGATION=true to run in degraded mode (no "
            "search_file/deep_analysis; responses limited to structural-index "
            "summaries)."
        )
    else:
        remedy = (
            "Use a tool-capable CHAT_PROVIDER (anthropic, openai, gemini) — or "
            "set DA_PROVIDER to override just the investigation provider — or "
            "set ALLOW_TOOLLESS_INVESTIGATION=true to run in degraded mode "
            "(no search_file/deep_analysis; responses limited to "
            "structural-index summaries)."
        )

    if settings.llm.allow_toolless_investigation:
        # Knowing opt-in — boot, but loudly, and /health will report degraded.
        logger.warning(
            "Investigation model check failed: %s; ALLOW_TOOLLESS_INVESTIGATION "
            "is set, so booting in "
            "DEGRADED mode: Directed Analysis (search_file, deep_analysis) is "
            "unavailable and investigations are limited to structural-index "
            "summaries.",
            cap.reason,
        )
        return

    raise InvestigationToolingError(
        f"Investigation model check failed: {cap.reason}. The investigation engine needs "
        f"tool calling to gather evidence (search_file, deep_analysis); without "
        f"it, it would draw conclusions without reaching the evidence. " + remedy
    )


# --- Axis 3 (advisory): schema-ENFORCEMENT class per resolved role ------------
#
# Distinct from axis 2 above: capacity asks "does the backend accept the
# engine's schemas at all"; enforcement class asks "is the schema natively
# ENFORCED (STRICT / forced tool use) or merely requested in-prompt
# (BEST_EFFORT)". On a best-effort model the LLM can rename or omit required
# fields, the engine then drops the turn's ``state_updates``, and the
# investigation degrades with no error — a per-role property of the resolved
# model, so it is checked per resolved role.
#
# Advisory (warning), not a gate: best-effort chat/investigation deployments
# are documented and deliberately supported (demo/eval on Fireworks among
# them), and the engine has a runtime accommodation for the class. The check
# exists so the state is visible at boot instead of discovered from degraded
# investigations. Classifier/synthesis roles are deliberately NOT checked:
# their outputs are small/enum-like and best-effort is acceptable there.
#
# Split the same way as axes 1 and 2: a pure ``resolve_enforcement_classes``
# that returns the verdict, and a thin ``warn_best_effort_enforcement`` that
# logs it. Boot logs roll out of ``kubectl logs`` within hours, so an operator
# debugging degraded investigations a week later needs to be able to ASK the
# running process what each role resolved to — which a log line can't answer
# and a resolver can. It is also what makes the verdict testable as a value
# rather than only through ``caplog``.

_UNENFORCED_CLASSES = ("best_effort", "none")


def _enforcement_class(registry: Any, provider_name: str, model: str) -> Optional[str]:
    """The provider's structured-output capability value for *model*, or
    ``None`` when it cannot be determined (fail open on ignorance — same
    philosophy as axis 2). String-compared, not enum-compared, so this
    config-layer module stays free of an infrastructure import."""
    try:
        provider = registry.get_provider(provider_name)
        if provider is None:
            return None
        probe = getattr(provider, "get_structured_output_capability", None)
        if probe is None:
            return None
        capability = probe(model)
    except Exception:
        return None
    value = getattr(capability, "value", None)
    return value if isinstance(value, str) else None


def _forcing_requested_only(registry: Any, provider_name: str, model: str) -> bool:
    """The provider says forced tool use on *model* is only requested (#1755).
    False on ignorance; only a predicate that raises is logged."""
    try:
        provider = registry.get_provider(provider_name)
    except Exception:
        return False
    probe = getattr(provider, "forced_tool_choice_enforced", None)
    if probe is None:
        return False
    try:
        return probe(model) is False
    except Exception as exc:
        logger.warning(
            "Could not tell whether %s/%s enforces forced tool use: %s",
            provider_name,
            model,
            exception_log_name(exc),
        )
        return False


def base_model(llm: Any, provider_name: str) -> str:
    """The provider's BASE ``{PROVIDER}_MODEL``, or ``""``.

    Deliberately NOT ``llm.get_model("chat")``. That resolves
    ``{PROVIDER}_CHAT_MODEL`` first, and nothing at runtime ever asks for the
    "chat" per-task model — the registry builds the provider with
    ``default_model = llm.{provider}_model`` and no call site passes a chat
    model override — so judging the chat row by it would warn about a model
    the engine never sends, and (worse) could clear the row on a STRICT
    ``{PROVIDER}_CHAT_MODEL`` while a BEST_EFFORT base model actually runs.
    This mirrors what the registry does instead.
    """
    value = getattr(llm, f"{provider_name}_model", None)
    return value if isinstance(value, str) else ""


def provider_label(value: Any) -> str:
    """A provider setting's name: an enum's value, else its string."""
    return value.value if hasattr(value, "value") else str(value)


@dataclass(frozen=True)
class RoleEnforcement:
    """Resolved schema-enforcement class of ONE checked role.

    ``enforcement`` is the provider's capability string (``strict``,
    ``function_calling``, ``best_effort``, …) or ``None`` when it could not be
    determined — ``None`` is ignorance, never a failure. ``compensated``
    records whether this role's schema-bound calls are actually carried by an
    enforced ``STRUCTURED_OUTPUT_PROVIDER``; it is per-role because the engine
    does not apply that override uniformly (see ``resolve_enforcement_classes``).
    ``forcing_requested_only``: the provider sends this model's forced tool use
    as an instruction, not enforced (#1755); it counts as ``degraded``, and
    ``enforcement`` is unchanged by it.
    """

    role: str
    provider: str
    model: str
    enforcement: Optional[str] = None
    compensated: bool = False
    forcing_requested_only: bool = False

    @property
    def unenforced(self) -> bool:
        """The resolved model only REQUESTS its schema in-prompt."""
        return self.enforcement is not None and self.enforcement in _UNENFORCED_CLASSES

    @property
    def degraded(self) -> bool:
        """Unenforced, or only requesting forced tool use (#1755), AND nothing
        else carries the schema-bound calls."""
        return (self.unenforced or self.forcing_requested_only) and not self.compensated


@dataclass(frozen=True)
class EnforcementClasses:
    """Resolved enforcement class of every checked role.

    Pure data: ``warn_best_effort_enforcement`` renders it to the boot log, and
    it is equally readable from a status endpoint minutes or weeks later.
    """

    roles: tuple = ()
    structured_output_provider: Optional[str] = None
    structured_output_model: Optional[str] = None
    structured_output_enforced: bool = False
    structured_output_forcing_requested_only: bool = False

    @property
    def degraded_roles(self) -> tuple:
        """Roles running unenforced with no compensation — what to act on."""
        return tuple(role for role in self.roles if role.degraded)


def resolve_enforcement_classes(
    settings: "Settings", registry: Any
) -> EnforcementClasses:
    """Resolve the schema-enforcement class of the investigation and chat roles.

    Pure (never raises): usable by both the boot advisory and any status
    surface. Roles that resolve to the same (provider, model) are reported as
    one row, so a default deployment says "investigation/chat" once instead of
    saying the same thing twice.

    Compensation (``STRUCTURED_OUTPUT_PROVIDER`` carrying the schema-bound
    calls) is decided PER ROLE, because the engine does not apply that override
    uniformly: ``milestone_engine._tool_augmented_generate`` gates it on
    ``self.deps.da_provider is None`` — a dedicated DA provider gets
    first dibs on the tool path and the override is skipped there. Treating
    compensation as a deployment-wide fact would report a best-effort
    ``DA_PROVIDER`` alongside a strict ``STRUCTURED_OUTPUT_PROVIDER`` as
    "acceptable", which is precisely the misconfiguration this check exists to
    catch.
    """
    try:
        llm = settings.llm

        route_provider, route_model, _ = resolve_investigation_route(llm)
        investigation = ("investigation", route_provider, route_model)
        chat_provider_name = provider_label(llm.provider)
        chat = ("chat", chat_provider_name, base_model(llm, chat_provider_name))

        # Does an explicitly-set structured-output route actually enforce?
        so_provider_name = so_model = None
        so_enforced = so_requested_only = False
        if getattr(llm, "structured_output_provider", None) is not None:
            so_provider_name = provider_label(llm.get_structured_output_provider())
            so_model = llm.get_structured_output_model()
            so_class = _enforcement_class(registry, so_provider_name, so_model)
            so_requested_only = _forcing_requested_only(
                registry, so_provider_name, so_model
            )
            so_enforced = (
                so_class is not None
                and so_class not in _UNENFORCED_CLASSES
                and not so_requested_only
            )

        # A pinned DA provider skips the override on the tool path (see above),
        # so the investigation role is compensated only when DA is NOT pinned.
        da_pinned = getattr(llm, "da_provider", None) is not None
        investigation_compensated = so_enforced and not da_pinned
        chat_compensated = so_enforced

        pairs: list[tuple[str, str, str, bool]] = []
        if not chat[2]:
            # No base model to judge — fail open on ignorance rather than
            # probing the empty string and reporting whatever comes back.
            pairs.append((*investigation, investigation_compensated))
        elif (investigation[1], investigation[2]) == (chat[1], chat[2]):
            # One resolved model wearing both hats. It reaches the tool path,
            # so it inherits the investigation role's stricter compensation
            # rule rather than chat's.
            pairs.append(
                ("investigation/chat", chat[1], chat[2], investigation_compensated)
            )
        else:
            pairs.append((*investigation, investigation_compensated))
            pairs.append((*chat, chat_compensated))

        roles = tuple(
            RoleEnforcement(
                role=role,
                provider=provider,
                model=model,
                enforcement=_enforcement_class(registry, provider, model),
                compensated=compensated,
                forcing_requested_only=_forcing_requested_only(
                    registry, provider, model
                ),
            )
            for role, provider, model, compensated in pairs
        )
        return EnforcementClasses(
            roles=roles,
            structured_output_provider=so_provider_name,
            structured_output_model=so_model,
            structured_output_enforced=so_enforced,
            structured_output_forcing_requested_only=so_requested_only,
        )
    except Exception as exc:  # advisory — resolution must never block boot
        logger.debug(
            "Enforcement-class resolution skipped: %s", exception_log_name(exc)
        )
        return EnforcementClasses()


def warn_best_effort_enforcement(settings: "Settings", registry: Any) -> None:
    """Advisory startup check: warn when the investigation or chat role
    resolves to a model whose schemas are only best-effort.

    Pure and never raises; logs at WARNING when an unenforced role is
    uncompensated, at INFO when a STRUCTURED_OUTPUT_PROVIDER override actually
    carries that role's schema-bound calls (the documented escape hatch), and
    stays silent when the class cannot be determined. It also warns once per
    model that only requests forced tool use (#1755), unless compensated.
    """
    resolved = resolve_enforcement_classes(settings, registry)
    try:
        so_route = resolve_investigation_route(settings.llm)[2] == _SO_ROUTE_SOURCE
    except Exception:  # advisory — never raises
        so_route = False
    requested_only: dict = {}  # (provider, model) -> labels: one warning each
    if resolved.structured_output_forcing_requested_only:
        requested_only[
            (resolved.structured_output_provider, resolved.structured_output_model)
        ] = ["STRUCTURED_OUTPUT_PROVIDER"]
    for role in resolved.roles:
        if role.forcing_requested_only and role.compensated:
            logger.info(
                "%s model %s/%s rejects forced tool use, but "
                "STRUCTURED_OUTPUT_PROVIDER=%s (%s) carries the "
                "schema-bound calls with native enforcement — acceptable.",
                role.role,
                role.provider,
                role.model,
                resolved.structured_output_provider,
                resolved.structured_output_model,
            )
        elif role.forcing_requested_only:
            requested_only.setdefault((role.provider, role.model), []).append(role.role)
    for (provider, model), labels in requested_only.items():
        logger.warning(
            "%s model %s/%s rejects forced tool use: the schema tool is "
            "requested by instruction, not enforced, and a reply without it "
            "is re-asked or nudged once.",
            " and ".join(labels),
            provider,
            model,
        )
    for role in resolved.roles:
        if not role.unenforced:
            continue
        if role.compensated:
            logger.info(
                "%s model %s/%s reports %s structured output, but "
                "STRUCTURED_OUTPUT_PROVIDER=%s (%s) carries the "
                "schema-bound calls with native enforcement — acceptable.",
                role.role,
                role.provider,
                role.model,
                (role.enforcement or "").upper(),
                resolved.structured_output_provider,
                resolved.structured_output_model,
            )
        else:
            logger.warning(
                "%s model %s/%s reports %s structured output: the engine "
                "can only request its response schema in-prompt, so "
                "dropped/renamed required fields silently degrade recorded "
                "investigation state. Best-effort is fine for "
                "classifier/synthesis roles, not here — use a "
                "schema-enforcing provider for this role, or %s",
                role.role,
                role.provider,
                role.model,
                (role.enforcement or "").upper(),
                (
                    "change STRUCTURED_OUTPUT_PROVIDER, the route this role "
                    "runs on, or set DA_PROVIDER to take the tool loop."
                    if so_route and role.role.startswith("investigation")
                    else "set STRUCTURED_OUTPUT_PROVIDER to route just the "
                    "schema-bound calls to one (note: a pinned DA_PROVIDER "
                    "takes precedence over that override on the tool path, "
                    "so it does not compensate a best-effort DA_PROVIDER)."
                ),
            )
