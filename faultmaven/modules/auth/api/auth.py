"""Authentication Routes

Purpose: FastAPI routes for authentication operations

This module provides authentication endpoints per iam-design.md.
Supports two authentication modes selected at deployment time:
- Local Mode: Simple username/password authentication for self-hosted deployments
- Cloud Mode: OAuth 2.0 + PKCE for multi-user SaaS deployments

Key Endpoints:
- GET /auth/config: Auth configuration discovery (determines client auth flow)
- POST /auth/login: Local mode login (AUTH_MODE=local only)
- POST /auth/register: Local mode registration (AUTH_MODE=local only)
- POST /auth/logout: Token revocation
- GET /auth/me: Current user profile
- GET /auth/health: Authentication system health

Security Notes:
- JWT tokens in both modes for middleware uniformity
- Automatic token expiration (configurable via JWT_ACCESS_TOKEN_EXPIRY_MINUTES)
- Input validation and sanitization
- Structured error responses per RFC 6749
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import jwt as jwt_lib
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ValidationError

from faultmaven.api.operator_user_scope import (
    OperatorUserScope,
    get_operator_user_scope,
)
from faultmaven.api.revocation_incomplete import (
    REVOCATION_INCOMPLETE_RESPONSES,
    revocation_incomplete,
)
from faultmaven.api.v1.auth_dependencies import (
    check_auth_services_health,
    extract_bearer_token,
    get_token_revocation_store,
    get_user_store,
    require_authentication,
    require_platform_admin,
)
from faultmaven.api.v1.dependencies import (
    get_organization_repository,
    get_session_service,
    get_user_service_optional,
)
from faultmaven.config.settings import AuthMode, get_settings
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    usable_tenant_id,
)
from faultmaven.container import container
from faultmaven.exceptions import (
    DUPLICATE_REQUEST,
    EnterpriseUnavailableError,
    FaultMavenException,
    NotFoundError,
    UserLookupFailed,
)
from faultmaven.infrastructure.concurrency.bounded import wait_within
from faultmaven.infrastructure.logging.coordinator import current_correlation_id
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.models.api_models import conflict_response
from faultmaven.models.interfaces_user import IOrganizationRepository
from faultmaven.modules.auth.contracts import IUserPreferences, IUserQuery
from faultmaven.modules.auth.domain.models.api_auth import (
    AuthenticationRequiredError,
    AuthError,
    AuthTokenResponse,
    DevLoginRequest,
    LogoutResponse,
    OrganizationSummary,
    RevokeUserTokensResponse,
    RunbookDefaults,
    TokenRefreshRequest,
    TokenRefreshResponse,
    TokenValidationError,
    UserInfoResponse,
    UserPreferences,
    UserPreferencesUpdate,
    UserProfile,
)
from faultmaven.modules.auth.domain.models.auth import DevUser, TokenStatus
from faultmaven.modules.auth.domain.services.auth_session_service import (
    AuthSessionService,
)
from faultmaven.modules.auth.domain.services.jwt_token_generator import (
    RefreshClaim,
    capture_state_read_at,
)
from faultmaven.modules.auth.exceptions import (
    AccountOwnsCasesError,
    TokenRevocationIncomplete,
    revocation_outcome,
    revocation_watermark,
)
from faultmaven.modules.knowledge.contracts import is_global_authoring_allowed
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id
from faultmaven.utils.serialization import to_json_compatible

# Initialize router and logger
router = APIRouter(prefix="/auth", tags=["authentication"])
logger = logging.getLogger(__name__)

# Security scheme for OpenAPI documentation
security = HTTPBearer(auto_error=False)


# =============================================================================
# Endpoint Gating (per iam-design.md)
# =============================================================================


async def require_local_mode() -> None:
    """Dependency that ensures we're in local auth mode.

    Per iam-design.md, local mode endpoints (/login, /register) should
    only be available when AUTH_MODE=local.

    Raises:
        HTTPException: 404 if not in local mode
    """
    settings = get_settings()
    if settings.auth.auth_mode != AuthMode.LOCAL:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "endpoint_not_available",
                "message": "This endpoint is only available in local auth mode",
                "hint": "Use OAuth endpoints for cloud deployments",
            },
        )


def _build_local_jwt_generator(revocation_store):
    """Construct the HS256 JWT generator used for local-mode tokens.

    Shared by /login and /refresh so both mint and validate tokens with the
    same secret, issuer, audience, and revocation store — a refresh token must
    verify under exactly the configuration that issued it.

    Args:
        revocation_store: The deployment-wide revocation store from
            ``get_token_revocation_store`` (#767). The request-path check in
            AuthService reads the same instance, so tokens revoked through
            this generator are rejected on every API endpoint.

    No billing-organization resolver is wired here, deliberately. This
    generator only ever signs LOCAL-mode tokens, and local mode cannot be
    multi-tenant: ``TENANT_PROVIDER='multi'`` requires ``DEPLOYMENT_MODE=cloud``
    (``providers/tenancy/factory.py``) and cloud requires ``AUTH_MODE='oauth'``
    (``config/deployment_coherence.py``), so local + multi is refused at
    startup — and a standalone deployment seeds no organization row at all
    (ADR-017 D8). Wiring a resolver here would therefore add a per-mint join
    that can only ever return nothing. See
    ``create_billing_organization_resolver``, which gates on the same rule.
    """
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        SigningKeyUnavailableError,
        build_hs256_token_generator,
    )

    try:
        return build_hs256_token_generator(get_settings(), revocation_store)
    except SigningKeyUnavailableError as e:
        # The plumbing — secret, lifetimes, issuer, audience — is the generator
        # module's, so this path and the container wire identical generators
        # (#959). Only the protocol translation stays here, with a static
        # detail: the log names the caught exception by its class, and the
        # response carries nothing of it.
        logger.error("Local JWT generator unavailable: %s", exception_log_name(e))
        raise HTTPException(
            status_code=500,
            detail="JWT_SECRET_KEY not configured for local mode authentication",
        ) from e


async def _record_login_best_effort(user_store: Any, user_id: str) -> None:
    """Stamp ``last_login_at`` on the stored user row — never fail the login.

    #1127: the SSO path stamps this column on every login, but local mode never
    did, so ``GET /auth/me`` (which reads the stored row since #1123) reported
    ``last_login: null`` forever under ``AUTH_MODE=local``. Both local handlers
    that mint tokens (login and register — registration IS a first login, the
    SSO JIT-create stamps it too) call this after minting.

    Best-effort on the same grounds as the profile read's degrade (#1123):
    ``last_login_at`` is display metadata, and failing an authentication over
    it would be worse than the stale label. The failure is logged, not raised.

    A store *without* the method is handled apart from a stamp that failed:
    the store is duck-typed (no shared Protocol), so a store that never grew
    ``record_login`` would otherwise vanish into the blanket except as one
    warning per login and reproduce #1127's symptom permanently. That is a
    wiring defect, logged as an ERROR — but still not worth failing logins
    over, for the same display-metadata reason.
    """
    record_login = getattr(user_store, "record_login", None)
    if record_login is None:
        logger.error(
            "User store %s has no record_login; last_login_at will never "
            "advance and /auth/me will report last_login: null (fm#1127)",
            type(user_store).__name__,
        )
        return
    try:
        await record_login(user_id)
    except Exception as e:  # noqa: BLE001 — see docstring: display metadata only
        logger.warning(
            "Could not stamp last_login_at; /auth/me will report a stale value",
            extra={"user_id": user_id, "error": exception_log_name(e)},
            exc_info=True,
        )


# =============================================================================
# Auth Configuration Discovery (per iam-design.md)
# =============================================================================


class OAuthConfigResponse(BaseModel):
    """OAuth configuration for cloud mode."""

    authorize_url: str
    token_url: str
    client_id: str
    scopes: List[str]
    # Hosted SSO login entry point for HUMAN sign-in (ADR-015 D3). Distinct from
    # authorize_url, which is the copilot OAuth-PKCE machine flow and needs
    # client_id/redirect_uri/PKCE params. None until WorkOS is configured, so
    # the dashboard shows an honest "not configured" state instead of a broken
    # redirect.
    hosted_login_url: Optional[str] = None
    #: Whether ``hosted_login_url`` honours a ``screen_hint`` query parameter.
    #: A MECHANICAL fact about this build: an API without it accepts the
    #: parameter, drops it, and serves the sign-in screen, which is how the
    #: Dashboard ended up with two buttons that did the same thing when it
    #: shipped ahead of the build that understood the hint.
    supports_screen_hint: bool = False
    #: Whether a person with no existing account can complete sign-up here.
    #:
    #: Deliberately SEPARATE from ``supports_screen_hint``, because they are
    #: different facts and conflating them builds a dead end one step further
    #: down: with self-service sign-up off, an identity carrying no IdP
    #: organization reaches the sign-up screen, completes it, and is refused
    #: at the callback with ``sso_org_unmapped``. A client gating a "create an
    #: account" control on the hint alone would send someone through a form to
    #: an error — the same "a control that silently does nothing" failure,
    #: moved later in the flow where it costs the user more.
    #:
    #: Offer a sign-up control only when BOTH are true.
    self_service_signup_enabled: bool = False


class AuthConfigResponse(BaseModel):
    """Auth configuration discovery response.

    Allows frontend to determine which authentication flow to use
    based on deployment configuration.
    """

    auth_mode: str
    login_endpoint: Optional[str] = None
    register_endpoint: Optional[str] = None
    supports_registration: bool
    oauth: Optional[OAuthConfigResponse] = None


@router.get("/config", response_model=AuthConfigResponse)
@trace("auth_config")
async def get_auth_config() -> AuthConfigResponse:
    """Auth configuration discovery endpoint.

    Returns the authentication configuration for the current deployment.
    Frontend uses this to determine which auth flow to implement.

    **Local Mode Response:**
    ```json
    {
      "auth_mode": "local",
      "login_endpoint": "/api/v1/auth/login",
      "register_endpoint": "/api/v1/auth/register",
      "supports_registration": true,
      "oauth": null
    }
    ```

    **Cloud Mode Response:**
    ```json
    {
      "auth_mode": "oauth",
      "login_endpoint": null,
      "register_endpoint": null,
      "supports_registration": false,
      "oauth": {
        "authorize_url": "/auth/oauth/authorize",
        "token_url": "/auth/oauth/token",
        "client_id": "faultmaven-copilot",
        "scopes": ["openid", "profile", "email", "cases:read", "cases:write"],
        "hosted_login_url": "/api/v1/auth/sso/login"
      }
    }
    ```

    `hosted_login_url` is the human sign-in entry point (hosted SSO login,
    ADR-015). It is null unless SSO is configured; `authorize_url` remains the
    copilot OAuth-PKCE machine flow.

    `supports_screen_hint` says whether that URL honours `?screen_hint=`
    (contract 6.2.0 — the parameter itself arrived in 6.1.0, the way to detect
    it did not, which is exactly why a client must not infer this from a
    version). An older API accepts the parameter, drops it, and serves the
    sign-in screen.

    `self_service_signup_enabled` says whether a person with no account can
    finish. Gate a sign-up control on **both**: forwarding the hint without
    self-service sign-up sends someone through the sign-up form to an
    `sso_org_unmapped` error at the callback.
    """
    settings = get_settings()
    auth_settings = settings.auth

    if auth_settings.auth_mode == AuthMode.LOCAL:
        return AuthConfigResponse(
            auth_mode="local",
            login_endpoint="/api/v1/auth/login",
            register_endpoint="/api/v1/auth/register",
            supports_registration=True,
            oauth=None,
        )
    else:
        # Cloud mode (OAuth)
        return AuthConfigResponse(
            auth_mode="oauth",
            login_endpoint=None,
            register_endpoint=None,
            supports_registration=False,
            oauth=OAuthConfigResponse(
                authorize_url="/auth/oauth/authorize",
                token_url="/auth/oauth/token",
                client_id="faultmaven-copilot",
                scopes=["openid", "profile", "email", "cases:read", "cases:write"],
                # Advertised only when the SSO router is actually mounted
                # (same sso_configured gate as main.py), and as a relative
                # path — the dashboard resolves it against its configured API
                # origin.
                hosted_login_url=(
                    "/api/v1/auth/sso/login" if auth_settings.sso_configured else None
                ),
                # Reported only where the URL it qualifies exists — a
                # deployment with no hosted login has nothing to hint at. That
                # is why this reads `sso_configured` rather than a literal
                # `True`: the code in this build always accepts the parameter,
                # but advertising a property of a URL that is null would be
                # advertising nothing.
                supports_screen_hint=auth_settings.sso_configured,
                # Policy, not mechanics. An org-less identity is refused at the
                # callback unless self-service sign-up is on (ADR-017 / #1045),
                # so a deployment can forward the hint perfectly and still have
                # no way for a new person to finish.
                self_service_signup_enabled=(
                    auth_settings.sso_configured
                    and auth_settings.sso_jit_personal_tenant_enabled
                ),
            ),
        )


# =============================================================================
# Local Mode Authentication Endpoints (AUTH_MODE=local only)
# =============================================================================


@router.post(
    "/login",
    response_model=AuthTokenResponse,
    status_code=200,
    dependencies=[Depends(require_local_mode)],
)
@router.post(
    "/dev-login",
    response_model=AuthTokenResponse,
    status_code=200,
    deprecated=True,
    description="Deprecated: Use /login instead",
    dependencies=[Depends(require_local_mode)],
)
@trace("auth_login")
async def local_login(
    request_body: DevLoginRequest,
    request: Request,
    session_service: AuthSessionService = Depends(get_session_service),
) -> AuthTokenResponse:
    """Internal login implementation for local mode.

    Authenticates users and generates JWT tokens.

    **Important:** Users must be created before login. Use `./faultmaven.sh create-user`
    to create accounts.

    **Flow:**
    1. Validate username format
    2. Find existing user
    3. If user doesn't exist: Return 401 (user must be created first)
    4. Generate JWT access token
    5. Return token with user profile

    **Security:**
    - Users must exist before login (no auto-creation)
    - JWT tokens (not opaque tokens) for middleware uniformity
    - Input validation and sanitization
    - Proper OAuth2-compatible error responses
    """
    # #831: before the first read of any state the tokens derive from
    # (the user row).
    state_read_at = capture_state_read_at()

    try:
        # Get required services
        user_store = await get_user_store(request)
        revocation_store = await get_token_revocation_store(request)

        # Try to find existing user
        user = await user_store.get_user_by_username(request_body.username)

        if not user:
            # User doesn't exist - require explicit account creation
            logger.warning("Login attempt for non-existent user")
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "authentication_failed",
                    "message": (
                        f"User '{request_body.username}' does not exist. "
                        "Please create an account first using './faultmaven.sh create-user' "
                        "or the /api/v1/auth/register endpoint."
                    ),
                    "username": request_body.username,
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        logger.info(
            f"User login: {user.user_id}",
            extra={"user_id": user.user_id},
        )

        # No watermark is cleared here (#2050): a mint captured after the
        # revocation's final stamp is live by its full-precision basis, and one
        # captured before it dies — a straddle, and also a login within the
        # clock allowance after a logout, which needs one more sign-in.
        #
        # Gated on the account still being usable: a deactivated or deleted
        # account's login attempt must not write fresh audit metadata to the
        # last_login stamp below (an admin reading "last login: just now" on a
        # disabled account would conclude the deactivation isn't holding).
        account_usable = (
            getattr(user, "is_active", True)
            and getattr(user, "deleted_at", None) is None
        )

        # Generate JWT tokens (HS256 for local mode)
        # Per iam-design.md: "Unified JWT Format: Both Local and Cloud modes use JWT tokens"
        settings = get_settings()
        jwt_generator = _build_local_jwt_generator(revocation_store)

        # One resolution for both halves (#1517 review): sequential mints
        # resolve the billing organization twice, and a membership write
        # or a transient failure between them splits the pair
        # irrecoverably — the refresh token is its only carrier.
        #
        # The refresh token lets the client mint a new access token via
        # POST /auth/refresh instead of being forced to re-login when the
        # short-lived access token expires.
        access_token, refresh_token = await jwt_generator.generate_token_pair(
            user, state_read_at=state_read_at
        )

        # Authentication has succeeded — stamp the row /auth/me reports from,
        # for a usable account only (above).
        if account_usable:
            await _record_login_best_effort(user_store, user.user_id)

        # Create session for multi-turn conversations
        session = await session_service.create_session(
            user_id=user.user_id,
            metadata={
                "login_method": "dev_login",
                "username": user.username,
                # The login request's id: it joins this session to the
                # request's log lines (#2278).
                "correlation_id": current_correlation_id(),
            },
        )
        # Extract session_id from SessionContext tuple or object
        if isinstance(session, tuple):
            # If tuple is returned (SessionContext, bool), get the SessionContext
            session_context = session[0]
            session_id = getattr(session_context, "session_id", str(session_context))
        else:
            # If SessionContext is returned directly
            session_id = getattr(session, "session_id", str(session))

        # Build response
        user_profile = UserProfile(
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            display_name=user.display_name,
            created_at=to_json_compatible(user.created_at),
            is_dev_user=user.is_dev_user,
            roles=user.roles if user.roles else ["user"],  # Least privilege when absent
        )

        token_response = AuthTokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=settings.auth.jwt_access_token_expire_minutes * 60,
            refresh_token=refresh_token,
            session_id=session_id,
            user=user_profile,
        )

        logger.info(f"Login successful for user {user.user_id}")
        return token_response

    except HTTPException:
        raise
    except FaultMavenException:
        # Typed service exceptions (ValidationException, ConflictError,
        # NotFoundError, SessionStoreException, etc.) propagate to FastAPI's
        # global handlers which map them to 422/409/404, and a session-store
        # outage to 503 with Retry-After. See api/exception_handlers.py.
        # Without this pass-through, the blanket `except Exception` below
        # would swallow them and re-wrap as 500.
        raise
    except Exception as e:
        logger.error(
            f"Dev login failed: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "internal_error",
                "message": "Login failed due to an internal error. Please try again later.",
            },
        )


@router.post(
    "/register",
    response_model=AuthTokenResponse,
    status_code=201,
    dependencies=[Depends(require_local_mode)],
)
@router.post(
    "/dev-register",
    response_model=AuthTokenResponse,
    status_code=201,
    deprecated=True,
    description="Deprecated: Use /register instead",
    dependencies=[Depends(require_local_mode)],
)
@trace("auth_register")
async def local_register(
    request_body: DevLoginRequest,
    request: Request,
    session_service: AuthSessionService = Depends(get_session_service),
) -> AuthTokenResponse:
    """Local mode registration endpoint.

    Creates a new user account and generates a JWT token.
    Available only when AUTH_MODE=local.

    **Flow:**
    1. Validate username format
    2. Check if user already exists (returns 409 if exists)
    3. Create new user account
    4. Generate JWT access token
    5. Return token with user profile

    **Security:**
    - Prevents duplicate account creation
    - JWT tokens (not opaque tokens) for middleware uniformity
    - Input validation and sanitization
    - Auto-generates email and display name if not provided
    """
    # #831: before the first store read — see local_login.
    state_read_at = capture_state_read_at()

    try:
        # Get required services
        user_store = await get_user_store(request)
        revocation_store = await get_token_revocation_store(request)

        # Check if user already exists
        existing_user = await user_store.get_user_by_username(request_body.username)
        if existing_user:
            logger.warning(
                f"Registration attempt for existing user: {existing_user.user_id}"
            )
            raise HTTPException(
                status_code=409,
                detail=f"User with username '{request_body.username}' already exists. Please use login instead.",
            )

        # Create new user
        user = await user_store.create_user(
            username=request_body.username,
            email=request_body.email,
            display_name=request_body.display_name,
            # Local-mode self-registration: the account is anchored to the
            # enterprise this request is bound to, which in a standalone
            # deployment is the seeded one. The binder forces it, so a forged
            # claim cannot re-scope the account being created.
            enterprise_id=get_current_enterprise_id(),
        )
        logger.info(f"User registration: new user {user.user_id}")

        # Generate JWT tokens (HS256 for local mode)
        # Per iam-design.md: "Unified JWT Format: Both Local and Cloud modes use JWT tokens"
        settings = get_settings()
        jwt_generator = _build_local_jwt_generator(revocation_store)

        # One resolution for both halves (#1517 review): sequential mints
        # resolve the billing organization twice, and a membership write
        # or a transient failure between them splits the pair
        # irrecoverably — the refresh token is its only carrier.
        access_token, refresh_token = await jwt_generator.generate_token_pair(
            user, state_read_at=state_read_at
        )

        # Registration mints tokens, so it is the account's first login —
        # stamp it, as the SSO JIT-create does.
        await _record_login_best_effort(user_store, user.user_id)

        # Create session for multi-turn conversations
        session = await session_service.create_session(
            user_id=user.user_id,
            metadata={
                "login_method": "dev_register",
                "username": user.username,
                "correlation_id": current_correlation_id(),
            },
        )
        # Extract session_id from SessionContext tuple or object
        if isinstance(session, tuple):
            # If tuple is returned (SessionContext, bool), get the SessionContext
            session_context = session[0]
            session_id = getattr(session_context, "session_id", str(session_context))
        else:
            # If SessionContext is returned directly
            session_id = getattr(session, "session_id", str(session))

        # Build response
        user_profile = UserProfile(
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            display_name=user.display_name,
            created_at=to_json_compatible(user.created_at),
            is_dev_user=user.is_dev_user,
            roles=user.roles if user.roles else ["user"],  # Least privilege when absent
        )

        token_response = AuthTokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=settings.auth.jwt_access_token_expire_minutes * 60,
            refresh_token=refresh_token,
            session_id=session_id,
            user=user_profile,
        )

        logger.info(f"Registration successful for user {user.user_id}")
        return token_response

    except HTTPException:
        raise
    except FaultMavenException:
        # Typed service exceptions (ValidationException, ConflictError,
        # NotFoundError, and SessionStoreException → 503) propagate to
        # FastAPI's global handlers — see dev_login above and
        # api/exception_handlers.py for the dispatch.
        raise
    except Exception as e:
        logger.error(
            f"Dev registration failed: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "internal_error",
                "message": "Registration failed due to an internal error. Please try again later.",
            },
        )


def _invalid_refresh_token() -> HTTPException:
    """The 401 every unredeemable refresh token gets, a claim lost included."""
    return HTTPException(
        status_code=401,
        detail={
            "error": "invalid_refresh_token",
            "message": "Refresh token is invalid, expired, or revoked. Please log in again.",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.post(
    "/refresh",
    response_model=TokenRefreshResponse,
    status_code=200,
)
@trace("auth_refresh")
async def refresh_tokens(
    request_body: TokenRefreshRequest,
    request: Request,
    response: Response,
) -> TokenRefreshResponse:
    """Exchange a refresh token for a new access token (both auth modes).

    The short-lived access token cannot be extended (it is a stateless JWT),
    so an active client must mint a new one before expiry rather than being
    forced to re-login. Refresh tokens rotate: the presented token is revoked
    and a fresh one is returned alongside the new access token. A token is
    redeemed at most once while its revocation entry stands: of concurrent
    refreshes of one token, at most one succeeds and the others get 401
    `invalid_refresh_token`.

    Mode-aware (ADR-015 D6): local mode validates and mints with the HS256
    generator; oauth/cloud mode uses the RS256 generator that issued the
    tokens (dev-login-, OAuth-, and SSO-minted refresh tokens alike), with
    identical rotation and revocation semantics.

    **Flow:**
    1. Validate the refresh token (signature, expiry, type, revocation)
    2. Load the current user (rejects deactivated/deleted accounts)
    3. Mint a new access + refresh token pair
    4. Claim the old refresh token: revoke it only if no other refresh has
    """
    # #831: before the refresh-token validation, not just the user load —
    # the presented token's still-unrevoked status is itself state this
    # handler reads.
    state_read_at = capture_state_read_at()

    try:
        user_store = await get_user_store(request)
        settings = get_settings()
        if settings.auth.auth_mode == AuthMode.LOCAL:
            revocation_store = await get_token_revocation_store(request)
            jwt_generator = _build_local_jwt_generator(revocation_store)
        else:
            # Composition root attaches the RS256 generator (with its Redis
            # revocation store) under oauth mode; a refresh token must verify
            # under exactly the configuration that issued it.
            jwt_generator = getattr(request.app.state, "jwt_token_generator", None)
            if jwt_generator is None:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "service_unavailable",
                        "message": "Token service unavailable. Please check server startup logs.",
                    },
                )

        # 1. Validate the presented refresh token (None => invalid/expired/revoked)
        claims = await jwt_generator.validate_refresh_token(request_body.refresh_token)
        if not claims:
            raise _invalid_refresh_token()

        # 2. Load the current user — a token for a since-deleted/deactivated
        #    account must not be refreshable.
        user = await user_store.get_user(claims["sub"])
        from faultmaven.modules.auth.domain.services.jwt_token_generator import (
            account_may_hold_credentials,
        )

        if not user or not account_may_hold_credentials(user):
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "user_unavailable",
                    "message": "User account no longer exists or is inactive. Please log in again.",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 2b. Re-attach the validated refresh token's BILLING organization
        #     claim before minting (#869). The user store's model has no
        #     organization column, so it is the token chain that carries who
        #     pays; without this the first refresh after an SSO login would mint
        #     a pair with no billing context. Written with setattr because the
        #     store may return either the repository model or a DevUser
        #     dataclass.
        #
        #     The ISOLATION claim is deliberately NOT re-attached from the
        #     token: ``resolve_enterprise_claim`` mints it from
        #     ``users.enterprise_id`` (ADR-017 D9), which the store now carries
        #     across. That is what makes a moved anchor — an account retired out
        #     of its personal enterprise into its company's — take effect on the
        #     next rotation instead of being pinned by a token that predates it.
        setattr(user, "organization_id", claims.get("organization_id") or None)

        # 3. Mint a fresh pair.
        # One resolution for both halves (#1517 review): sequential mints
        # resolve the billing organization twice, and a membership write
        # or a transient failure between them splits the pair
        # irrecoverably — the refresh token is its only carrier.
        #
        # The OAuth client the token is bound to rides the new refresh token
        # (#2750): carried, never dropped, so the OAuth grant can still compare
        # it.
        #
        # The mint refuses a retired enterprise (#1045 D8 R5, #3222): account
        # liveness above does not notice a retired tenant. It refuses before
        # step 4, so the presented token stays unclaimed.
        try:
            new_access_token, new_refresh_token = (
                await jwt_generator.generate_token_pair(
                    user,
                    state_read_at=state_read_at,
                    client_id=claims.get("client_id"),
                )
            )
        except EnterpriseUnavailableError:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "enterprise_unavailable",
                    "message": (
                        "The enterprise this session belongs to is no longer "
                        "available. Please log in again."
                    ),
                },
                headers={"WWW-Authenticate": "Bearer"},
            ) from None

        # 4. Rotation: claim the old refresh token, so a leaked/replayed token
        #    cannot be reused after a successful refresh. The claim revokes it
        #    only if no concurrent refresh or revocation has: at most one caller
        #    receives a pair, and a loser's minted pair is discarded unsent
        #    (#2764). The mint stays first, so a failed mint leaves the token
        #    redeemable. The claim reads the validated claims, never expiry.
        claim = await jwt_generator.claim_refresh_token(claims)
        if claim is not RefreshClaim.CLAIMED:
            logger.warning(
                "Token refresh refused: refresh token not claimed (%s); "
                "a minted pair was discarded",
                claim.value,
                extra={"user_id": user.user_id, "claim": claim.value},
            )
            raise _invalid_refresh_token()

        # Token response: no-store per RFC 6749 §5.1 (same convention as the
        # SSO exchange endpoint — the body carries fresh credentials).
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        logger.info(f"Token refreshed for user {user.user_id}")
        return TokenRefreshResponse(
            access_token=new_access_token,
            token_type="bearer",
            expires_in=settings.auth.jwt_access_token_expire_minutes * 60,
            refresh_token=new_refresh_token,
        )

    except HTTPException:
        raise
    except FaultMavenException:
        # Same pass-through login and register already have. Without it the
        # blanket handler below re-wraps typed service exceptions as 500 —
        # including InactiveAccountError, whose whole point is that a caller
        # which does not translate it still answers 403 via the global
        # handlers. Latent today (step 2 refuses a deactivated account before
        # step 3 mints); the asymmetry is the hazard, since the next reordering
        # here would surface as an opaque 500.
        raise
    except Exception as e:
        logger.error(
            f"Token refresh failed: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "internal_error",
                "message": "Token refresh failed due to an internal error. Please try again later.",
            },
        )


@router.get("/users", status_code=200)
@trace("auth_list_users")
async def list_users(
    request: Request,
    operator: DevUser = Depends(require_platform_admin),
    scope: OperatorUserScope = Depends(get_operator_user_scope),
) -> dict:
    """List the users of the operator's own organization. Operator only.

    Confined to the organization the request is bound to (#1318). ``total``
    counts that organization, not the deployment — a deployment-wide count is
    itself a disclosure about tenants the caller may not see. Under
    single-tenancy the deployment is the organization and the listing is
    unchanged.
    """
    # Resolved before the store read and outside the try: a caller with no
    # tenant is a 403, which should not reach the blanket 500 below.
    confined_to = scope.listing_enterprise(operator)

    try:
        user_store = await get_user_store(request)
        if confined_to is None:
            # Single-tenant: the deployment IS the tenant. Called exactly as it
            # always was, so a store that predates the predicate is unaffected.
            users = await user_store.list_users(limit=1000)
            total_count = await user_store.count_users()
        else:
            # The tenant goes INTO the store call rather than filtering the page
            # it returns: the 1000-row window is deployment-wide, so a tenant's
            # users could fall outside it, and loading every tenant's rows
            # couples this listing to them — one row that fails hydration empties
            # it for everyone (`DatabaseUserStore.list_users` answers `[]` on any
            # exception). A store that does not accept the argument raises here
            # rather than quietly serving an unconfined page.
            users = await user_store.list_users(limit=1000, enterprise_id=confined_to)
            # The tenant's population, which is what `truncated` below has to be
            # measured against. An unconfined `count_users()` counts the
            # deployment and would report this page as truncated whenever ANOTHER
            # tenant has users.
            total_count = await user_store.count_users(enterprise_id=confined_to)

        users_list = [
            {
                "user_id": user.user_id,
                "username": user.username,
                "email": user.email,
                "display_name": user.display_name,
                "roles": user.roles if user.roles else [],
                "is_active": user.is_active,
                # Through to_json_compatible (fm#1129): raw .isoformat() emits
                # a suffix-less naive string under the default SQLite backend
                # while /auth/me and /admin/users emit 'Z' for the same row.
                # Non-datetime values (a store that round-trips strings) pass
                # through unchanged, preserving the old hasattr fallback.
                "created_at": to_json_compatible(user.created_at),
            }
            for user in users
        ]

        # The listing is capped at 1000 with no pagination parameters, while
        # `total` counts every user the caller may see. Say so rather than
        # letting a short list be read as the whole population. Under the tenant
        # predicate the cap applies to the pre-filter fetch, so `truncated` can
        # also mean "this tenant's users did not all fit in the first 1000 rows
        # of the deployment" — which errs towards showing fewer, never more.
        return {
            "users": users_list,
            "total": total_count,
            "truncated": len(users_list) < total_count,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"List users failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={"error": "internal_error", "message": "Failed to list users"},
        )


#: ``x-error-code`` of the 409 for an account that created cases (#1923).
ACCOUNT_OWNS_CASES = "ACCOUNT_OWNS_CASES"

#: Such a case holds the refusal, and ``fm-reassign-cases`` refuses it (#3566).
_CASES_BEING_DELETED = (
    "A case being deleted cannot be moved; it goes when its delete ends: then retry."
)


@router.delete(
    "/users/{username}",
    status_code=200,
    responses={
        409: {
            "description": (
                f"`x-error-code: {ACCOUNT_OWNS_CASES}`: the account created "
                "cases, so it cannot be deleted until they are moved to another "
                f"account with `fm-reassign-cases`. {_CASES_BEING_DELETED} "
                f"Nothing was deleted. `{DUPLICATE_REQUEST}`: this session sent "
                "the same request moments ago; wait, then reload."
            ),
            "headers": {
                "x-error-code": {
                    "description": "Which conflict.",
                    "schema": {
                        "type": "string",
                        "enum": [ACCOUNT_OWNS_CASES, DUPLICATE_REQUEST],
                    },
                },
                "Retry-After": {
                    "description": f"Seconds, on `{DUPLICATE_REQUEST}` only.",
                    "schema": {"type": "integer"},
                },
            },
        }
    },
)
@trace("auth_delete_user")
async def delete_user(
    username: str,
    request: Request,
    operator: DevUser = Depends(require_platform_admin),
    scope: OperatorUserScope = Depends(get_operator_user_scope),
) -> dict:
    """Delete a user of the operator's own organization. Operator only.

    A user of another organization answers exactly what an unknown username
    answers (#1318), and nothing is revoked or deleted — the refusal must not
    confirm that the account exists.

    An account that created cases cannot be deleted (#1923): the answer is 409
    `x-error-code: ACCOUNT_OWNS_CASES`, naming how many and the
    `fm-reassign-cases` command that moves them, and nothing is revoked or
    deleted. A case being deleted cannot be moved and goes when its delete
    finishes: then retry. Deleting an account that only DRIVES other people's
    cases hands each back to its creator. A repeat within moments, in one
    session, is 409 `x-error-code: DUPLICATE_REQUEST`.
    """
    try:
        user_store = await get_user_store(request)

        user = await user_store.get_user_by_username(username)
        # One refusal for "no such username" and for "not yours", built once so
        # the two cannot drift into distinguishable answers.
        if user and not await scope.admits(operator, user.user_id):
            logger.warning(
                "Refused a cross-tenant user deletion",
                extra={"operator_user_id": operator.user_id},
            )
            user = None
        if not user:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "not_found",
                    "message": f"User '{username}' not found",
                },
            )

        # Refuse an account that CREATED cases before anything else happens
        # (#1923, owner ruling 2026-10-12: refuse until reassigned). The
        # creator holds a case's governance, and a case whose creator is gone
        # has none: ``cases.user_id`` refuses the delete in the database
        # (``ON DELETE RESTRICT`` / the SQLite trigger), on every path. This
        # count is the early answer that says how many and what to run; it
        # comes before the revocation below so a refused delete leaves the
        # account's sessions alone. The count cannot be skipped: with the case
        # module unbound there is nothing to ask, and the route refuses rather
        # than revoke and then meet the key.
        user_service = getattr(request.app.state, "user_service", None)
        created = (
            await user_service.count_cases_created_by(user.user_id)
            if user_service is not None
            else None
        )
        if created is None:
            raise HTTPException(
                status_code=503,
                detail="Case service unavailable; refusing to delete a user "
                "without checking whether they created cases.",
            )
        if created > 0:
            logger.info(
                "Refused to delete an account that created cases",
                extra={"target_user_id": user.user_id, "cases_created": created},
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"User '{username}' created {created} case(s) and cannot be "
                    "deleted until they belong to another account. Move them "
                    "with: fm-reassign-cases --enterprise-id "
                    f"{user.enterprise_id} --from-user {username} --to-user "
                    "<account> --case-ids-file <file> (add --allow-no-team if "
                    f"<account> is in no Team). {_CASES_BEING_DELETED} Nothing "
                    "was revoked or deleted."
                ),
                headers={"x-error-code": ACCOUNT_OWNS_CASES},
            )

        # Revoke BEFORE deleting, and refuse to delete if revocation fails.
        #
        # Deletion removes the account but not the credentials already issued
        # from it: refresh stops working (the user is gone), while outstanding
        # ACCESS tokens keep authenticating for the rest of their TTL because
        # the request path never reloads the user. The weaker operation —
        # deactivation — already writes a revocation watermark, so deleting a
        # compromised account left it usable longer than merely disabling it.
        #
        # Order matters: revoking first means a failure leaves the account
        # intact and the operator able to retry. Deleting first and then failing
        # to revoke would strand live tokens for an account that can no longer
        # be looked up to revoke.
        auth_service = getattr(request.app.state, "auth_service", None)
        if auth_service is None:
            raise HTTPException(
                status_code=503,
                detail="Authentication service unavailable; refusing to delete "
                "a user without revoking their outstanding tokens.",
            )
        # Raises ServiceError on store failure, which surfaces as a 500 below —
        # deliberately, so the delete does not proceed.
        await auth_service.revoke_user_tokens(user.user_id)

        try:
            success = await user_store.delete_user(user.user_id)
        except AccountOwnsCasesError:
            # The residual the count above cannot close: the key refused a case
            # the count did not see — one this account created between the
            # count and the delete, or one a row-level-security scope hid from
            # the count. The message names neither, because the route cannot
            # tell them apart. The account survived and its sessions are
            # revoked: a forced re-login, with no data effect. The operator
            # moves the cases and retries. Same code as the count's refusal,
            # without a count: the route read none it could stand behind.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"User '{username}' was not deleted: a case created by this "
                    "account was found at delete time. Their sessions were "
                    "revoked. Move their cases with fm-reassign-cases, then "
                    f"retry. {_CASES_BEING_DELETED}"
                ),
                headers={"x-error-code": ACCOUNT_OWNS_CASES},
            )

        if success:
            logger.info(f"Deleted user: {user.user_id}")
            message = f"User '{username}' deleted successfully"
            # One more stamp after the delete (#2050): a refresh or SSO
            # exchange that read the account between the revocation above and
            # the delete minted from it, and its basis postdates that
            # revocation. If this fails the delete stands, and saying it failed
            # would report a deletion that happened as not done.
            #
            # A stamp that landed (after the delete) refuses every token minted
            # before it, even when a later stamp raises (#3149).
            try:
                await auth_service.revoke_user_tokens(user.user_id)
            except Exception as e:
                watermark = revocation_watermark(e)
                if watermark is None or e.watermark_is_stamp is not True:
                    residual = (
                        "a token minted from the account just before the "
                        "delete may stay valid until it expires"
                    )
                    logger.error(
                        f"Post-delete revocation stamp failed: {residual}: "
                        f"{exception_log_name(e)}",
                        extra={"target_user_id": user.user_id},
                    )
                    message += f", but the final revocation stamp failed: {residual}"
                else:
                    logger.error(
                        "Post-delete revocation stamp incomplete "
                        f"({exception_log_name(e)}): a revocation stamp at or "
                        f"after {watermark.isoformat()} IS in force, so a "
                        "token minted from the account before the delete is "
                        "refused",
                        extra={"target_user_id": user.user_id},
                    )
                    message += (
                        ", and the final revocation stamp was not confirmed, "
                        "but a revocation stamp written after the delete is "
                        "in force, so a token minted from the account before "
                        "the delete is refused"
                    )
            return {"message": message, "user_id": user.user_id}

        raise HTTPException(
            status_code=500,
            detail={
                "error": "delete_failed",
                "message": f"Failed to delete user '{username}'",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Delete user failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "internal_error",
                "message": "Failed to delete user",
            },
        )


@router.post("/logout", response_model=LogoutResponse)
@trace("auth_logout")
async def logout(
    request: Request,
    current_user: DevUser = Depends(require_authentication),
    token: str = Depends(extract_bearer_token),
    x_session_id: Optional[str] = Header(
        default=None,
        alias="X-Session-Id",
        description=(
            "The session being ended. Optional: supplied, the IdP's own session "
            "is ended server-side as well, which does not depend on the browser "
            "completing the logout redirect."
        ),
    ),
) -> LogoutResponse:
    """Logout current user

    Revokes the current access token in the deployment-wide revocation store
    (#767), so the request-path revocation check rejects it on every endpoint
    for the remainder of its lifetime. Works in both auth modes — the store
    is keyed by jti, independent of the signing algorithm.

    **Flow:**
    1. Validate current authentication
    2. Revoke the current token
    3. Return confirmation
    """
    try:
        auth_service = getattr(request.app.state, "auth_service", None)
        if auth_service is None:
            raise HTTPException(
                status_code=503,
                detail="Authentication service unavailable. Please check server startup logs.",
            )

        # The bearer token was already verified by require_authentication;
        # decode without re-verifying just to read jti + exp for revocation.
        claims = jwt_lib.decode(
            token, options={"verify_signature": False, "verify_exp": False}
        )
        jti = claims.get("jti")
        exp = claims.get("exp")

        # Deliberate sign-out is ACCOUNT-scoped, not session-scoped.
        #
        # Revoking the presented jti ends one client. The dashboard and the
        # copilot hold independent token chains — the copilot's is minted by
        # FaultMaven's own OAuth server with its own refresh token — so a
        # jti-only logout left the copilot signed in as the previous user while
        # the dashboard signed in as the next one. Two identities, one browser,
        # and the copilot goes on authoring cases as the wrong one.
        #
        # The rule: deliberate sign-out means everywhere; expiry means here.
        # Involuntary teardown (expired or rejected token) is untouched by this
        # and stays session-scoped.
        #
        # FIRST, and outside the jti arm below, because it needs no jti — the
        # watermark keys on `sub`. A token with no revocation handle still
        # belongs to an account, and the sign-out that reached this handler is
        # no less deliberate for it; returning early on a missing jti would
        # decline to use the one mechanism that still applies.
        all_sessions_ended, watermark_in_force = await _revoke_account_wide(
            auth_service, current_user.user_id
        )

        if not jti:
            # Our generators always mint a jti, so this indicates a foreign
            # token. Nothing to revoke *by identifier* — but the account-wide
            # watermark above covers it anyway, provided it took.
            logger.warning(f"Logout without jti claim: {current_user.user_id}")
            await _end_idp_session_best_effort(
                request, x_session_id, current_user.user_id
            )
            # A watermark in force refuses this token: the per-user arm of
            # ``revocation_reason`` matches ``sub`` and ``iat``, never the jti.
            if all_sessions_ended:
                message = "Logged out successfully"
            elif watermark_in_force:
                message = (
                    "Logged out. This token is refused, but a session started "
                    "while you were signing out may remain usable."
                )
            else:
                message = (
                    "Logged out, but this token carries no jti and the "
                    "account-wide revocation did not take; it may remain usable"
                )
            return LogoutResponse(
                message=message,
                revoked_tokens=0,
                all_sessions_ended=all_sessions_ended,
            )

        # Raises ServiceError on store failure — logout must not claim
        # success while the token remains usable. AuthService writes the
        # same deployment-wide store the request-path check reads (#767).
        await auth_service.revoke_token(jti, int(exp) if exp else 0)

        # End the IdP's session too, server-side. The logout URL handed to the
        # client only works if the browser completes a third-party navigation
        # after teardown; a closed tab leaves the IdP session alive with nothing
        # able to reach it. This path does not depend on the browser.
        #
        # Best-effort by construction: the local token is already revoked, and a
        # sign-out is not less successful because the IdP was unreachable. Needs
        # the session id, which the client sends as X-Session-Id; absent (older
        # clients, non-SSO logins) it is simply skipped.
        await _end_idp_session_best_effort(request, x_session_id, current_user.user_id)

        logger.info(f"User logout: {current_user.user_id}")
        return LogoutResponse(
            message="Logged out successfully",
            revoked_tokens=1,
            all_sessions_ended=all_sessions_ended,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Logout failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Logout failed")


async def _resolve_organization_summary(
    current_user: DevUser,
    organization_repository: Optional[IOrganizationRepository],
) -> Optional[OrganizationSummary]:
    """Name the tenant this session is bound to, or None if there isn't one.

    The repository arrives by injection rather than being constructed here, so
    the endpoint is swappable through ``app.dependency_overrides`` like every
    other API-layer collaborator (the composition root owns the instance; the
    api layer may not reach into the container for it). It is sessionless
    either way — a session is opened per operation — so the seam is about
    substitutability, not query count. ``None`` means the composition root
    never wired one, which reads here as one more "nothing to show".

    ``usable_tenant_id`` decides whether the bound organization is a real
    tenant — deliberately not re-tested here. It already knows the one case
    that matters: under multi-tenant the Standalone sentinel is *not* a tenant
    but the identity of the single-tenant deployment, and an execution context
    that never bound an org resolves to exactly that sentinel. Carrying a
    private copy of that test is how two call sites start disagreeing about
    what counts as a tenant.

    Never raises, and the whole body is inside the guard for that reason —
    ``usable_tenant_id`` reads settings through a deferred import, so leaving it
    outside would let a config failure 500 the endpoint, which is the outcome
    this function exists to prevent. This is a display field on a profile
    endpoint: a user whose organization row cannot be read still has a name, an
    email and roles worth returning, and failing the whole request would sign
    them out of a UI that only wanted a label. The absent field says "nothing to
    show" — the response model says so too, so a client cannot read it as a
    permission signal.

    A nameless organization is therefore absence, not an empty label: emitting
    ``name=""`` would render a blank chip where the contract promised nothing at
    all. ``Organization.name`` is non-empty by validation, so this is only ever
    the unreachable case behaving like the reachable ones.
    """
    if organization_repository is None:
        return None

    try:
        tenant_id = usable_tenant_id(current_user.organization_id)
        if not tenant_id:
            return None

        # Bounded like the profile read beside it (#2266): /auth/me must answer
        # with or without its display fields.
        organization = await wait_within(
            organization_repository.get_organization(tenant_id),
            _PROFILE_READ_TIMEOUT_SECONDS,
            what="The /auth/me organization read",
        )
        if organization is None or not organization.name:
            return None

        return OrganizationSummary(
            organization_id=tenant_id,
            name=organization.name,
        )
    except Exception as e:  # noqa: BLE001 — see docstring: display field only
        logger.warning(
            "Could not resolve organization for profile",
            extra={
                "organization_id": current_user.organization_id,
                "error": exception_log_name(e),
            },
        )
        return None


#: Ceiling on each stored-row read backing /auth/me's display fields: the
#: profile timestamps and the organization summary.
#: /auth/me is the token-validation hot path (clients hit it on every
#: load/refocus), and the read degrades on failure anyway — so a stalled
#: store (pool exhaustion waits ``database_pool_timeout``, default 30s)
#: must become a fast fallback, not a proxy timeout that a client reads
#: as "not authenticated" and turns into a sign-out. Held by ``wait_within``:
#: a read cancelled against a PostgreSQL that stopped answering never finishes
#: its cancellation, and ``wait_for`` would wait for it (#2266).
_PROFILE_READ_TIMEOUT_SECONDS = 5.0

#: Latch for degrade warnings that restate an unchanging fact: an unwired
#: service is boot-time state, and a principal without a stored row stays
#: rowless. Warn once per process per key so /auth/me polling cannot turn
#: one condition into request-rate log spam, while keeping every degrade
#: cause greppable (a silent branch here is how #1120's symptom would
#: return unobserved). The transient-error branch is NOT latched — errors
#: vary and their rate is the signal.
_PROFILE_DEGRADE_WARNED: set = set()


def _warn_profile_degrade_once(key: str, message: str, **fields: Any) -> None:
    if key in _PROFILE_DEGRADE_WARNED:
        return
    _PROFILE_DEGRADE_WARNED.add(key)
    logger.warning(message, extra=fields)


async def _resolve_profile_timestamps(
    current_user: DevUser,
    user_service: Optional[IUserQuery],
) -> tuple[str, Optional[str]]:
    """``(created_at, last_login)`` from the stored user row, ISO strings.

    ``DevUser`` is the token principal, not the account: the auth dependency
    synthesizes its ``created_at`` at request time (the JWT carries no such
    claim) and it has no last-login field at all. Presenting either as account
    metadata is fabrication (#1120), so both timestamps come from the persisted
    user row instead, read through ``UserService`` — the same row the SSO login
    path stamps ``last_login_at`` on and the admin listing already reports.

    Degrades rather than raises, on the same grounds as
    ``_resolve_organization_summary``: these are display fields on a profile
    endpoint, and failing the request over them would sign the user out of a UI
    that only wanted a label. When the service is unwired, the row is absent
    (a principal minted for an account the repository never stored — possible
    under ``AUTH_MODE=local`` dev tokens), or the read fails, the fallback is
    the principal's own view: its synthesized ``created_at`` (prior behavior,
    honest only in being present — the schema requires the field) and a null
    ``last_login``. A null from a *found* row is not a fallback: it faithfully
    reports an account with no INTERACTIVE login since the column gained local
    writers (#1127 — before that, only SSO logins stamped it).

    "Last login" means interactive authentication — a credential presented by
    a person: SSO callback, local ``/login``, local ``/register`` (which mints
    tokens, so it is the first login). Token *refresh* and the OAuth exchange
    legs deliberately do not stamp, matching the SSO paths: they extend a
    session rather than start one. Consequence worth knowing: an account that
    lives exclusively on rotated refresh tokens — a service account minted by
    ``fm-provision-service-account`` — reads ``last_login: null`` here forever
    by design, however active it is.
    """
    fallback = (to_json_compatible(current_user.created_at), None)

    if user_service is None:
        # Observable on purpose: a silent degrade here is how a renamed
        # ``app.state.user_service`` would reproduce #1120 with green tests.
        _warn_profile_degrade_once(
            "unwired",
            "UserService unavailable; /auth/me profile timestamps degrade "
            "to the token principal's view",
            user_id=current_user.user_id,
        )
        return fallback

    try:
        stored = await wait_within(
            user_service.get_user(current_user.user_id),
            _PROFILE_READ_TIMEOUT_SECONDS,
            what="The /auth/me profile read",
        )
        if stored is None:
            # Equally observable: this is the *likelier* production route
            # back to #1120's symptom (store divergence, a hard-deleted
            # account with a live token, token-sub drift) — a fabricated
            # created_at that no grep could distinguish from working.
            _warn_profile_degrade_once(
                f"missing-row:{current_user.user_id}",
                "/auth/me principal has no stored user row; profile "
                "timestamps degrade to the token principal's view",
                user_id=current_user.user_id,
            )
            return fallback

        return (
            to_json_compatible(stored.created_at),
            to_json_compatible(stored.last_login_at),
        )
    except Exception as e:  # noqa: BLE001 — see docstring: display fields only
        logger.warning(
            "Could not resolve persisted profile timestamps",
            extra={"user_id": current_user.user_id, "error": exception_log_name(e)},
        )
        return fallback


@router.get("/me", response_model=UserInfoResponse)
@trace("auth_get_current_user")
async def get_current_user_profile(
    current_user: DevUser = Depends(require_authentication),
    organization_repository: Optional[IOrganizationRepository] = Depends(
        get_organization_repository
    ),
    user_service: Optional[IUserQuery] = Depends(get_user_service_optional),
) -> UserInfoResponse:
    """Get current user profile

    Returns detailed information about the currently authenticated user.
    """
    try:
        # The two stored-row reads are independent; run them concurrently
        # rather than serially on the token-validation hot path. Neither
        # raises — both degrade internally.
        (created_at, last_login), organization = await asyncio.gather(
            _resolve_profile_timestamps(current_user, user_service),
            _resolve_organization_summary(current_user, organization_repository),
        )

        # Build extended user profile
        user_info = UserInfoResponse(
            user_id=current_user.user_id,
            username=current_user.username,
            email=current_user.email,
            display_name=current_user.display_name,
            created_at=created_at,
            is_dev_user=current_user.is_dev_user,
            roles=(
                current_user.roles if current_user.roles else ["user"]
            ),  # Ensure roles are included; least privilege when absent
            last_login=last_login,
            organization=organization,
        )

        logger.debug(f"User profile requested: {current_user.user_id}")
        return user_info

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get user profile failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not retrieve user profile")


def _preferences_service(
    user_service: Optional[IUserPreferences] = Depends(get_user_service_optional),
) -> IUserPreferences:
    """The account store behind the preferences, which cannot be answered
    without it: 503, never a default passed off as the caller's choice."""
    if user_service is None:
        raise HTTPException(status_code=503, detail="User service not available")
    return user_service


def _preferences_of(user: Any) -> UserPreferences:
    knowledge = get_settings().knowledge
    return UserPreferences(
        use_runbooks=user.use_runbooks,
        use_builtin_runbooks=user.use_builtin_runbooks,
        defaults=RunbookDefaults(
            use_runbooks=knowledge.investigation_runbooks_default,
            use_builtin_runbooks=knowledge.investigation_builtin_runbooks_default,
        ),
    )


@router.get("/me/preferences", response_model=UserPreferences)
@trace("auth_get_preferences")
async def get_preferences(
    current_user: DevUser = Depends(require_authentication),
    user_service: IUserPreferences = Depends(_preferences_service),
) -> UserPreferences:
    """What the caller's new cases start with, and the deployment's defaults."""
    user = await user_service.get_user(current_user.user_id)
    if user is None:
        raise NotFoundError("User", current_user.user_id)
    return _preferences_of(user)


@router.put(
    "/me/preferences",
    response_model=UserPreferences,
    responses=conflict_response(
        DUPLICATE_REQUEST,
        lead="This request changed nothing: send it after `Retry-After`. ",
    ),
)
@trace("auth_set_preferences")
async def set_preferences(
    request: UserPreferencesUpdate,
    current_user: DevUser = Depends(require_authentication),
    user_service: IUserPreferences = Depends(_preferences_service),
) -> UserPreferences:
    """Save what the caller's new cases start with.

    Both values are sent; null is the deployment's default. No existing case
    changes: a case's own values are set with `PUT /cases/{case_id}/runbook-use`.
    """
    user = await user_service.set_runbook_preferences(
        current_user.user_id, **request.model_dump()
    )
    return _preferences_of(user)


class AvailableScopesResponse(BaseModel):
    """Knowledge-base scopes the calling user may publish to."""

    scopes: List[str]


@router.get("/me/available-scopes", response_model=AvailableScopesResponse)
@trace("auth_available_scopes")
async def get_available_scopes(
    request: Request,
    current_user: DevUser = Depends(require_authentication),
) -> AvailableScopesResponse:
    """Return the scopes the calling user can target for team collaboration.

    ``personal`` (author-only) is always available.

    ``team`` is reported only when the deployment is team-enabled
    (``team_service`` is wired — a Cloud collaboration feature, unwired in
    standalone) AND the caller actually belongs to at least one Team, since a
    user with no Team has nothing to target.

    ``global`` is the platform tier, so it is reported only when the caller
    may author global content: under a single tenant, a ``platform_admin``;
    under ``TENANT_PROVIDER=multi``, nobody, because global content is seeded
    by the audited ``kb_seed`` path (#2335). The answer comes from
    ``is_global_authoring_allowed``; the publish routes (upload, convert,
    manual authoring) refuse the rest. Offering a target the backend then
    refuses is the drift this endpoint exists to prevent.

    Scopes are returned narrowest-to-widest: ``personal | team | global``.
    """
    scopes = ["personal"]

    team_service = getattr(request.app.state, "team_service", None)
    if team_service:
        team_ids = await team_service.list_all_user_team_ids(current_user.user_id)
        if team_ids:
            scopes.append("team")

    if is_global_authoring_allowed(current_user.is_platform_admin()):
        scopes.append("global")

    return AvailableScopesResponse(scopes=scopes)


@router.get(
    "/health",
    responses={
        503: {
            "description": (
                "The health check itself failed. The body keeps the same shape "
                "as a successful report — `status` plus a static `error` — so a "
                "caller reading the body is unaffected by the status code."
            )
        }
    },
)
@trace("auth_health_check")
async def auth_health_check(request: Request):
    """Authentication system health check

    Returns the status of authentication services including token management
    and user storage systems.
    """
    # `request` is what the probe reads: check_auth_services_health resolves the
    # revocation store and user store off `request.app.state` (39807ebe moved
    # them there when the Service Locator went away) and cannot be called
    # without it. Kept out of the docstring deliberately — FastAPI publishes
    # that verbatim as this operation's public OpenAPI description.
    try:
        # Use clean health check dependency
        health_status = await check_auth_services_health(request)

        # Add timestamp
        health_status["authentication"]["timestamp"] = to_json_compatible(
            datetime.now(timezone.utc)
        )

        return health_status["authentication"]

    except Exception as e:
        logger.error(
            f"Auth health check failed: {exception_log_name(e)}", exc_info=True
        )
        # 503, not 200. This arm reports that the probe itself failed, and a
        # 200 makes that indistinguishable from a healthy service to anything
        # gating on the status code — which is how a TypeError here went
        # unnoticed for seven months. The body is unchanged, so a caller that
        # reads `status`/`error` rather than the code is unaffected.
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "timestamp": to_json_compatible(datetime.now(timezone.utc)),
                "error": "Auth health check failed",
            },
        )


async def _revoke_account_wide(auth_service: Any, user_id: str) -> tuple[bool, bool]:
    """Revoke every outstanding token for ``user_id``: whether it completed, and
    whether a watermark is in force when it did not.

    Reported rather than raised. Logout then tries to revoke the presented token
    by its jti; once that lands the caller IS signed out, and failing the request
    would claim otherwise. But a silent failure would be worse than either: the user
    asked to sign out and would be told they had, while their other clients kept
    running. False means the account-wide revocation did not complete, which may
    leave a watermark in force, refusing every token issued up to it (#3149);
    the boolean is what lets the client say which actually happened.
    """
    try:
        await auth_service.revoke_user_tokens(user_id)
    except Exception as e:
        # Deliberately not re-raised: see above.
        logger.error(
            f"Account-wide revocation did not complete for {user_id}: "
            + revocation_outcome(
                e,
                "Their outstanding tokens are STILL VALID; logout then tries to "
                "revoke the presented one by its jti.",
            )
        )
        watermark_in_force = revocation_watermark(e) is not None
    else:
        return True, False
    return False, watermark_in_force


async def _end_idp_session_best_effort(
    request: Request, session_id: Optional[str], user_id: str
) -> None:
    """End the IdP session behind ``session_id``, swallowing every failure.

    ``user_id`` is the authenticated caller's: the service ends the IdP session
    only when the FaultMaven session is theirs, since ``session_id`` is the
    caller's ``X-Session-Id`` header and names whatever session they choose.

    Separated from the endpoint so the swallowing is explicit and narrow. This
    runs *after* the local token is revoked, so there is nothing a caller could
    usefully do with a failure here: the sign-out already happened, and the only
    consequence is that the IdP session outlives it — the pre-existing
    behaviour. Raising would turn a successful logout into a 500.

    Silent when SSO is not configured (local mode mounts no service) or the
    client sent no session id.
    """
    if not session_id:
        return
    service = getattr(request.app.state, "sso_login_service", None)
    if service is None:
        return
    try:
        ended = await service.end_idp_session(session_id, user_id=user_id)
    except Exception as e:  # pragma: no cover - service is already fail-soft
        logger.warning(f"IdP session teardown raised, ignoring: {type(e).__name__}")
        return
    if ended:
        logger.info("IdP session ended server-side on logout")


@router.post(
    "/users/{user_id}/revoke-tokens",
    response_model=RevokeUserTokensResponse,
    responses=REVOCATION_INCOMPLETE_RESPONSES,
)
@trace("auth_revoke_user_tokens")
async def revoke_user_tokens(
    user_id: str,
    request: Request,
    operator: DevUser = Depends(require_platform_admin),
    user_store=Depends(get_user_store),
    scope: OperatorUserScope = Depends(get_operator_user_scope),
) -> RevokeUserTokensResponse:
    """Revoke all tokens for a user in the operator's own organization.

    Writes a per-user revocation watermark to the shared revocation store; the
    request path and both token generators then reject every token for this
    user issued at or before that instant (#769). A store write failure is a
    500 — an admin must never get a revocation confirmation while the user's
    tokens keep authenticating. Its `x-error-code` says whether a revocation
    is known to be in force.

    Unknown ``user_id`` is a 404 rather than a vacuous success. The watermark
    write would succeed for any string, so an admin who pastes a username (or
    mistypes an id) while containing a compromised account would otherwise get
    a "revoked" confirmation while the real account kept authenticating —
    the same false-confirmation failure this endpoint was fixed for.

    The revocation happens BEFORE that lookup and is never conditional on it.
    Gating on it would let an auth-DB blip answer "user not found" to an admin
    containing a live compromise, having revoked nothing (see #703, where
    exactly that DB froze). Revocation only needs Redis, so it runs on Redis
    alone; the lookup only shapes the response. A watermark written for an id
    that turns out not to exist is inert and expires on its own.

    Since #1043 the lookup distinguishes its two outcomes, so this endpoint
    reports them differently: a completed lookup that matched nothing is the
    404 above, while a lookup that could not run returns **200** naming the
    revocation as landed and the identity as unverified. It has to be a 200 —
    the tokens really are dead, and a 5xx here would tell the admin the
    containment failed and send them to do it again.

    **Under multi-tenancy the tenant predicate runs FIRST, and that reorders the
    above** (#1318). Writing a revocation watermark for another tenant's user is
    itself the cross-tenant mutation, so it cannot follow the check — the
    containment-before-identity ordering only holds where every account is the
    operator's to contain. The consequence is stated rather than hidden: under
    ``multi`` a membership store that cannot answer refuses the revocation
    instead of performing it, which is the fail-closed direction for an
    authorization predicate and the opposite of the #703 trade-off this route
    otherwise makes. Under ``single`` — the standalone deployment #703 was found
    on, and what cloud runs today — nothing is consulted and the ordering below
    is exactly as it was. Both refusals answer what an unknown id answers, so
    neither confirms that the account exists.
    """
    # Ahead of the revocation, and outside the try: this is the mutation gate,
    # not part of the best-effort containment path below.
    if not await scope.admits(operator, user_id):
        logger.warning(
            "Refused a cross-tenant token revocation; nothing was revoked",
            extra={"operator_user_id": operator.user_id},
        )
        raise HTTPException(
            status_code=404,
            detail=(
                f"No such user: '{user_id}' — nothing was revoked. "
                "Verify the user ID."
            ),
        )

    try:
        auth_service = getattr(request.app.state, "auth_service", None)
        if auth_service is None:
            raise HTTPException(
                status_code=503,
                detail="Authentication service unavailable. Please check server startup logs.",
            )

        # Raises TokenRevocationIncomplete on store failure, answered below.
        revoked_before = await auth_service.revoke_user_tokens(user_id)

        try:
            resolved = await user_store.get_user(user_id)
        except UserLookupFailed as exc:
            # The watermark is already written, so the containment the admin
            # asked for HAS happened. Only the identity check is unavailable.
            # Reporting this as a failure — which the generic 500 below would —
            # would send them to revoke again during an incident, chasing a
            # store outage that never touched the revocation.
            # ``target_user_id``, not ``user_id``: the id is the path
            # parameter this admin typed, and ``user_id`` is the key the log
            # chain reserves for the VERIFIED actor
            # (``ClientConfig.add_request_context`` fills it only when the
            # record does not already carry one, so an explicit caller-supplied
            # value displaces the operator). The actor is named beside it,
            # from the token (fm#1461).
            logger.error(
                "Revoke-tokens: the watermark was written, but the user lookup "
                "FAILED so the id could not be confirmed",
                extra={
                    "operator_user_id": operator.user_id,
                    "target_user_id": loggable_id(user_id),
                    "lookup": exc.lookup,
                },
                exc_info=True,
            )
            return RevokeUserTokensResponse(
                message=(
                    "All tokens revoked for user. NOTE: the user store did not "
                    "answer, so this id could not be confirmed to exist — the "
                    "revocation landed regardless. Verify the id once the store "
                    "recovers."
                ),
                revoked_before=revoked_before.isoformat(),
            )

        if resolved is None:
            logger.warning(
                "Revoke-tokens called for an unresolvable user_id; watermark "
                "written anyway (the lookup completed and matched nothing)",
                extra={
                    "operator_user_id": operator.user_id,
                    "target_user_id": loggable_id(user_id),
                },
            )
            # Say that the revocation landed. A bare "user not found" would be
            # actively misleading: the admin would assume nothing happened and
            # that they still need to act, which is the false-signal problem
            # this endpoint was fixed for, inverted.
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Revocation recorded for '{user_id}', but no such user "
                    "exists — verify the user ID."
                ),
            )

        logger.info(
            "Revoked all tokens for user",
            extra={
                "operator_user_id": operator.user_id,
                "target_user_id": user_id,
                "revoked_before": revoked_before.isoformat(),
            },
        )
        return RevokeUserTokensResponse(
            message="All tokens revoked for user",
            revoked_before=revoked_before.isoformat(),
        )

    except HTTPException:
        raise
    except TokenRevocationIncomplete as e:
        raise revocation_incomplete(e, user_id)
    except Exception as e:
        logger.error(f"Token revocation failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Token revocation failed")
