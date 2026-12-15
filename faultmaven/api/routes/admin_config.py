"""Admin Configuration Routes (Dashboard Phase 1a)

Production-ready admin endpoints for LLM configuration and environment status.
These are the always-mounted, key-masked equivalents of /debug/llm-providers and
/debug/config, with response models and no flag. Those two are NOT "dev-only":
ENABLE_DEBUG_ENDPOINTS mounts the debug router in any environment (#1493), and
since #1474 they carry the same require_platform_admin these do — so the pair is
duplicated surface with strictly worse properties, not a development fallback.

Endpoints:
- GET  /api/v1/admin/llm/config      — LLM provider status and fallback chain
- POST /api/v1/admin/llm/config/test  — Test a provider connection
- GET  /api/v1/admin/config/status    — Environment configuration status
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from faultmaven.api.middleware.auth import require_platform_admin
from faultmaven.api.models import (
    EnvConfigStatusResponse,
    LLMConfigResponse,
    LLMConfigUpdateRequest,
    LLMConfigUpdateResponse,
    LLMConnectionTestRequest,
    LLMConnectionTestResponse,
    LLMProviderDetail,
    LLMRoleRouting,
    PersonalTenantLimitsStatus,
    PromptBudgetStatus,
    TurnTimingStatus,
)
from faultmaven.api.v1.dependencies import get_llm_provider
from faultmaven.config.llm_validation import missing_required_vars
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["Admin - Configuration"],
)

# Display names for providers (user-facing labels in the dashboard)
PROVIDER_DISPLAY_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Google Gemini",
    "fireworks": "Fireworks AI",
    "groq": "Groq",
    "huggingface": "HuggingFace",
    "cohere": "Cohere",
    "openrouter": "OpenRouter",
    "azure": "Azure AI Foundry",
    "local": "Local (Ollama/vLLM)",
}


@router.get("/llm/config", response_model=LLMConfigResponse)
async def get_llm_config(
    current_user: AuthenticatedUser = Depends(require_platform_admin),
    llm_provider=Depends(get_llm_provider),
) -> LLMConfigResponse:
    """Get LLM provider configuration and status.

    Returns the current primary provider, fallback chain, and per-provider
    status including health, connectivity, and available models. API keys
    are never exposed — only a boolean indicating whether one is configured.

    Available to any authenticated user (standalone deployment) or admin (cloud).
    Route-level access control is handled by the dashboard's LLMConfigRoute guard.

    Returns:
        LLMConfigResponse with provider details and fallback chain

    Raises:
        401 Unauthorized: No valid JWT token
        503 Service Unavailable: LLM provider not initialized
    """
    if not llm_provider:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM provider not initialized",
        )

    try:
        from faultmaven.config.settings import get_settings

        settings = get_settings()

        # Deployment mode determines dashboard behavior (canonical DEPLOYMENT_MODE, ADR-004)
        is_cloud = settings.is_cloud
        deployment = "cloud" if is_cloud else "standalone"
        config_readonly = not is_cloud

        # Get runtime state from the registry
        registry = llm_provider.registry
        provider_status = registry.get_provider_status()
        health_summary = registry.get_provider_health_summary()
        fallback_chain = registry.get_fallback_chain()
        all_provider_names = registry.get_all_provider_names()
        strict_mode = settings.llm.strict_provider_mode

        # Build per-provider details, including providers that aren't initialized
        providers: dict[str, LLMProviderDetail] = {}
        for name in all_provider_names:
            # Check if API key is configured (without exposing the value)
            has_api_key = _check_has_api_key(settings, name)
            is_in_chain = name in fallback_chain

            # Derive provider lifecycle state. A keyed provider that needs
            # more than its key (Azure's resource endpoint) is not configured
            # until it has all of it: the registry will not build it.
            if not has_api_key or (
                name != "local" and missing_required_vars(settings.llm, name)
            ):
                state = "not_configured"
            elif is_in_chain:
                state = "active"
            else:
                state = "configured"

            choices = registry.get_model_choices_for(name)
            # Get runtime info if provider is initialized
            if name in provider_status:
                ps = provider_status[name]
                hs = health_summary.get(name, {})
                providers[name] = LLMProviderDetail(
                    name=name,
                    display_name=PROVIDER_DISPLAY_NAMES.get(name, name.title()),
                    enabled=is_in_chain,
                    connected=hs.get("health", "unknown") in ("healthy", "HEALTHY"),
                    has_api_key=has_api_key,
                    state=state,
                    models=ps.get("models", []),
                    selected_model=ps.get("selected_model"),
                    available_models=ps.get("available_models", []),
                    selected_model_priced=ps.get("selected_model_priced"),
                    health=hs.get("health", "unknown"),
                    avg_latency_ms=hs.get("avg_latency_ms", 0.0),
                    **choices,
                )
            else:
                # Provider exists in schema but not initialized — still show available models
                providers[name] = LLMProviderDetail(
                    name=name,
                    display_name=PROVIDER_DISPLAY_NAMES.get(name, name.title()),
                    enabled=False,
                    connected=False,
                    has_api_key=has_api_key,
                    state=state,
                    models=[],
                    selected_model=None,
                    available_models=registry.get_available_models_for(name),
                    health="not_initialized",
                    **choices,
                )

        primary = fallback_chain[0] if fallback_chain else "none"

        # Per-setting provenance ('admin-override' vs 'env-default') — what lets
        # the admin dashboard show which source is active (the "two silent
        # sources of truth" fix). Computed in the config layer so the API route
        # stays free of infrastructure imports (architecture boundary).
        from faultmaven.config.llm_config_overrides import get_config_source_map

        config_sources, retired_keys = await get_config_source_map(is_cloud)

        # Per-role routing (#1206). `primary_provider` above is the anchor and
        # describes only the roles that follow it: a role set to a provider of
        # its own stays put when the anchor moves, so a page carrying the
        # anchor alone omits load-bearing routing.
        # `provider_status` (not the fallback chain) is the reachability
        # question, because that is the set `route_request` checks a
        # provider_override against — a pinned role is legitimately off-chain.
        from faultmaven.config.role_routing import resolve_role_routing

        # Mapped field by field rather than by **vars(): pydantic ignores
        # unknown keyword arguments, so a field added to ResolvedRole and not
        # to the response model would be dropped without a word.
        role_routing = [
            LLMRoleRouting(
                role=resolved.role,
                provider=resolved.provider,
                model=resolved.model,
                provider_source=resolved.provider_source,
                model_source=resolved.model_source,
                provider_key=resolved.provider_key,
                model_key=resolved.model_key,
                provider_initialized=resolved.provider_initialized,
                model_listed=resolved.model_listed,
            )
            for resolved in resolve_role_routing(
                settings.llm,
                config_sources=config_sources,
                initialized_providers=provider_status.keys(),
            )
        ]

        return LLMConfigResponse(
            deployment=deployment,
            config_readonly=config_readonly,
            primary_provider=primary,
            strict_mode=strict_mode,
            fallback_chain=fallback_chain,
            providers=providers,
            role_routing=role_routing,
            config_sources=config_sources,
            retired_stored_keys=retired_keys,
            timestamp=datetime.now(timezone.utc),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get LLM config: {exception_log_name(e)}", exc_info=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get LLM configuration",
        )


@router.put("/llm/config", response_model=LLMConfigUpdateResponse)
async def update_llm_config(
    request: LLMConfigUpdateRequest,
    current_user: AuthenticatedUser = Depends(require_platform_admin),
    llm_provider=Depends(get_llm_provider),
) -> LLMConfigUpdateResponse:
    """Update LLM provider configuration.

    Persists configuration changes to the database as overrides that take
    precedence over environment variables. After saving, the settings
    singleton and provider registry are reset so changes take effect
    immediately without a restart.

    Accepts partial updates — only provided fields are changed.

    Returns:
        LLMConfigUpdateResponse with list of updated keys

    Raises:
        401 Unauthorized: No valid JWT token
        403 Forbidden: Standalone deployment (config is read-only)
        422 Unprocessable Entity: Invalid provider name, or a configuration
            the server would refuse to start with
        503 Service Unavailable: LLM provider not initialized
    """
    if not llm_provider:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM provider not initialized",
        )

    # Standalone: config is read-only (managed via .env). Cloud manages config in the DB.
    from faultmaven.config.settings import get_settings as _get_settings

    _settings = _get_settings()
    if not _settings.is_cloud:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Configuration is read-only in standalone deployment. Edit the .env file and restart the server.",
        )

    try:
        from faultmaven.config.llm_config_overrides import (
            save_and_reload,
            stored_chat_provider,
        )
        from faultmaven.config.llm_gates import LLMConfigurationRefused

        registry = llm_provider.registry
        valid_names = registry.get_all_provider_names()
        overrides: dict[str, str] = {}
        chat_now = await stored_chat_provider()

        # Validate and collect overrides
        if request.primary_provider is not None:
            if request.primary_provider not in valid_names:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown provider: '{request.primary_provider}'. "
                    f"Valid providers: {', '.join(valid_names)}",
                )
            # A provider switch also clears the stored chat model: a blank one
            # is the new provider's default, where CHAT_MODEL from the
            # environment would name the old provider's model (#3436).
            overrides["chat_provider"] = request.primary_provider
            if request.primary_provider != chat_now:
                overrides["chat_model"] = ""

        if request.api_key is not None and request.provider_name is not None:
            if request.provider_name not in valid_names:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown provider: '{request.provider_name}'",
                )
            # The settings field the provider's key lives in, from the
            # registry — the same resolution the override applier and the
            # startup gate use (AZURE_API_KEY -> azure_api_key).
            from faultmaven.config.llm_validation import api_key_field

            mapping = api_key_field(request.provider_name)
            key_field = mapping[0] if mapping else f"{request.provider_name}_api_key"
            overrides[key_field] = request.api_key

        if request.model is not None and request.provider_name is not None:
            if request.provider_name not in valid_names:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown provider: '{request.provider_name}'",
                )
            chat_after = request.primary_provider or chat_now
            if request.provider_name != chat_after:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"A model is set for '{request.provider_name}' only as "
                        f"the chat provider's: a model belongs to a role, set "
                        f"by <ROLE>_PROVIDER and <ROLE>_MODEL."
                    ),
                )

            # Refuse a model that cannot serve the investigation engine's response
            # schemas. The startup gate (validate_structured_output_capacity)
            # covers boot, but this endpoint hot-reloads config afterwards, so
            # without the same check here an operator can swap in a model the
            # engine cannot drive and the deployment only discovers it several
            # turns into the next live investigation. 422 at the point of change
            # is the whole difference.
            # Reached through the injected ``llm_provider`` (same ``registry``
            # already used for ``valid_names`` above) rather than importing the
            # provider registry directly — the API layer must not import from
            # infrastructure, and a direct import trips the api-layer boundary
            # test even though it satisfies the import-linter contracts.
            provider_obj = None
            try:
                provider_obj = registry.get_provider(request.provider_name)
            except Exception as exc:  # provider unavailable — cannot judge
                logger.debug(
                    "Skipping schema-capacity check for %s/%s: %s",
                    request.provider_name,
                    request.model,
                    exception_log_name(exc),
                )
            probe = getattr(provider_obj, "supports_engine_response_schemas", None)
            # Fails OPEN when capacity is unknown, matching the startup gate: an
            # unmeasured model is never refused on speculation.
            if probe is not None and not probe(request.model):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Model '{request.model}' cannot serve the investigation "
                        f"engine's response schemas: it accepts small schemas and "
                        f"rejects the larger per-stage ones, so investigations "
                        f"would advance a few turns and then fail every remaining "
                        f"turn. Choose a model with a larger constrained-decoding "
                        f"budget."
                    ),
                )

            overrides["chat_model"] = request.model

        if not overrides:
            return LLMConfigUpdateResponse(
                updated_keys=[],
                message="No changes requested",
                timestamp=datetime.now(timezone.utc),
            )

        # Persist to DB and hot-reload. What the next start would refuse is not
        # stored (#3434).
        try:
            not_applied = await save_and_reload(overrides, user_id=current_user.user_id)
        except LLMConfigurationRefused as refusal:
            raise HTTPException(status_code=422, detail=str(refusal)) from refusal

        # Mask API key names in response (don't reveal which key was set)
        safe_keys = [
            (
                k
                if not k.endswith("_api_key")
                else k.replace("_api_key", "_api_key_updated")
            )
            for k in overrides.keys()
        ]

        return LLMConfigUpdateResponse(
            updated_keys=safe_keys,
            message=(
                "Configuration updated and applied"
                if not_applied is None
                else f"Configuration stored; this replica did not apply it: "
                f"{not_applied}"
            ),
            timestamp=datetime.now(timezone.utc),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to update LLM config: {exception_log_name(e)}", exc_info=e
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update LLM configuration",
        )


@router.post("/llm/config/test", response_model=LLMConnectionTestResponse)
async def check_llm_connection(
    request: LLMConnectionTestRequest,
    current_user: AuthenticatedUser = Depends(require_platform_admin),
    llm_provider=Depends(get_llm_provider),
) -> LLMConnectionTestResponse:
    """Test connectivity to a specific LLM provider.

    Sends a minimal prompt to the specified provider to verify that:
    1. The API key is valid
    2. The provider endpoint is reachable
    3. The configured model responds

    This does NOT use the fallback chain — it tests the specific provider directly.

    Returns:
        LLMConnectionTestResponse with connectivity result and latency

    Raises:
        401 Unauthorized: No valid JWT token
        422 Unprocessable Entity: Unknown provider name
        503 Service Unavailable: LLM provider not initialized
    """
    if not llm_provider:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM provider not initialized",
        )

    provider_name = request.provider.lower()

    try:
        registry = llm_provider.registry
        valid_names = registry.get_all_provider_names()

        if provider_name not in valid_names:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown provider: '{provider_name}'. "
                f"Valid providers: {', '.join(valid_names)}",
            )

        registry = llm_provider.registry
        provider = registry.get_provider(provider_name)

        # In strict mode the provider may not be in the active set even though
        # an API key exists.  Fall back to creating a temporary instance.
        if provider is None:
            provider = registry.create_provider_for_test(provider_name)

        if provider is None:
            display = PROVIDER_DISPLAY_NAMES.get(provider_name, provider_name)
            from faultmaven.config.settings import get_settings

            missing = (
                missing_required_vars(get_settings().llm, provider_name)
                if provider_name != "local"
                else []
            )
            return LLMConnectionTestResponse(
                provider=provider_name,
                connected=False,
                error_message=(
                    f"{display} is not configured: set {', '.join(missing)}, "
                    "then test the connection."
                    if missing
                    else f"No API key configured for {display}. "
                    "Add an API key first, then test the connection."
                ),
                timestamp=datetime.now(timezone.utc),
            )

        # Send a minimal test prompt directly to the provider
        start_time = time.monotonic()
        response = await registry.send_connection_check(provider)
        elapsed_ms = int((time.monotonic() - start_time) * 1000)

        return LLMConnectionTestResponse(
            provider=provider_name,
            connected=True,
            response_time_ms=elapsed_ms,
            model_used=response.model if hasattr(response, "model") else None,
            timestamp=datetime.now(timezone.utc),
        )

    except HTTPException:
        raise
    except RawModelContentRefused:
        # A refusal is answered by its own handler: 500 SERVICE_ERROR (#1998).
        raise
    except Exception as e:
        elapsed_ms = (
            int((time.monotonic() - start_time) * 1000) if "start_time" in dir() else 0
        )
        logger.warning(
            f"Connection test failed for {provider_name}: {exception_log_name(e)}"
        )
        return LLMConnectionTestResponse(
            provider=provider_name,
            connected=False,
            response_time_ms=elapsed_ms,
            # The exception's CLASS, never its message. A 200 body, but the
            # same leak as a 5xx ``detail`` when it carries the message: the
            # arm is a broad ``except`` and the text is whatever the provider
            # SDK threw — a request URL, a proxy ``host:port``, an upstream
            # body.
            #
            # The class name is safe for a different reason than "it is
            # short": it is a literal in the SDK's source, chosen at import
            # time, and is never assembled from anything the request touched.
            # No URL, host, key fragment or upstream body can reach it.
            #
            # It is also the part a caller acts on, which is why this is not
            # simply redacted. The Dashboard's LLM Config page renders
            # ``error_message`` verbatim
            # (``faultmaven-dashboard/src/components/ProviderCard.tsx:293``)
            # and has no other diagnostic channel for a failed test, so a
            # boolean-equivalent string makes a wrong key, a wrong base URL, a
            # rate limit and a DNS failure render identically on the one
            # endpoint whose entire purpose is to say which. The WARNING line
            # below is not a substitute: on Kubernetes it rolls out of
            # ``kubectl logs``, and the admin at the console is usually not
            # the operator at the logs.
            #
            # `tests/unit/api/test_api_surface_error_text_not_echoed.py`
            # reports this site — its analysis cannot know `type` is safe —
            # and carries it as an allowlist entry with this reasoning.
            error_message=f"Connection test failed ({type(e).__name__})",
            timestamp=datetime.now(timezone.utc),
        )


def _rate_limiting_installed(app) -> bool:
    """Whether this app is actually rate limiting, read off the middleware stack.

    The only honest answer to "is rate limiting on?" is whether
    ``RateLimitMiddleware`` is in the stack, so that is what is asked. Every
    cheaper proxy for it has been wrong in production:

    * ``settings.security.rate_limit_enabled`` — the field this replaces
      (fm#985 item 16) — was read by no enforcement path at all. It reported
      *disabled* under ``CONFIG_PRESET=local``, which used to set
      ``RATE_LIMIT_ENABLED=false`` while the ``development`` *protection* preset
      it selects rate limits regardless; and it reported *enabled* under
      ``SKIP_SERVICE_CHECKS=True``, which at the time installed no protection
      middleware whatsoever — fm#990 has since removed that gate, so the flag
      no longer affects what is installed. Wrong in both directions, and never
      right except by accident.
    * ``settings.protection`` — that is PII redaction, a different subsystem.
    * the dict ``setup_protection_middleware`` returns — a record of what
      setup *intended*, logged and kept nowhere, and absent entirely on the
      paths that skip or fail setup.

    ``user_middleware`` cannot disagree with what is installed, because it is
    what Starlette builds the stack from. ``main.py``'s CORS-outermost guard
    reads it the same way.

    "Installed" is the claim, and it is the whole claim: an installed limiter
    that is degrading on a Redis outage still counts as on. That is a transient
    condition, it is reported per-request in the response headers, and
    production pins fail-closed anyway — none of which a deployment-status field
    should try to average into a boolean.
    """
    from faultmaven.api.middleware import RateLimitMiddleware

    return any(
        middleware.cls is RateLimitMiddleware
        for middleware in getattr(app, "user_middleware", [])
    )


def _installed_bypass_headers(app) -> Optional[List[str]]:
    """Header names that skip rate limiting on this app, read off the stack.

    ``None`` means no ``RateLimitMiddleware`` is installed at all — a different
    state from "installed and honouring nothing", and the caller reports it as
    the worse of the two rather than folding them together.

    Read from the ``ProtectionSettings`` the middleware was actually installed
    with, for the reason ``_rate_limiting_installed`` gives about the dict
    ``setup_protection_middleware`` returns: it records what setup *intended*
    and is absent on the paths that skip or fail setup. ``user_middleware``
    holds the kwargs Starlette will build the stack from, so it cannot disagree
    with what runs — and it is readable without starting the app, which
    ``app.middleware_stack`` is not.

    Not derived from ``PROTECTION_PROFILE``: the question an operator is asking
    here is "can someone switch my rate limiter off with a header", and the
    only honest answer is the header list the limiter is holding.
    """
    from faultmaven.api.middleware import RateLimitMiddleware

    headers: Optional[List[str]] = None
    for middleware in getattr(app, "user_middleware", []):
        if middleware.cls is not RateLimitMiddleware:
            continue
        installed = getattr(middleware, "kwargs", {}).get("settings", None)
        names = list(getattr(installed, "protection_bypass_headers", []) or [])
        headers = names if headers is None else headers + names
    return headers


def _installed_fail_open_on_redis_error(app) -> Optional[bool]:
    """Does the installed limiter fail OPEN when Redis is unreachable?

    ``None`` means the policy could not be read — **not** that no limiter is
    installed. Whether one is installed is a separate question with its own
    reader, and the caller asks it there: the first draft of this function
    folded the two together and returned ``None`` for both, so a limiter whose
    settings object did not carry the attribute was reported to the operator as
    *"no rate limiter is installed on this process"* while the sibling field
    ``request_protection_hardened``, reading the same stack, reported it
    present. Two adjacent fields on one response disagreeing about whether a
    limiter exists is worse than either answer alone, and this is the only
    surface where the degrade posture is readable at all.

    Read off the ``ProtectionSettings`` the middleware was installed with, not
    from ``PROTECTION_PROFILE`` or ``PROTECTION_RATE_LIMIT_FAIL_OPEN``, for the
    reason ``_rate_limiting_installed`` gives: a key states an intention and
    this states what is running. Three things can make them differ — the
    ``cloud`` profile has the opposite default, a caller-supplied ``ProtectionSettings``
    bypasses both, and the profile itself is resolved from two inputs
    (``PROTECTION_PROFILE`` and ``DEPLOYMENT_MODE``) that an operator reading
    one of them cannot combine by eye.

    Reported because fm#1566 moved this posture onto a new axis and the owner's
    standing requirement for such a move is that the running answer be
    readable: a degrade policy that can only be inferred from configuration is
    the "manifests say configured, not happening" shape. It also decides more
    than refusal — the same flag feeds ``RedisRateLimiter.fallback_enabled``,
    so fail-closed removes the per-replica FakeRedis stand-in rung.
    """
    from faultmaven.api.middleware import RateLimitMiddleware

    policy: Optional[bool] = None
    for middleware in getattr(app, "user_middleware", []):
        if middleware.cls is not RateLimitMiddleware:
            continue
        installed = getattr(middleware, "kwargs", {}).get("settings", None)
        value = getattr(installed, "fail_open_on_redis_error", None)
        if value is None:
            continue
        # Any installed limiter that fails CLOSED makes the deployment's answer
        # "closed": the strictest installed policy is the one a request meets.
        policy = bool(value) if policy is None else (policy and bool(value))
    return policy


def _degrade_posture_description(
    fail_open: Optional[bool], limiter_installed: bool
) -> str:
    """One sentence naming the degrade posture and what it costs.

    ``limiter_installed`` comes from ``_installed_bypass_headers``' own answer
    rather than from ``fail_open`` being ``None``, so this field and
    ``request_protection_hardened`` cannot disagree about whether a limiter
    exists — they are the same observation, read once.
    """
    if not limiter_installed:
        return (
            "No rate limiter is installed on this process, so there is no "
            "degrade policy to report."
        )
    if fail_open is None:
        return (
            "A rate limiter is installed, but the degrade policy could not be "
            "read off it — treat this as unknown rather than as fail-closed. "
            "No preset produces this; it means a caller supplied a settings "
            "object without a fail_open_on_redis_error."
        )
    if fail_open:
        return (
            "On a Redis outage the limiter falls back to an in-process "
            "FakeRedis stand-in, which still enforces every limit but PER "
            "REPLICA; requests are served rather than refused."
        )
    return (
        "On a Redis outage the limiter refuses: the per-replica FakeRedis "
        "stand-in is disabled and requests are answered 503 (liveness and "
        "readiness probes are exempt)."
    )


def _bypass_posture_description(headers: Optional[List[str]]) -> str:
    """One sentence naming the state, including the headers when there are any.

    The names are safe to print and worth printing: they are the thing an
    operator has to go and remove, and they are not secrets — the whole defect
    is that anyone can send them.
    """
    if headers is None:
        return (
            "No rate limiter is installed on this process, so there is no "
            "request protection to harden."
        )
    if headers:
        return (
            "The installed rate limiter is SKIPPED outright for any request "
            "carrying " + ", ".join(headers) + " — presence alone, no value required."
        )
    return "No header skips the installed rate limiter: every request is metered."


def _kb_prefetch_is_effective(app, settings) -> bool:
    """Does the KB PUSH actually happen on this process? (fm#1360)

    Two conditions, and the second is the one a settings read cannot see.
    ``KB_PREFETCH_ENABLED`` is the policy; a composed knowledge service is the
    capability. ``MilestoneEngine._prefetch_kb_context`` returns immediately on
    ``not self.knowledge_service``, and since #899 the container returns
    ``None`` rather than a fabricating stub — so a self-hosted process with no
    knowledge base pushes nothing however the flag is set, and reporting the
    flag alone would tell that operator the opposite of what is happening.

    The engine's collaborator and ``app.state.knowledge_service`` are the same
    object from the same container call (``container.get_knowledge_service()``
    is assigned to both in the composition root), so this reads the running
    process rather than a proxy for it.
    """
    if not getattr(settings.knowledge, "kb_prefetch_enabled", False):
        return False
    return getattr(getattr(app, "state", None), "knowledge_service", None) is not None


def _debug_endpoints_are_mounted(app) -> bool:
    """Does this process SERVE the ``/debug`` router? (#1493)

    A security-relevant deployment fact, because ``_is_debug_enabled()`` is a
    DISJUNCTION — ``env == development OR enable_debug_endpoints`` — so
    ``ENABLE_DEBUG_ENDPOINTS=true`` mounts the router in staging and production
    too. Until this was reported, an operator auditing a production cluster
    could not tell a deployment with the flag set from one without it, short of
    probing ``/debug/config`` and telling 401 from 404. The only account of it
    was a startup log line, and a startup log is not an observable: it has
    rolled out of ``kubectl logs`` on any pod that has been up a while, so
    "grep for it" returns empty on a healthy deployment.

    Reads the ROUTE TABLE. The first version read a flag written by the branch
    of ``main`` that does the mounting, which is wrong for a security
    observable in a way the two failure directions make plain: an app composed
    any other way — a test harness, a future composition root, anything that
    builds the router without going through that branch — reports ``false``
    while serving ``/debug/config``, and "no, that pod has no debug surface" is
    the answer that ends an audit early. Over-reporting would merely waste
    someone's time; this under-reports, which is the direction that costs.

    Recomputing ``_is_debug_enabled()`` was the other candidate and is also
    wrong: that reports the POLICY, and the question is what this process
    actually serves — the same distinction ``_kb_prefetch_is_effective`` makes
    next door.

    Mounted is not the same as exposed. Every route on the router requires an
    authenticated caller and the four operator diagnostics require the platform
    administrator role (#1474); this answers "is that surface present here",
    which is the question a deployment audit asks.
    """
    from faultmaven.api.route_enumeration import serves_path_prefix

    try:
        return serves_path_prefix(app, "/debug")
    except Exception:  # pragma: no cover - a report must not break the report
        logger.warning("Could not enumerate routes to report debug endpoints")
        return False


# ``FeatureStatus.enabled`` is documented as "Feature is active and usable", so
# every predicate below answers about EFFECT, never about intent. A setting is
# an instruction; whether the deployment carried it out is a different question,
# and it is the only one worth reporting here. Reporting the instruction back is
# what makes the next investigation expensive — the endpoint agrees with the
# operator's mental model and the capability is dead anyway (#1234).
#
# Each predicate is therefore sourced from the SAME expression the runtime
# decision reads, so the report and the behaviour cannot drift apart.


def _secret_value(candidate) -> str:
    """The string behind a ``SecretStr``-or-plain-string setting, or ``""``.

    One helper rather than the unwrap repeated per field, and deliberately the
    SAME shape ``WebSearchTool._auto_select_provider`` uses: it falls back to
    ``str(key)`` for a value that is not a ``SecretStr``, so a plain-string key
    composes a working provider. A ``has_api_key`` that insisted on
    ``get_secret_value`` reported the credential missing for exactly that
    deployment, contradicting the ``enabled: true`` sitting beside it.
    """
    if not candidate:
        return ""
    if hasattr(candidate, "get_secret_value"):
        return candidate.get_secret_value() or ""
    return str(candidate)


def _llm_tracing_is_effective() -> bool:
    """Will a traced call record a span?

    Delegates, and that is the whole point. The first attempt at this answered
    ``opik_enabled and OPIK_AVAILABLE``, which mirrors two of the trace
    configuration's gates and misses the third: with neither
    ``OPIK_USE_LOCAL`` nor ``OPIK_URL_OVERRIDE`` set it disables the SDK and
    returns, so an install that HAS the SDK and sets ``OPIK_ENABLED=true`` —
    the shape reached by flipping the documented knob and nothing else — traced
    nothing while this endpoint said it was tracing. That is #1234 surviving
    inside the fix for #1234, and it happened because the predicate re-derived
    an answer the tracing module already had.

    So the fact is recorded where it is known and read from here: the record
    ``opik_sdk.configure`` wrote. A new bail-out path there changes this answer
    by construction instead of requiring someone to notice this file.
    """
    from faultmaven.api.dependencies import llm_tracing_is_effective

    return llm_tracing_is_effective()


def _oauth_flow_is_mounted(app) -> bool:
    """Is the OAuth authorization endpoint actually served by this app?

    ``main.py`` mounts the OAuth router only when ``oauth_enabled``, so on a
    deployment without it there is no consent screen to skip and no authorize
    leg to reach — reading the setting would answer the same question one
    inference further from the fact, and the settings object here need not be
    the one the mount consulted. Asked of the running app for the same reason
    ``_rate_limiting_installed`` asks ``user_middleware``.

    Enumerated through ``iter_served_routes``, NOT by walking ``app.routes``.
    The OAuth router arrives via ``include_router``, and FastAPI 0.137.0 stopped
    copying an included router's routes into ``app.routes`` — it records one
    ``_IncludedRouter`` placeholder instead. A flat walk therefore cannot see
    this route on any FastAPI at or above that, and the feature reports
    DISABLED on a deployment where the consent skip works.

    It was flat, which is correct on the pinned ``fastapi==0.136.0`` and on
    nothing after it, so the suite could not tell. Measured on 0.141.1: the
    composed app exposes 25 paths to a flat walk and 144 operations through
    the flattener, and ``/auth/oauth/authorize`` is in the second set only.
    ``serves_path_prefix`` one screen up already reads the app this way; this
    predicate being the file's last flat walk is what made it the one that
    breaks. See ``api/route_enumeration`` — THE one place that gate lives.
    """
    from faultmaven.api.route_enumeration import iter_served_routes

    return any(
        served.path.endswith("/auth/oauth/authorize")
        for served in iter_served_routes(app)
    )


def _consent_skip_is_effective(app, settings) -> bool:
    """Does the shipped extension actually reach sign-in without a prompt?

    The feature is the OUTCOME named in its description, not one mechanism, and
    the authorize leg reaches that outcome two different ways
    (``modules/auth/api/oauth.py``):

    * ``oauth_require_consent`` is the outermost term — ``if
      settings.auth.oauth_require_consent and not first_party``. A deployment
      that turned consent off prompts nobody, so the outcome holds for every
      client. Reporting that state as *disabled* was a false negative of
      exactly the kind this endpoint is being fixed for.
    * otherwise the skip is the first-party path, which needs BOTH
      ``oauth_first_party_clients`` and ``oauth_first_party_redirect_patterns``
      non-empty (``_is_first_party`` requires a hit in each).

    And the first-party path is additionally unreachable unless the request
    survives ``validate_authorization_request``, which runs BEFORE
    ``_is_first_party`` and rejects a client absent from
    ``oauth_allowed_clients``. That containment is checkable — both are literal
    lists — and ``settings.py`` states the requirement, so it is checked.

    What is deliberately NOT checked is the matching requirement on redirects:
    every first-party pattern must also be admitted by
    ``oauth_redirect_uri_patterns``, and regex-admits-regex is not decidable.
    Naming the limit beats either pretending to check it or quietly dropping
    the clients half that CAN be checked.
    """
    if not _oauth_flow_is_mounted(app):
        return False

    auth = settings.auth
    if not getattr(auth, "oauth_require_consent", True):
        return True

    first_party_clients = set(getattr(auth, "oauth_first_party_clients", None) or [])
    if not first_party_clients:
        return False
    if not (getattr(auth, "oauth_first_party_redirect_patterns", None) or []):
        return False

    allowed_clients = set(getattr(auth, "oauth_allowed_clients", None) or [])
    return first_party_clients.issubset(allowed_clients)


def _composed_web_search_tool(app):
    """The web-search tool THIS PROCESS holds, or None."""
    return getattr(getattr(app, "state", None), "web_search_tool", None)


def _web_search_is_effective(app) -> bool:
    """Can the model actually search the web from this process?

    Reads the composed tool published by the composition root, not a fresh one
    built from settings. Settings answer "would a tool compose", which is a
    different question and wrong in the case that matters: when startup
    composition failed the model has no tool at all and a settings-derived
    report still says the capability is there.

    ``False`` therefore covers every way the registry declined — the knob is
    off, no provider key resolved, or construction raised — which is correct,
    because they have the same consequence for an investigation.
    """
    tool = _composed_web_search_tool(app)
    if tool is None:
        return False
    try:
        return bool(tool.is_available())
    except Exception as exc:  # pragma: no cover - a tool that cannot answer
        logger.debug(
            f"Composed web search tool could not report availability: {exception_log_name(exc)}"
        )
        return False


def _web_search_api_key_configured(settings) -> bool:
    """Is a credential configured for EITHER supported provider?

    A different question from whether the feature runs: it is what separates
    "you never set a key" from "your key is set and something downstream of it
    stopped this", which is the whole use of seeing it beside ``enabled``.

    Both providers count, and each is judged on its KEY alone. Conjoining
    Google's ``WEB_SEARCH_ENGINE_ID`` here reported the credential as missing
    on a deployment that had supplied one, and was asymmetric besides — Tavily
    was asked for a key and nothing more. The engine id is a completeness
    problem, and completeness is what ``enabled`` reports.
    """
    try:
        knowledge = getattr(settings, "knowledge", None)
        tools = getattr(settings, "tools", None)
        has_tavily = bool(_secret_value(getattr(knowledge, "tavily_api_key", None)))
        has_google = bool(_secret_value(getattr(tools, "web_search_api_key", None)))
        return has_tavily or has_google
    except Exception as exc:  # pragma: no cover - unreadable settings
        # Deliberately the same leniency as ``_web_search_is_effective``. The
        # two halves of one feature answering the same broken input
        # differently — one reporting False, the other raising into the
        # endpoint's handler and 500-ing the WHOLE report — is worse than
        # either behaviour on its own: a single unreadable field would take
        # down every other feature's status with it, on the endpoint operators
        # reach for when something is already wrong.
        #
        # ``getattr(..., None)`` does not cover this on its own; it swallows
        # AttributeError and nothing else.
        logger.debug(f"Web search credential probe failed: {exception_log_name(exc)}")
        return False


@router.get("/config/status", response_model=EnvConfigStatusResponse)
async def get_env_config_status(
    request: Request,
    current_user: AuthenticatedUser = Depends(require_platform_admin),
) -> EnvConfigStatusResponse:
    """Get environment configuration status (read-only).

    Returns the current deployment configuration including auth mode,
    storage backends, and security settings. This is informational only —
    configuration changes require editing environment variables and restarting.

    Returns:
        EnvConfigStatusResponse with current environment configuration

    Raises:
        401 Unauthorized: No valid JWT token
    """
    try:
        from faultmaven.config.settings import get_settings

        settings = get_settings()

        deployment = "cloud" if settings.is_cloud else "standalone"

        # Build feature status
        from faultmaven.api.models import FeatureStatus

        # Read once: the fields below describe the same installed limiter and
        # must not be able to disagree about it.
        bypass_headers = _installed_bypass_headers(request.app)
        fail_open_on_redis_error = _installed_fail_open_on_redis_error(request.app)

        # Only surface features that require user-provided configuration.
        # Core capabilities (interpreted search, semantic search) that work
        # automatically with the existing LLM are not shown.
        #
        # Every ``enabled`` below is an EFFECT, not a setting — see the
        # predicates above the endpoint.
        features = {
            "web_search": FeatureStatus(
                enabled=_web_search_is_effective(request.app),
                has_api_key=_web_search_api_key_configured(settings),
                description="Search technical websites during investigations",
                config_hint=(
                    "Set ENABLE_WEB_SEARCH=true with either TAVILY_API_KEY, or "
                    "WEB_SEARCH_API_KEY together with WEB_SEARCH_ENGINE_ID for "
                    "Google CSE"
                ),
            ),
            # The KB PUSH channel (fm#1360). Reported for the same reason the
            # consent skip below is: what an operator sees when it is off is
            # nothing — the model still answers, still cites runbooks it
            # fetched with kb_qa, and the only difference is a block missing
            # from a prompt nobody reads. "Off" and "on but retrieval matched
            # nothing" are indistinguishable from the outside, and the
            # per-turn telemetry cannot separate them either (both report
            # kb_prefetch_hits=0) — which is exactly why the deployment-level
            # fact belongs here.
            #
            # ``enabled`` is the runtime effect, not the knob (#1234): it
            # reports False on a process that has the flag set but no composed
            # knowledge service, which is a state the operator cannot read off
            # their own configuration.
            "kb_prefetch": FeatureStatus(
                enabled=_kb_prefetch_is_effective(request.app, settings),
                description=(
                    "Matched runbooks are pushed into the investigation prompt "
                    "at case transitions (the kb_qa tool is unaffected and "
                    "stays available to the model either way)"
                ),
                config_hint=(
                    "Set KB_PREFETCH_ENABLED=true|false. False with the "
                    "flag set means no knowledge service was composed for "
                    "this process — the KB is unavailable on both channels"
                ),
            ),
            # The mount, not the knob — see ``_debug_endpoints_are_mounted``.
            # Reported for every deployment rather than only when it is on,
            # because "absent from the report" and "reported false" are the same
            # thing to a human and very different things to an auditor.
            "debug_endpoints": FeatureStatus(
                enabled=_debug_endpoints_are_mounted(request.app),
                description=(
                    "The /debug router is mounted on this process (route "
                    "table, config summary, LLM provider status, health echo). "
                    "All four require the platform administrator role; the "
                    "causal-graph route requires an authenticated caller"
                ),
                config_hint=(
                    "Mounted automatically when ENVIRONMENT=development, and "
                    "in ANY environment — staging and production included — "
                    "when ENABLE_DEBUG_ENDPOINTS=true. On the shipped "
                    "development default the router mounts with the flag "
                    "unset, so clearing the flag removes the surface only "
                    "where ENVIRONMENT is staging or production"
                ),
            ),
            # The request-protection posture, reported because it is a
            # SECURITY posture on the default path and the failure is silent:
            # a deployment whose limiter honours X-Dev-Bypass looks exactly
            # like one that does not until somebody sends the header. Before
            # fm#985 item 15 that was every standalone quickstart, because
            # ENVIRONMENT is unset there and fell to the settings default
            # `development`.
            #
            # `enabled` is worded so that True is the safe state, unlike a
            # field called "bypass headers": an operator scanning the report
            # should not have to work out which way the boolean points.
            #
            # False with no limiter installed at all is deliberate, and it is
            # the same call `token_revocation_durable` makes for an absent
            # store: with nothing installed there is no protection to be
            # hardened, and a green field on an unprotected app is the worse
            # error. `rate_limit_enabled` above is where that state is named.
            "request_protection_hardened": FeatureStatus(
                enabled=(bypass_headers == []),
                description=_bypass_posture_description(bypass_headers),
                config_hint=(
                    "True when the installed rate limiter honours no bypass "
                    "header. The permissive preset — roomy limits plus "
                    "X-Dev-Bypass / X-Test-Bypass, whose mere presence skips "
                    "all rate limiting — is installed only by an explicit "
                    "PROTECTION_PROFILE=development on a box that also runs "
                    "ENVIRONMENT=development (or leaves it unset) and is not a "
                    "cloud deployment. No other value of ENVIRONMENT, no "
                    "deployment that sets nothing, and no deployment running "
                    "DEPLOYMENT_MODE=cloud can arm them — a cloud deployment "
                    "resolves to the 'cloud' profile however PROTECTION_PROFILE "
                    "is spelled"
                ),
            ),
            # The Redis degrade posture, reported for the reason fm#985 item
            # 15's ruling gave for the profile axis and fm#1566 inherits:
            # "a posture that cannot be read from the running system" is the
            # failure this campaign keeps finding. It is also the posture that
            # changed — before fm#1566 any ENVIRONMENT but `development` failed
            # closed; now only the `cloud` profile does.
            #
            # `enabled` is worded so True is the AVAILABILITY-preserving state
            # rather than the "safe" one, because unlike the bypass headers
            # there is no universally safe answer here: a single self-hosted
            # replica wants open (it recovers onto FakeRedis), a multi-replica
            # fleet wants closed (its degraded rung is per-replica and
            # therefore a floor, not a substitute). The description says which
            # one this deployment is running, in words.
            "request_protection_fails_open": FeatureStatus(
                enabled=bool(fail_open_on_redis_error),
                description=_degrade_posture_description(
                    fail_open_on_redis_error,
                    # The SAME observation the field above reports, not a
                    # second walk of the stack: ``_installed_bypass_headers``
                    # returns None iff no limiter is installed.
                    limiter_installed=bypass_headers is not None,
                ),
                config_hint=(
                    "Decided by the protection profile (fm#1566), not by "
                    "ENVIRONMENT: the 'cloud' profile — PROTECTION_PROFILE="
                    "cloud, or DEPLOYMENT_MODE=cloud — defaults to "
                    "fail-closed, 'hardened' (the self-hosted default) and "
                    "'development' to fail-open. An explicitly set "
                    "PROTECTION_RATE_LIMIT_FAIL_OPEN overrides the default on "
                    "any of the three"
                ),
            ),
            "llm_tracing": FeatureStatus(
                enabled=_llm_tracing_is_effective(),
                # True on OPIK_USE_LOCAL alone, deliberately: a self-hosted
                # Opik needs no key, so "the required credential is present"
                # is satisfied by having none to supply. The field answers
                # whether the operator still owes a credential, which is what
                # makes it useful beside a False `enabled` — and `enabled`
                # itself is where "is it actually working" is reported.
                has_api_key=bool(
                    _secret_value(getattr(settings.observability, "opik_api_key", None))
                    or getattr(settings.observability, "opik_use_local", False)
                ),
                description="Trace LLM calls for observability and debugging",
                config_hint=(
                    "Needs the SDK (pip install 'faultmaven[cloud]'), "
                    "OPIK_ENABLED=true, and a backend: OPIK_USE_LOCAL=true or "
                    "OPIK_URL_OVERRIDE. Enabling without a backend traces "
                    "nothing. OPIK_TRACK_DISABLE=true also suppresses spans. "
                    "Spans carry no prompt, response or exception text: "
                    "OPIK_CAPTURE_CONTENT=true is refused at startup until a "
                    "retention bound for the trace store exists"
                ),
            ),
            # Reported HERE, and this is the answer — deliberately not a
            # startup log line. What goes wrong on an unpinned deployment is
            # that nothing appears: the consent screen renders exactly as it
            # always did, so "inactive" is indistinguishable from "working"
            # from the outside. A startup-only line does not close that, since
            # it has rolled out of `kubectl logs` on any pod that has been up a
            # while — a runbook saying "grep for it" then returns empty on a
            # perfectly healthy deployment and teaches the wrong conclusion.
            #
            # Inactive is a CORRECT state for standalone and self-hosted, which
            # have no published extension id, so this reports rather than
            # degrading /health.
            "first_party_consent_skip": FeatureStatus(
                enabled=_consent_skip_is_effective(request.app, settings),
                description=(
                    "Shipped browser extension signs in without a consent "
                    "prompt (requires its published redirect to be pinned)"
                ),
                config_hint=(
                    "Requires OAUTH_ENABLED=true and "
                    "OAUTH_FIRST_PARTY_CLIENTS listed in OAUTH_ALLOWED_CLIENTS, "
                    "with OAUTH_FIRST_PARTY_REDIRECT_PATTERNS set to a JSON "
                    "list of regexes matching your published extension's "
                    "launchWebAuthFlow redirect, e.g. "
                    r'["^https://<id>\.chromiumapp\.org/?$"]'
                    " (also reported active when OAUTH_REQUIRE_CONSENT=false, "
                    "which prompts nobody)"
                ),
            ),
        }

        # Reported HERE for the same reason as the consent skip above: the failure is
        # silent. A deployment whose LLM timeout is too large for its turn
        # timeout looks fine until a provider hangs, and then every turn spends
        # its whole budget and answers with an opaque 504. The running ladder
        # now budgets against the deadline (#1278/#1292), so this reports a
        # DEGRADED retry policy rather than a broken one — the operator is
        # getting fewer provider attempts than their retry configuration says,
        # and no other signal says so.
        #
        # Deliberately NOT wrapped in a try/except. A defensive catch here would
        # make the field disappear from the response on any settings shape it
        # could not read, and a field that is simply absent reads as "nothing to
        # report" — which is the exact failure mode this entry exists to close.
        from faultmaven.config.retry_budget import describe_retry_ladder_budget

        # Two ladders, one verdict (#1294): a failure that spent its deadline
        # is retried less than one that did not, and the entry is true only
        # when both fit. One member, so the schema does not move.
        budget = describe_retry_ladder_budget(settings)
        hung, slow = budget.deadline_shaped, budget.status_shaped
        features["llm_retry_ladder_fits_turn_budget"] = FeatureStatus(
            enabled=budget.fits,
            description=(
                f"A hung or 504-answering LLM provider gets {hung.attempts} of "
                f"{hung.paid_attempts} attempts inside one retry ladder: that "
                f"ladder costs {hung.full_ladder_seconds:.0f}s (attempts plus "
                f"backoff), and a fresh turn's budget affords "
                f"{hung.afforded_seconds:.0f}s of it. A provider answering a "
                f"slow non-504 5xx gets {slow.attempts} of {slow.paid_attempts} "
                f"attempts: {slow.full_ladder_seconds:.0f}s, "
                f"{slow.afforded_seconds:.0f}s afforded, the bound on any mix "
                f"of failures the circuit breaker counts. A rate-limit 429 or a "
                f"cut or oversized request (the caller's to change) is not "
                f"counted, so a run with one in it can pay one more attempt, "
                f"which the turn budget refuses when it would not fit. On a turn with tools the tool loop's own attempt "
                f"comes first, outside the ladder, and the ladder counts the "
                f"deadline it spent, so a hung provider is not retried again "
                f"(#2319). Both ladders "
                f"keep {slow.commit_reserve_seconds:g}s back for the turn's "
                f"commit."
            ),
            config_hint=(
                "True when both retry ladders complete inside the turn "
                "deadline with the turn's commit reserve left over. False "
                "means LLM_REQUEST_TIMEOUT (or an entry in "
                "LLM_PROVIDER_TIMEOUT_OVERRIDES) is too large for "
                "AGENT_REQUEST_TIMEOUT (or AGENT_PROVIDER_TIMEOUT_OVERRIDES) "
                "for this provider — lower the first or raise the second. "
                "Turns stay honest either way: the ladder stops early with a "
                "503 rather than being cancelled into a 504."
            ),
        )

        # Whether thinking off reaches the model each role runs on (#3238). A
        # model with no measured control is sent none and may think through a
        # thinking-off request, which only shows up as cut answers and slow
        # turns. Reported here rather than only at boot: the boot line has
        # rolled out of the logs by the time anyone asks.
        from faultmaven.config.thinking_off import resolve_thinking_off

        # The registry the composition root built, reached as
        # ``get_llm_provider`` reaches the router (the API layer imports no
        # infrastructure).
        container = getattr(request.app.state, "di_container", None)
        registry = getattr(getattr(container, "llm_provider", None), "registry", None)
        verdict = (
            resolve_thinking_off(settings.llm, registry)
            if registry is not None
            else None
        )
        parts = []
        if verdict is None:
            parts.append("Cannot be checked: the provider registry is not built.")
        else:
            if verdict.undelivered:
                parts.append(
                    "Thinking off may not reach "
                    + "; ".join(entry.describe() for entry in verdict.undelivered)
                    + ": the provider has no measured thinking-off control for "
                    "the model and sends none, so the model may think through "
                    "a thinking-off request (every tool-less call), against "
                    "its output cap and the turn budget."
                )
            if verdict.unknown:
                parts.append(
                    "Cannot be checked for " + "; ".join(verdict.unknown) + "."
                )
            if verdict.delivered:
                parts.append(
                    "Every sending role on a Claude model (Anthropic, or an "
                    "anthropic/* route through OpenRouter) receives a "
                    "thinking-off control measured for it, or takes thinking "
                    "as opt-in. Other providers are not judged here."
                )
        features["llm_thinking_off_delivered"] = FeatureStatus(
            enabled=verdict is not None and verdict.delivered,
            description=" ".join(parts),
            config_hint=(
                "False names the roles and models. Move the role to a model "
                "listed in docs/reference/llm-model-capabilities.md "
                '§"What thinking off sends", or measure the model\'s control '
                "and add it to the adapter's table."
            ),
        )

        # Whether a tool call under adaptive thinking carries an effort
        # measured for its model (#3243). One with none runs the model's
        # default effort, bounded only by max_tokens: measured on sonnet-5-5
        # and opus-5-5, that cut the answer on most calls.
        from faultmaven.config.thinking_off import resolve_adaptive_effort

        effort = (
            resolve_adaptive_effort(settings.llm, registry)
            if registry is not None
            else None
        )
        parts = []
        if effort is None:
            parts.append("Cannot be checked: the provider registry is not built.")
        else:
            if effort.undelivered:
                parts.append(
                    "Adaptive thinking is sent with no effort to "
                    + "; ".join(entry.describe() for entry in effort.undelivered)
                    + ": none is measured for the model, so its thinking on a "
                    "tool call is bounded only by max_tokens and can cut the "
                    "answer there; the doubled-cap retry runs only where it "
                    "fits the turn."
                )
            if effort.unknown:
                parts.append("Cannot be checked for " + "; ".join(effort.unknown) + ".")
            if effort.delivered:
                parts.append(
                    "Wherever adaptive thinking is sent on a tool call (chat, "
                    "investigation, structured output), an effort measured for "
                    "the model goes with it. Where the mode is off, whether "
                    "thinking is off is llm_thinking_off_delivered's answer. "
                    "Other providers are not judged here."
                )
        features["llm_adaptive_effort_measured"] = FeatureStatus(
            enabled=effort is not None and effort.delivered,
            description=" ".join(parts),
            config_hint=(
                "False names the roles and models. Move the role to a model "
                "with a measured effort (docs/reference/llm-model-capabilities"
                '.md, §"Anthropic request shape", "What adaptive sends"), '
                "measure one and add it to the adapter's table, or set "
                "ANTHROPIC_THINKING_MODE=off where llm_thinking_off_delivered "
                "is true."
            ),
        )

        # Whether every role runs a model its provider's list in the model spec
        # names (#3435). Open catalogues list only what a spec file adds.
        from faultmaven.config.role_routing import describe_unlisted, unlisted_models

        unlisted = unlisted_models(settings.llm)
        parts = []
        if unlisted:
            parts.append(
                "Not in the provider's list in the model spec file: "
                + "; ".join(
                    describe_unlisted(p, m, r) for (p, m), r in unlisted.items()
                )
                + ". The dashboard picker does not offer these models, and "
                "their price and context window may be unknown."
            )
        else:
            parts.append(
                "Every role's model is in its provider's list in the model "
                "spec file, or on an open catalogue."
            )
        parts.append(
            "A model on an open catalogue (azure, openrouter, local) that no "
            "spec file lists is not checked."
        )
        features["llm_models_listed"] = FeatureStatus(
            enabled=not unlisted,
            description=" ".join(parts),
            config_hint=(
                "False names the roles and models. List the model in an "
                "operator spec file (LLM_MODEL_SPEC_FILE), or choose a listed "
                "model."
            ),
        )

        # Whether this replica serves the stored LLM configuration: a reload
        # it refused keeps the previous one (#3436, R11, #3054).
        from faultmaven.config.llm_config_overrides import reload_refusal

        refused = reload_refusal()
        features["llm_config_reload_applied"] = FeatureStatus(
            enabled=refused is None,
            description=(
                "This replica serves the stored LLM configuration."
                if refused is None
                else f"This replica refused to reload the LLM configuration at "
                f"{refused.at.isoformat()} and still serves the previous one: "
                f"{refused.reason}"
            ),
            config_hint=(
                "Answered by the replica that served this request. Fix a named "
                "stored setting from the dashboard, or remove it with "
                "`fm-llm-overrides --reset KEY --yes`. A reason naming the "
                "environment is fixed in the environment, then the replica "
                "restarted."
            ),
        )

        # Whether a revocation survives a restart HERE (#828). Read off the
        # store this process actually resolved, not off DEPLOYMENT_MODE: the
        # composition root is what decides, and an operator cannot see which
        # class it built. Absent store => False, which is the honest answer —
        # with no store there is no revocation at all (#767).
        #
        # A startup log line would not do: it rolls out of `kubectl logs`, and
        # the question ("are the revocations I issued during that incident
        # still in force after the pod restarted?") is asked long afterwards.
        from faultmaven.config.revocation_storage import probe_revocation_storage
        from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
            SqlTokenRevocationStore,
        )

        revocation_store = getattr(request.app.state, "token_revocation_store", None)
        store_name = (
            type(revocation_store).__name__ if revocation_store is not None else None
        )
        # ``is not None``, not truthiness: a store defining ``__len__`` and
        # currently empty would otherwise report "none" while ``isinstance``
        # below reported it durable — two fields disagreeing about whether a
        # store exists (#828 delta review).
        #
        # ``isinstance``, not a class-NAME comparison: the likeliest third store
        # is a subclass of a shipped one, and a name check would report such a
        # store as non-durable, with a hint telling the operator revocation is
        # unenforceable on a deployment where it is fine.
        is_database_store = isinstance(revocation_store, SqlTokenRevocationStore)

        # And then PROBE it. Being the database store is necessary, not
        # sufficient: on a standalone deployment upgraded rather than wiped,
        # `token_revocations` does not exist and every read raises — which
        # since #1478 means every authenticated request is refused 503 rather
        # than silently accepted. Deciding this field by type alone reported
        # `enabled=true` with "…survive an API restart" on exactly that
        # deployment — the wrong answer in the one state where the question is
        # urgent.
        #
        # Live rather than cached at startup: the field answers "are my
        # revocations in force NOW", and a value cached at boot would keep
        # saying yes after the table was dropped. One indexed read on an admin
        # endpoint, which is not the request path.
        storage_fault = (
            await probe_revocation_storage(revocation_store)
            if revocation_store is not None
            else None
        )
        durable = is_database_store and storage_fault is None

        if revocation_store is None:
            detail = (
                "No revocation store was composed, so revocation is "
                "unenforceable — not merely non-durable (#767)."
            )
        elif storage_fault is not None:
            # The exception TYPE and a fixed sentence — never the driver's
            # message. SQLAlchemy's carries the full statement and its bound
            # parameters, and an API response body is not where a schema and
            # live parameter values belong (#828 delta review). The detail is
            # logged by the probe, which is where an operator can read it.
            detail = (
                "The store cannot read its storage, so revocation is NOT in "
                f"force ({storage_fault.kind}); see the server log for the "
                "driver error. If this deployment was upgraded rather than "
                "re-provisioned, the token_revocations table is missing and "
                "`alembic upgrade head` will not create it — re-provision the "
                "database (delete data/faultmaven.db on SQLite; DROP + CREATE "
                "+ migrate on PostgreSQL)."
            )
        elif is_database_store:
            detail = (
                "Revoked tokens and per-user watermarks are held in the "
                "token_revocations table and survive an API restart."
            )
        else:
            detail = "Revocation state is held in the cache."

        features["token_revocation_durable"] = FeatureStatus(
            enabled=durable,
            description=f"Revocation store: {store_name or 'none'}. {detail}",
            config_hint=(
                "True when revocations outlive the API process AND the store "
                "can read its storage. Standalone resolves the durable "
                "database store. Cloud reports False and is correct to: its "
                "Redis is an external service that outlives the pod, and it is "
                "the only store read on the authenticated request path. False "
                "on a STANDALONE deployment means revocation is not in force — "
                "either no store was composed, or its table is missing because "
                "the deployment was upgraded rather than re-provisioned. Note "
                "`fm-wipe-deployment --wipe` does NOT fix that: it covers "
                "vectors, object storage and Redis, not the database (#828)."
            ),
        )

        # Whether LLM spend is being persisted (#1764), read off the ledger
        # the composition root installed and a live read of its tables.
        from faultmaven.api.dependencies import llm_usage_metering_status

        features["llm_usage_metering"] = await llm_usage_metering_status()

        # The TLS root set this worker's clients verify against (#2692), read
        # from its environment and the files it names, off the event loop.
        from faultmaven.config.tls_root_set import root_set_status

        root_set = await asyncio.to_thread(root_set_status)
        count = root_set.certificates
        features["tls_root_set"] = FeatureStatus(
            enabled=root_set.in_force,
            description=root_set.description,
            config_hint=(
                f"Certificates in the set: {'unknown' if count is None else count}. "
                "True when every TLS root variable names one file that holds "
                "exactly the OS CA bundle, plus TLS_EXTRA_CA_FILE when set, and "
                "SSL_CERT_DIR names no certificate. False means the process was "
                "not started through a launcher that applies the set (python -m "
                "faultmaven.server, an fm-* command), or the set or its sources "
                "changed since it started: restart."
            ),
        )

        # The three settings that bound self-service sign-up, at the values
        # this process is running with (fm#1320, fm#1324).
        #
        # Read off the settings object this request already resolved, so it is
        # the live configuration rather than anything captured at import — the
        # same discipline the enforcement paths keep
        # (``sso_login_service._jit_personal_tenant_enabled`` and
        # ``tenant_turn_cap._default_limit`` both read through
        # ``get_settings()`` at the point of use). That is not a live-reload
        # claim: ``get_settings()`` is a process singleton, so changing any of
        # the three still takes a restart.
        #
        # Here rather than in ``features`` because ``FeatureStatus`` cannot
        # carry a number and its ``enabled`` means something stricter — see
        # ``PersonalTenantLimitsStatus``.
        #
        # Deliberately NOT wrapped in a try/except, for the reason the retry
        # ladder above states: a defensive catch would drop the block from the
        # response on a settings shape it could not read, and a field that is
        # simply absent reads as "nothing to report", which is the exact
        # failure this exists to close.
        personal_tenant_limits = PersonalTenantLimitsStatus(
            sso_jit_personal_tenant_enabled=(
                settings.auth.sso_jit_personal_tenant_enabled
            ),
            sso_jit_personal_tenant_max_per_hour=(
                settings.auth.sso_jit_personal_tenant_max_per_hour
            ),
            tenant_daily_turn_cap=settings.agent.tenant_daily_turn_cap,
        )

        # The turn's time bounds, from the one resolver the turn route and
        # ``GET /api/v1/meta/capabilities`` read (#1905), so the operator sees
        # the numbers clients are told, for the chat provider in force now.
        from faultmaven.config.turn_ceiling import resolve_turn_ceiling

        turn_ceiling = resolve_turn_ceiling(settings)
        turn_timing = TurnTimingStatus(
            chat_provider=turn_ceiling.provider,
            turn_ceiling_seconds=turn_ceiling.ceiling_seconds,
            turn_response_bound_seconds=turn_ceiling.response_bound_seconds,
        )

        # The budget a turn's first prompt build is sized to, resolved by the
        # function the engine sizes with, so it never shows a ceiling the
        # engine does not apply (#3411).
        from faultmaven.utils.model_context import (
            prompt_sizing_identity,
            resolve_model_budget,
        )

        resolved = resolve_model_budget(
            *prompt_sizing_identity(getattr(request.app.state, "llm_provider", None))
        )
        prompt_budget = PromptBudgetStatus(
            configured_target_tokens=settings.model_context.prompt_target_tokens,
            target_tokens=resolved.prompt_target,
            hard_ceiling_tokens=resolved.prompt_budget,
            window_known=resolved.window_known,
        )

        # Storage backends: each read from the live object this process serves
        # with, never from settings — a setting is only a claim about what was
        # built, and every one of these has a path where the two differ.
        from faultmaven.api.dependencies import (
            database_backend_name,
            database_timeouts_status,
            session_storage_backend_name,
            vector_storage_backend_name,
        )

        # Database: the dialect of the engine ``get_engine`` built. Not
        # ``alembic.ini``: its ``sqlalchemy.url`` is a SQLite placeholder that
        # ``alembic/env.py`` replaces with ``DATABASE_URL``, so reading it
        # reported "sqlite" on every deployment that ships the file.
        db_backend = database_backend_name()

        # The bounds on a database that stops answering (#2280), read from the
        # engine and the revocation store this process built: a setting is
        # only a claim about either.
        database_timeouts = database_timeouts_status(
            revocation_store.read_timeout_seconds if is_database_store else None
        )

        # Vector storage: whether the KB and evidence clients the container built
        # (published on ``app.state`` by the composition root) talk to a ChromaDB
        # server or a local tree. Not ``VECTOR_STORAGE_TYPE`` plus a
        # ``chroma.sqlite3`` probe: a configured server can fall back to a local
        # client on standalone, and a stale local file says nothing about a
        # process talking HTTP.
        vector_storage = vector_storage_backend_name(
            getattr(request.app.state, "kb_chromadb_client", None),
            getattr(request.app.state, "evidence_chromadb_client", None),
        )

        # Session storage: the container's Redis client — the one the session
        # store is built with, set on ``app.state`` by the composition root. It
        # answers for sessions only: the rate limiter and config propagation can
        # hold clients of their own. Settings cannot answer this: a server named
        # by ``REDIS_HOST`` has no ``redis_url``, and standalone serves from the
        # in-process stand-in when its configured Redis is unusable.
        session_storage = session_storage_backend_name(
            getattr(request.app.state, "redis_client", None)
        )
        # The session TTL the built store applies, not the setting read again:
        # the setting said one thing while the store wrote every session for a
        # fixed 1800 s, and only the store could show it (#2301).
        session_ttl_seconds = getattr(
            getattr(request.app.state, "session_store", None),
            "session_ttl_seconds",
            None,
        )

        # The KB indexing window and this process's slot (#2055): a slot held
        # past an encode's time bound shows here (#2851 kills it there).
        from faultmaven.api.dependencies import knowledge_indexing_status

        knowledge_indexing = knowledge_indexing_status(
            settings.knowledge.index_request_window_seconds
        )

        # The jobs' memory caps beside the container's cgroup limit (#2921).
        from faultmaven.api.dependencies import container_memory_status

        container_memory = container_memory_status(settings)

        # The trace SDK's policy, and its client's state (#2616 part c, #2573).
        # The parked count is a SQLite read, so it runs off the loop.
        from faultmaven.api.dependencies import trace_backend_status

        trace_backend = await asyncio.to_thread(trace_backend_status)

        return EnvConfigStatusResponse(
            auth_mode=settings.auth.auth_mode,
            deployment=deployment,
            db_backend=db_backend,
            session_storage=session_storage,
            session_ttl_seconds=session_ttl_seconds,
            vector_storage=vector_storage,
            llm_provider=_routed_provider(
                getattr(request.app.state, "llm_provider", None)
            ),
            pii_redaction_enabled=settings.protection.protection_enabled,
            rate_limit_enabled=_rate_limiting_installed(request.app),
            features=features,
            prompt_budget=prompt_budget,
            turn_timing=turn_timing,
            personal_tenant_limits=personal_tenant_limits,
            database_timeouts=database_timeouts,
            knowledge_indexing=knowledge_indexing,
            container_memory=container_memory,
            trace_backend=trace_backend,
            timestamp=datetime.now(timezone.utc),
        )

    except Exception as e:
        logger.error(
            f"Failed to get env config status: {exception_log_name(e)}", exc_info=e
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get configuration status",
        )


def _routed_provider(llm_provider) -> str:
    """The provider routing tries first, as ``GET /admin/llm/config`` reports it.

    Read from the registry's chain, not from ``settings.llm.chat_provider``, which
    is only a claim about what routing was built from (#3434).
    """
    registry = getattr(llm_provider, "registry", None)
    chain = registry.get_fallback_chain() if registry is not None else []
    return chain[0] if chain else "not_set"


def _check_has_api_key(settings, provider_name: str) -> bool:
    """Check whether an API key is configured for a provider.

    The key value is NEVER returned — only a boolean for the response.
    Local provider always returns True (no key needed).
    """
    if provider_name == "local":
        return True

    from faultmaven.config.llm_validation import api_key_field

    mapping = api_key_field(provider_name)
    if mapping is None:
        return False
    attr_name = mapping[0]

    return bool(_secret_value(getattr(settings.llm, attr_name, None)))
