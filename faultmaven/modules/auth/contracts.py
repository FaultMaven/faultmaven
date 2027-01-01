"""Auth Module Contracts

This module defines the public interfaces (contracts) for the Auth vertical module.
Other modules should import from here, not from infrastructure or domain directly.

Following the design in module-organization-design.md:
- Vertical modules expose contracts through contracts.py
- Domain services use these contracts for cross-module communication
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Any,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from faultmaven.modules.auth.domain.models.auth import (
    AuthenticatedUser,
    DevUser,
    TokenPair,
)
from faultmaven.modules.auth.domain.models.rbac import (
    BASE_USER_ROLE,
    OPERATOR_GRANTED_ROLES,
    ORG_ADMIN_ROLE,
    PLATFORM_ADMIN_ROLE,
    PLATFORM_ADMIN_ROLE_SET,
    ROLELESS_ACCOUNT_ROLE,
    effective_roles,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

if TYPE_CHECKING:
    from faultmaven.modules.auth.domain.models.user import User


# ============================================================
# DTOs (Data Transfer Objects) for Cross-Module Use
# ============================================================


@dataclass
class UserDTO:
    """Public user representation for cross-module use.

    This DTO exposes only the fields needed by other modules,
    hiding internal auth implementation details.
    """

    user_id: str
    username: str
    email: str
    display_name: str
    is_active: bool = True
    roles: Optional[List[str]] = None


@dataclass
class SessionDTO:
    """Public session representation for cross-module use."""

    session_id: str
    user_id: str
    created_at: datetime
    expires_at: Optional[datetime] = None
    is_valid: bool = True


@dataclass
class OAuthAuthorizationDTO:
    """Data Transfer Object for OAuth authorization request.

    Used in the Dashboard-centric authentication flow where the Dashboard
    acts as IdP and issues authorization codes for the Extension.
    """

    client_id: str
    redirect_uri: str
    state: str
    code_challenge: str
    code_challenge_method: str = "S256"
    scope: str = "openid profile email"


@dataclass
class OAuthTokenDTO:
    """Data Transfer Object for OAuth token response."""

    access_token: str
    refresh_token: str
    user_id: str
    username: str
    token_type: str = "Bearer"
    expires_in: int = 900  # 15 minutes
    refresh_expires_in: int = 604800  # 7 days


@dataclass
class OAuthCodeDTO:
    """Internal representation of authorization code.

    This is stored temporarily (10 minutes) during the OAuth flow
    and includes PKCE challenge for verification.
    """

    code: str
    user_id: str
    redirect_uri: str
    code_challenge: str
    expires_at: datetime
    used: bool = False
    #: Organization the authorizing session was bound to (#872). The user row
    #: carries no organization, so under multi-tenant this is the only place the
    #: tenant survives the hop from the authenticated authorize request to the
    #: unauthenticated token exchange. Under single-tenant it holds the Standalone
    #: sentinel (what the request was bound to), which is also what
    #: ``resolve_billing_organization`` would supply on its own — so it changes
    #: nothing there. Optional because a code issued before this field existed
    #: carries none, and an absent value must mint an unusable claim rather than a
    #: guessed one.
    organization_id: Optional[str] = None
    #: The authorize leg's pre-read capture, as epoch seconds (#831). The code
    #: is a non-revocable hand-off artifact, so it carries the basis of the
    #: state it was minted from; the exchange stamps ``iat`` from the older of
    #: this and its own capture, so a revoke-all landing between the legs
    #: kills the minted pair. Epoch seconds, not an isoformat string — a
    #: number cannot be naive, and it rides the generic JSON round-trip
    #: unaided. Optional for the same rolling-deploy reason as
    #: ``organization_id``; absent falls back to the exchange leg's capture.
    state_read_at: Optional[float] = None
    #: The client the code was issued to (#2750). The exchange refuses any
    #: other ``client_id``, and refuses a code carrying none.
    client_id: Optional[str] = None


@dataclass
class AuthTokenDTO:
    """Data Transfer Object for authentication token response.

    Used by both Local and Cloud modes for uniform token format.
    Per iam-design.md, both modes use JWT tokens with identical structure.
    """

    access_token: str
    refresh_token: str
    user_id: str
    username: str
    email: str
    display_name: str
    roles: List[str]
    session_id: Optional[str] = None
    token_type: str = "Bearer"
    expires_in: int = 900  # 15 minutes (in seconds)
    refresh_expires_in: int = 604800  # 7 days (in seconds)
    auth_mode: str = "local"  # "local" or "oauth"


# ============================================================
# Repository Contracts
# ============================================================


class IUserRepository(Protocol):
    """Repository interface for User persistence operations."""

    async def save(self, user: "User") -> "User":
        """Save user to persistence layer."""
        ...

    async def get(self, user_id: str) -> Optional["User"]:
        """Retrieve user by ID."""
        ...

    async def get_by_username(self, username: str) -> Optional["User"]:
        """Retrieve user by username."""
        ...

    async def get_by_email(self, email: str) -> Optional["User"]:
        """Retrieve user by email."""
        ...

    async def get_by_sso(self, provider: str, provider_id: str) -> Optional["User"]:
        """Retrieve user by external SSO subject (provider + provider_id).

        Returns the user linked to this IdP subject, or None if no user is
        linked. The (provider, provider_id) pair is unique (users_sso_unique).
        Returns None if either argument is empty — a password user has NULL sso
        fields and must never resolve from an empty subject.
        """
        ...

    async def list(self, limit: int = 50, offset: int = 0) -> tuple[List["User"], int]:
        """List users with pagination."""
        ...

    async def delete(self, user_id: str) -> bool:
        """Delete user by ID."""
        ...


class IUserQuery(Protocol):
    """Read-only user query interface (for high fan-in scenarios)."""

    async def get_user(self, user_id: str) -> Optional["User"]:
        """Get user by ID (read-only)."""
        ...

    async def get_by_email(self, email: str) -> Optional["User"]:
        """Get user by email (read-only)."""
        ...


class IUserPreferences(Protocol):
    """What an account's new cases start with."""

    async def get_user(self, user_id: str) -> Optional["User"]: ...

    async def set_runbook_preferences(
        self,
        user_id: str,
        *,
        use_runbooks: Optional[bool],
        use_builtin_runbooks: Optional[bool],
    ) -> "User":
        """Save both; ``None`` is the deployment's default. ``NotFoundError``
        when there is no such account."""
        ...


# ============================================================
# Service Contracts
# ============================================================


class IAuthService(ABC):
    """Interface for authentication business logic."""

    pass


class IOAuthService(ABC):
    """Contract for OAuth authentication operations.

    This interface defines the boundary between the auth module
    and the rest of the system for OAuth-based authentication.
    All OAuth operations must go through this abstraction.

    Implements OAuth 2.0 Authorization Code Flow with PKCE for
    Dashboard-centric authentication (Dashboard acts as IdP for Extension).
    """

    # @abstractmethod where its neighbours have none, deliberately. The other
    # members of this ABC fail LOUDLY when an implementation omits them — an
    # inherited `...` returns None and `code = None` breaks the flow at once.
    # This one fails SILENTLY: the route's gate would pass, `create_authorization
    # _code` would keep working, and #1053 would be back with no error and no
    # failing test. Absence must be refused at construction, not at request time.
    # Do not "harmonise" this decorator away.
    @abstractmethod
    async def validate_authorization_request(
        self,
        request: OAuthAuthorizationDTO,
        user_id: Optional[str] = None,
    ) -> None:
        """Check an authorization request against OAuth policy.

        Exposed so the consent leg of the flow can refuse a request *before*
        rendering a consent screen for it (#1053), rather than leaving both
        checks to ``create_authorization_code``. That method still calls this,
        so minting a code cannot bypass the policy no matter which route runs.

        Args:
            request: OAuth authorization request parameters
            user_id: Authenticated user, for the audit log only

        Raises:
            InvalidRequestError: If client_id, redirect_uri, or
                code_challenge_method is not permitted.
        """
        ...

    async def create_authorization_code(
        self,
        user_id: str,
        request: OAuthAuthorizationDTO,
        organization_id: Optional[str] = None,
    ) -> str:
        """Generate authorization code for OAuth flow.

        Args:
            user_id: Authenticated user's ID from Dashboard session
            request: OAuth authorization request parameters (includes PKCE challenge)
            organization_id: Organization the authorizing session is bound to
                (#872). Captured here because the token exchange that follows is
                unauthenticated and the user row carries no organization.

        Returns:
            Authorization code (short-lived, single-use, 10 minutes)

        Raises:
            InvalidRequestError: If request parameters invalid
        """
        ...

    async def exchange_code_for_token(
        self, code: str, code_verifier: str, redirect_uri: str, client_id: str
    ) -> OAuthTokenDTO:
        """Exchange authorization code for access token.

        Args:
            code: Authorization code from authorization endpoint
            code_verifier: PKCE code verifier (proves client owns code_challenge)
            redirect_uri: Must match original redirect_uri
            client_id: Must match the client the code was issued to (#2750)

        Returns:
            Access token and user information

        Raises:
            InvalidGrantError: If code invalid, expired, or already used
            PKCEVerificationError: If code_verifier doesn't match code_challenge
        """
        ...

    async def validate_token(self, token: str) -> Optional[str]:
        """Validate access token and return user_id.

        Args:
            token: Access token from Authorization header

        Returns:
            user_id if token valid, None otherwise. A store read failure or any
            other unexpected exception propagates, never ``None`` (#2165).
        """
        ...

    async def refresh_access_token(
        self, refresh_token: str, client_id: str
    ) -> OAuthTokenDTO:
        """Refresh access token using refresh token.

        Args:
            refresh_token: Valid refresh token
            client_id: OAuth client ID. Must match the client the token names;
                a token naming none is bound to it if it is a known client (#2750)

        Returns:
            New access token and rotated refresh token

        Raises:
            InvalidRequestError: client_id is over 255 characters (#2765).
            InvalidGrantError: If refresh token invalid, expired, or revoked.
                A store read failure or any other unexpected exception
                propagates (#2165).
        """
        ...

    async def revoke_token(self, token: str, *, client_id: Optional[str]) -> None:
        """Revoke access token (logout).

        Args:
            token: Access token to revoke
            client_id: The requesting client, when the request names one. A
                token naming another client is not revoked (#2765).

        Raises:
            TokenClientMismatchError: The token names another client.
        """
        ...

    async def revoke_refresh_token(
        self, refresh_token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke refresh token (prevents future token refresh).

        Args:
            refresh_token: Refresh token to revoke
            client_id: See ``revoke_token`` (#2765).

        Raises:
            TokenClientMismatchError: The token names another client.
        """
        ...


class ILocalAuthService(ABC):
    """Contract for Local Mode authentication operations.

    Per iam-design.md, this interface handles authentication for
    self-hosted/single-user deployments using simple username/password.

    Local mode uses JWT tokens (same as OAuth mode) for middleware uniformity.
    The only difference is the signing algorithm (HS256 vs RS256).
    """

    async def login(
        self, username: str, password: Optional[str] = None
    ) -> AuthTokenDTO:
        """Authenticate user with username/password.

        Args:
            username: User's username
            password: Optional password (for enhanced security)

        Returns:
            JWT access token and user information

        Raises:
            AuthenticationError: If credentials invalid
        """
        ...

    async def register(
        self,
        username: str,
        email: str,
        display_name: str,
        password: Optional[str] = None,
    ) -> AuthTokenDTO:
        """Register new user account.

        Args:
            username: Desired username
            email: User's email address
            display_name: User's display name
            password: Optional password

        Returns:
            JWT access token and user information

        Raises:
            UserExistsError: If username or email already taken
        """
        ...

    async def validate_token(self, token: str) -> Optional[str]:
        """Validate access token and return user_id.

        Args:
            token: Access token from Authorization header

        Returns:
            user_id if token valid, None otherwise. A store read failure or any
            other unexpected exception propagates, never ``None`` (#2165).
        """
        ...

    async def refresh_access_token(self, refresh_token: str) -> AuthTokenDTO:
        """Refresh access token using refresh token.

        Args:
            refresh_token: Valid refresh token

        Returns:
            New access token and rotated refresh token

        Raises:
            InvalidGrantError: If refresh token invalid or expired. A store
                read failure or any other unexpected exception propagates
                (#2165).
        """
        ...


class IOAuthCodeRepository(ABC):
    """Storage abstraction for OAuth authorization codes.

    This repository handles persistence of short-lived authorization codes
    during the OAuth flow. Implementation can use Redis, PostgreSQL, or
    in-memory storage depending on deployment configuration.

    The storage is owned by the auth module - no other modules should
    access OAuth codes directly.
    """

    async def save_code(self, code_data: OAuthCodeDTO) -> None:
        """Store authorization code with PKCE challenge.

        Args:
            code_data: Authorization code and associated metadata

        The code should expire automatically after 10 minutes (TTL).
        """
        ...

    async def get_code(self, code: str) -> Optional[OAuthCodeDTO]:
        """Retrieve authorization code data.

        Args:
            code: The authorization code

        Returns:
            Code data if found and not expired, None otherwise
        """
        ...

    async def claim_code(self, code: str) -> bool:
        """Atomically claim the code for single use.

        Returns True for exactly one caller, however many redeem the same code
        concurrently; False for every other caller and for a code that is
        already claimed, expired, or unknown.

        Atomicity is the contract, not an implementation detail: a read-then-
        write split across two calls lets two callers both observe an unclaimed
        code and both mint a token pair, which is the replay RFC 6749 §4.1.2
        requires the server to prevent. Implementations must delegate the
        arbitration to their store (``SET NX``, a conditional ``UPDATE``, a held
        lock) rather than deciding it in Python between two round trips.

        Callers must treat a False return as "someone else redeemed this" and
        refuse, and must call this only at the point they are otherwise
        committed to minting — a claim spent before fallible work burns the
        user's code on a transient failure.

        Args:
            code: The authorization code to claim

        Returns:
            True if this caller won the claim, False otherwise.
        """
        ...

    async def delete_expired_codes(self) -> int:
        """Clean up expired codes (maintenance operation).

        Returns:
            Count of codes deleted
        """
        ...


@runtime_checkable
class ISessionService(Protocol):
    """Session service interface for cross-module use.

    Provides session operations needed by other modules (e.g., case module).
    This is the public contract for session management.
    """

    async def get_session(
        self, session_id: str, validate: bool = True
    ) -> Optional[SessionDTO]:
        """Get session by ID with optional validation.

        Args:
            session_id: The session's unique identifier
            validate: Whether to validate session is active and not expired

        Returns:
            SessionDTO if found (and valid if validate=True), None otherwise
        """
        ...

    async def validate_session(self, session_id: str) -> bool:
        """Check if session is valid and not expired.

        Args:
            session_id: The session's unique identifier

        Returns:
            True if session is valid and active, False otherwise
        """
        ...


# ============================================================
# SSO (external IdP) identity port — ADR-015
# ============================================================


@dataclass(frozen=True)
class SSOIdentity:
    """A normalized identity returned by an external IdP after authentication.

    ``provider`` + ``provider_user_id`` is the stable subject FaultMaven uses to
    look up or provision a user (never the email — emails change). ``email`` and
    ``email_verified`` come straight from the IdP. ``organization_id`` is the
    IdP's own organization identifier (e.g. a WorkOS ``org_...``); under
    multi-tenant it is resolved through ``ISSOOrgMappingRepository`` to the
    FaultMaven organization the login lands in (ADR-010 P2). Single-tenant
    ignores it — there is one organization.

    ``provider_session_id`` is the IdP's own session identifier, needed to end
    that session at logout. It is the IdP's session, not FaultMaven's: clearing
    a FaultMaven session leaves the IdP's alive, so the next sign-in is answered
    silently and "log out" does not mean logged out. Optional because not every
    provider exposes one, and a provider that does not simply cannot offer
    single-logout.
    """

    provider: str
    provider_user_id: str
    email: str
    email_verified: bool
    display_name: str | None = None
    organization_id: str | None = None
    provider_session_id: str | None = None


class ISSOIdentityProvider(ABC):
    """Hosted-login SSO provider port: build an authorization URL, exchange a code.

    Implemented by an infrastructure adapter (e.g. WorkOS AuthKit). Concrete
    adapters are the only code that imports a vendor SDK; this port stays
    vendor-free so it is import-safe in every deployment.
    """

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Stable provider key persisted on the user (e.g. ``"workos"``)."""

    @abstractmethod
    def build_authorization_url(
        self, *, state: str, screen_hint: str | None = None
    ) -> str:
        """Return the IdP hosted-login URL to redirect the browser to.

        Args:
            state: an opaque CSRF token the caller mints and later verifies when
                the IdP redirects back to the callback.
            screen_hint: which screen the hosted login should open on —
                ``"sign-up"`` or ``"sign-in"``. ``None`` leaves it to the
                provider, which is what every returning-user path wants.

                This exists because a hosted login opens on **sign-in** by
                default, so a first-time visitor following "try it" from the
                marketing site was shown a form for an account they do not have
                (website#42). A provider with no such concept ignores it: the
                hint is a preference about presentation, never about who may
                authenticate, and it grants nothing.

                The value reaches this port from a **public, unauthenticated**
                query parameter, and is constrained to a closed set at the API
                boundary (``modules/auth/api/sso.py``) rather than here. Note
                what that constraint is and is not for: the shipped WorkOS
                adapter ``urlencode``s its parameters, so a free string could
                not inject into the authorization URL. The closed set exists
                because a third value is a caller's bug that should fail
                loudly, and because a published parameter's accepted values are
                part of the contract. An adapter that built the URL by
                concatenation would make it load-bearing instead.
        """

    @abstractmethod
    def exchange_code(self, code: str) -> SSOIdentity:
        """Exchange an authorization code for a normalized identity.

        Raises:
            SSOAuthenticationError: if the IdP rejects the code, or the exchange
                fails for any reason.
        """

    def build_logout_url(
        self, *, provider_session_id: str, return_to: str | None = None
    ) -> str | None:
        """Return the IdP URL that ends ``provider_session_id``, or None.

        Ending the FaultMaven session is not a logout on its own: the IdP holds
        its own session in the browser, so the next authorization request is
        answered without a prompt and the account cannot be switched. Visiting
        this URL is what actually ends it.

        ``return_to`` names where the IdP should send the browser afterwards.
        Providers generally require it to be **pre-registered** with them, so an
        unregistered value is a failed logout rather than a redirect elsewhere —
        it is a deployment setting, not a per-request choice.

        Returning ``None`` is a supported answer, not a failure — a provider may
        offer no single-logout, and callers degrade to today's behaviour rather
        than failing the logout. Implementations must not raise: a logout that
        blows up leaves the caller more signed-in than before.
        """
        return None

    def revoke_session(self, *, provider_session_id: str) -> bool:
        """End ``provider_session_id`` at the IdP directly. True if it ended.

        The server-side counterpart to :meth:`build_logout_url`, and the reason
        both exist: the URL only works if the browser completes a third-party
        navigation *after* local state is gone. A closed tab, a dropped network
        or a blocked request leaves the IdP session alive with nothing able to
        end it. This path does not depend on the browser at all.

        ``False`` means "not ended" for any reason — no single-logout support, a
        provider error, an already-dead session. Like the URL builder, it must
        not raise: this runs inside a logout that has already revoked the local
        token, and failing here would report a failed sign-out for one that
        largely succeeded.
        """
        return False

    @abstractmethod
    def ensure_personal_organization(self, *, external_id: str, name: str) -> str:
        """Return the id of the personal IdP organization, without a member.

        The IdP half of a personal tenant (#1045, ADR-016 D5) is an organization
        that exists to hold exactly one member. :meth:`ensure_personal_membership`
        adds the member once the tenant has committed: a member's sign-ins report
        the organization, and one that is not mapped refuses them all.

        **Must be idempotent in ``external_id``.** The caller derives that value
        deterministically from the subject and calls this before it writes
        anything of its own, so a retry after a failed database commit has to
        find the organization the previous attempt created rather than mint a
        second one.

        Raises
        :class:`~faultmaven.modules.auth.exceptions.SSOProvisioningError` on any
        failure, with no provider detail attached — this runs inside an
        unauthenticated callback, which must not become an error oracle.

        **Abstract rather than a raising default.** A default that raised would
        be indistinguishable at the call site from a provider outage, and would
        let a provider silently ship without the capability; making it abstract
        moves that from a runtime refusal to a construction-time one.
        """

    @abstractmethod
    def ensure_personal_membership(
        self, *, provider_user_id: str, organization_id: str
    ) -> None:
        """Make the subject a member of the organization its tenant recorded.

        Idempotent, whatever membership state a previous attempt left. **Never
        creates an organization**: one deleted at the IdP is a failure, because a
        new one would have no mapping. Raises, and is abstract, like the above.
        """


class ISSOOrgMappingRepository(ABC):
    """IdP organization → FaultMaven ENTERPRISE lookup port (ADR-017 D9).

    Read on the **unauthenticated** SSO callback, before any tenant is bound,
    which is why the backing table is deliberately not RLS-tenanted: every
    tenant-scoped table is unreadable at that point. A mapping row carries only
    an identifier equivalence, never tenant data.

    Operators create the mapping out of band
    (the ``fm-provision-sso-org`` command); there is no self-service path, so
    an unmapped IdP organization is a fail-closed login, not a JIT tenant.
    """

    @abstractmethod
    async def get_enterprise_id(
        self, provider: str, provider_org_id: str
    ) -> Optional[str]:
        """Return the mapped FaultMaven enterprise id, or None if unmapped.

        Args:
            provider: SSO provider key (e.g. ``"workos"``).
            provider_org_id: The IdP's organization identifier.
        """


#: The operator's ``--next-login`` choice, as
#: ``sso_personal_enterprises.retirement_state`` stores it. An account still
#: anchored to the retired tenant is given no new personal enterprise.
RETIREMENT_POLICY_REFUSE = "refuse"

#: The retirement releases an account still anchored to it: an org-less sign-in
#: may provision a brand-new personal enterprise for the same subject.
#:
#: Under ADR-017 D3 ``users.enterprise_id`` is NOT NULL, so the release is this
#: **recorded value** rather than the cleared anchor it used to be: the account
#: stays anchored to the enterprise the retirement fenced, and
#: ``account_anchor.releases_provisioning`` reads the policy off the subject row
#: to decide. A positive value is the safer spelling in any case — an absence
#: can be produced by a half-finished retirement, and this cannot.
RETIREMENT_POLICY_FRESH_TENANT = "fresh_tenant"


@dataclass(frozen=True)
class RetiredIdPOrganization:
    """What the IdP confirmed of its half of a retirement.

    Every field reports what the IdP answered, never what was intended: an
    organization it answers "not found" for is ``organization_deleted=False`` and
    ``organization_absent=True``. That does not say who removed it: a client may
    retry a delete that got no answer, and the retry of one that landed is
    answered "not found". ``memberships_deleted`` counts confirmed deletes only,
    so it can be lower than what this call removed.
    """

    organization_absent: bool
    memberships_deleted: int
    organization_deleted: bool


class ISSOTenantRetirementProvider(ABC):
    """IdP-side teardown of a personal tenant — the **operator** path only.

    Deliberately a port of its own rather than three more methods on
    :class:`ISSOIdentityProvider`. Nothing in the login flow may take an IdP
    organization down, so putting the capability on the login port would hand
    every login-path double a destructive method it must never call, and would
    make every existing fake declare it. An adapter implements both ports; the
    operator command asks for this one.
    """

    @abstractmethod
    def retire_personal_organization(
        self, *, provider_org_id: str
    ) -> "RetiredIdPOrganization":
        """Remove the memberships and the IdP organization named by its **id**.

        Addressed by the ``provider_org_id`` the tenant's own mapping row
        records — **never** by an id re-derived from the subject. The derived
        ``external_id`` is a function of the subject, so a *later* tenant of the
        same subject answers to it too, and a re-run aimed at a retired
        predecessor would delete the live successor's organization. The recorded
        id names one organization and stops naming anything once it is gone.

        Memberships are scoped by organization: a personal organization holds
        one member by construction, and taking the organization down removes any
        the listing did not name. They go first, so an interrupted run never
        leaves a member of an organization nothing points at.

        Idempotent: an organization the IdP answers "not found" for is a completed
        step, reported as ``organization_absent`` rather than raised. Only a
        lookup or a delete that FAILED raises — the caller must be able to tell
        "nothing left to remove" from "this step is not confirmed".

        Raises:
            SSOProvisioningError: the IdP could not be asked, refused, or gave no
                usable answer; its ``memberships_deleted`` counts the deletes
                confirmed before that.
        """

    @abstractmethod
    def delete_user(self, *, provider_user_id: str) -> int:
        """Delete the IdP's user named by its recorded id; how many were deleted.

        Only an erasure calls it (#3569): a retirement leaves the person their
        sign-in. Idempotent: a user the IdP answers "not found" for is a
        completed step, reported as 0.

        Raises:
            SSOProvisioningError: the id is empty, or the IdP could not be asked
                or refused.
        """


@dataclass(frozen=True)
class PersonalEnterpriseRecord:
    """One subject's personal-tenant binding, as the untenanted table holds it.

    The tenant is an ENTERPRISE (ADR-017 D9): that is what isolates, and it is
    what a login has to bind. ``membership_confirmed`` is why this is a record
    rather than a bare id: a login that resolved an existing tenant still has to
    know whether the IdP half was finished, and that answer cannot come from the
    enterprise row.
    """

    enterprise_id: str
    provider_org_id: str
    membership_confirmed: bool


class ISSOPersonalEnterpriseRepository(ABC):
    """IdP subject → the personal FaultMaven enterprise it owns (#1045, D9).

    The sibling of :class:`ISSOOrgMappingRepository`, and untenanted for exactly
    the same reason: both are read on the **unauthenticated** SSO callback,
    before a tenant is bound, and binding the tenant is what the lookup decides.

    It cannot be folded into that port. ``sso_org_mappings`` is keyed on the
    IdP's *organization* id, which a returning individual's login need not
    carry at all; and it is 1:1 per organization, so a personal tenant's row
    there is already spent on the IdP organization that holds the member.
    Membership cannot serve either — every membership table is RLS-tenanted and
    invisible at callback time.

    Writes are hostile-input-facing: the caller is a login, not an operator.
    """

    @abstractmethod
    async def get(
        self, provider: str, provider_user_id: str
    ) -> Optional["PersonalEnterpriseRecord"]:
        """Return the subject's **live** personal-tenant record, or None.

        A retired binding answers ``None``. The row is kept — it carries the
        operator's next-login policy, which is what releases or refuses the next
        sign-in — but answering with it here would resolve the subject straight
        back into the tenant the retirement fenced them out of.
        """

    @abstractmethod
    async def find_by_enterprise(
        self, provider: str, provider_user_id: str, enterprise_id: str
    ) -> bool:
        """Whether this subject's personal tenant lives in ``enterprise_id``.

        It is what lets a company login tell "this account is anchored to a
        personal enterprise I may re-anchor" from "this account belongs to a
        different company" (ADR-016 D5 as amended by ADR-017 D9).
        """

    @abstractmethod
    async def count_created_since(self, provider: str, since: datetime) -> int:
        """How many personal tenants this provider has minted since ``since``.

        Backs the provisioning ceiling: the switch alone bounds nothing, so an
        unauthenticated sign-up loop could exhaust the IdP's organization quota.
        Counting is deliberately global rather than per-subject — the abuse
        shape is many subjects, not one subject retrying.
        """

    @abstractmethod
    async def provision(
        self,
        *,
        provider: str,
        provider_user_id: str,
        provider_org_id: str,
        name: str,
        slug: str,
    ) -> str:
        """Create the tenant for one subject, atomically, and return its
        ENTERPRISE id.

        Writes **three rows in one transaction**: the enterprise, the
        ``sso_org_mappings`` row binding ``provider_org_id`` to it, and the
        ``sso_personal_enterprises`` row binding the subject. No organization
        and no team — those are a billing fact and a consent fact (ADR-017
        D5/D4), and a sign-in knows neither.

        Implementations must be idempotent and race-safe: a second call for the
        same subject, whether sequential or concurrent, returns the enterprise
        the first one created and writes no second tenant. A failure part-way
        must leave nothing behind for a later login to adopt.

        A subject whose previous enterprise was retired with
        ``fresh_tenant`` has its existing row **re-pointed** rather than a
        second one inserted: ``subject`` is the primary key, so there is exactly
        one, and the retirement columns are cleared as part of the move because
        the policy has by then been honoured. The subject's account moves onto
        the new enterprise in the same transaction; if ``account_anchor``'s rule
        no longer permits that, nothing is written and ``SSOProvisioningError``
        is raised.

        No tenant context is bound: every table this writes is outside RLS —
        ``enterprises`` is the tenant, and the two SSO tables are read on the
        unauthenticated callback before one exists.
        """

    @abstractmethod
    async def confirm_membership(self, provider: str, provider_user_id: str) -> None:
        """Record that the IdP-side membership for this subject now exists.

        The IdP membership is established *after* the tenant commits, because a
        membership is what makes the IdP start echoing the organization — and an
        echoed organization with no committed mapping sends every later login
        down the mapped branch to a permanent ``sso_org_unmapped``. This marks
        the IdP half finished so a returning login does not pay a provider
        round-trip to re-confirm it.
        """

    @abstractmethod
    async def retire(self, provider: str, provider_user_id: str) -> bool:
        """Drop the subject's personal binding outright; True if a row was removed.

        Called when a login to a company re-anchors an account that was
        anchored to a personal enterprise. The personal enterprise and its cases
        are deliberately left alone — this is not a migration (#1045 non-goal) —
        but the *binding* must go, or a later unscoped login would resolve the
        user back into a tenant they can no longer enter.

        Deliberately a delete rather than the stamp an operator retirement
        writes: the account no longer lives in a personal tenant at all, so
        there is no next-login policy to record, and a stamped row would tell
        the anchor check the opposite.
        """


# ============================================================
# Operator account directory (the account list's two reads)
# ============================================================


@dataclass(frozen=True)
class AccountMetadata:
    """One user account as the operator's account list shows it: who holds an
    account, in which enterprise, of which kind, and whether it is active.

    Exactly these eleven fields, and the read that builds it selects exactly
    these eleven columns — never the password hash, the SSO provider or
    subject, a token, a preference or the role list. Roles are deliberately
    absent: they are the organization's management vocabulary, reported only
    for the accounts the operator can administer, by a separate read confined
    to the operator's enterprise.
    """

    user_id: str
    enterprise_id: str
    email: str
    display_name: str
    #: ADR-017 D6: ``'individual'`` (a human) or ``'service'`` (an integration's
    #: agent). Closed by the ``users_account_kind_check`` constraint.
    account_kind: str
    #: Which integration a service account serves (``'slack'``); ``None`` for a
    #: human.
    service_channel: Optional[str]
    is_active: bool
    is_email_verified: bool
    last_login_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class IAccountDirectory(Protocol):
    """The two reads behind the operator's account list (``GET /admin/users``).

    Implemented by the user repository: ``users`` is outside row-level
    security (the login path reads it before any tenant is bound), so an
    ordinary query already spans every enterprise. What bounds the
    cross-enterprise read is the column list it selects and the one place that
    calls it — the list's ``TENANT_PROVIDER=multi`` arm, behind the operator
    role, after the access is recorded.
    """

    async def list_account_metadata(
        self,
        *,
        is_active: Optional[bool],
        search: Optional[str],
        enterprise_id: Optional[str],
        limit: int,
        offset: int,
    ) -> Tuple[List[AccountMetadata], int]:
        """One page of accounts across every enterprise, newest first with
        ``user_id`` breaking ties, and the number of matches in all enterprises
        (not the page length), counted with the page.

        ``search`` is a case-insensitive substring of the email or the display
        name, ``%`` and ``_`` taken literally; ``enterprise_id`` narrows the read
        to one enterprise. ``None`` filters nothing. A filter no stored value can
        satisfy (a NUL character, a search longer than any searchable value)
        answers an empty page with a total of 0, and an offset past any row
        count an empty page with the true total — never a database error.
        """
        ...

    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[Any]:
        """The accounts among ``user_ids`` anchored to ``enterprise_id``, in one
        read. An id anchored elsewhere, or naming nobody, is simply absent."""
        ...


# ============================================================
# Team Membership Policy
# ============================================================


async def is_team_member(team_service, user_id: Optional[str], team_id: str) -> bool:
    """Whether ``user_id`` belongs to ``team_id``. Fail-closed.

    The single membership predicate behind every surface that lets a caller
    target a team they name (case share, KB team publish) — extracted so the
    surfaces cannot drift on the rule "you may only share/publish into a team
    you belong to". Each surface raises its own exception type on refusal;
    what is shared is the resolution and its fail-closed semantics:
    no team service wired (standalone), a missing id, or a resolution error
    all answer ``False`` — never a silent allow.

    ``team_service`` is the duck-typed injected service exposing
    ``list_all_user_team_ids`` (RLS-scoped to the caller's org, so a
    foreign-org team id can never resolve as a membership).
    """
    if not team_service or not user_id or not team_id:
        return False
    try:
        return team_id in await team_service.list_all_user_team_ids(user_id)
    except Exception as exc:  # noqa: BLE001 — fail closed on any resolution error
        # Log before answering False: to the caller a resolver outage is
        # indistinguishable from a genuine non-membership refusal, so this
        # line is the only signal that the refusal was infrastructural.
        logging.getLogger(__name__).warning(
            "Team membership resolution failed for user %s / team %s: %s",
            user_id,
            loggable_id(team_id),
            exception_log_name(exc),
        )
        return False


# ============================================================
# Module Exports
# ============================================================

__all__ = [
    # Roles
    "PLATFORM_ADMIN_ROLE",
    "PLATFORM_ADMIN_ROLE_SET",
    "OPERATOR_GRANTED_ROLES",
    "ORG_ADMIN_ROLE",
    "BASE_USER_ROLE",
    "ROLELESS_ACCOUNT_ROLE",
    "effective_roles",
    # DTOs
    "UserDTO",
    "SessionDTO",
    "OAuthAuthorizationDTO",
    "OAuthTokenDTO",
    "OAuthCodeDTO",
    "AuthTokenDTO",
    "SSOIdentity",
    "PersonalEnterpriseRecord",
    "RetiredIdPOrganization",
    "AccountMetadata",
    # Personal-tenant retirement vocabulary
    "RETIREMENT_POLICY_REFUSE",
    "RETIREMENT_POLICY_FRESH_TENANT",
    # Repository Protocols
    "IUserRepository",
    "IUserPreferences",
    "IUserQuery",
    "IOAuthCodeRepository",
    "IAccountDirectory",
    # Policy helpers
    "is_team_member",
    # Service Protocols
    "IAuthService",
    "IOAuthService",
    "ILocalAuthService",
    "ISessionService",
    "ISSOIdentityProvider",
    "ISSOOrgMappingRepository",
    "ISSOPersonalEnterpriseRepository",
    "ISSOTenantRetirementProvider",
]
