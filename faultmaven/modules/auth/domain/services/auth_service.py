"""JWT Authentication Service (TASK-017)

Purpose: Verify, revoke and read JWTs on the request path.

This service does **not** mint tokens. It used to carry a second, independent
signing surface that took a subject id and an ``organization_id`` string and
signed them verbatim — bypassing ``resolve_enterprise_claim``, the tenancy-claim
guard every real mint funnels through (#850). That surface reached no route and
was removed in #853; ``IJWTTokenGenerator`` (``jwt_token_generator``) is the one
mint path.

What remains here:
- Token verification with signature, expiration, issuer, audience validation
- Token revocation via the deployment-wide revocation store (#767)
- Extraction of the request-path identity from verified claims

Design Reference: TASK-017 JWT Authentication & Authorization Middleware
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

import jwt
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from faultmaven.config.settings import REVOCATION_CLOCK_ALLOWANCE, get_settings

if TYPE_CHECKING:
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        ITokenRevocationStore,
    )

from faultmaven.exceptions import ServiceError
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from faultmaven.modules.auth.domain.services.jwt_token_generator import (
    CorruptRevocationEntry,
    max_revocation_entry_ttl,
    refuse_non_ascii_token,
    revocation_entry_ttl,
    revocation_reason,
)
from faultmaven.modules.auth.exceptions import TokenRevocationIncomplete
from faultmaven.modules.auth.infrastructure.metrics.revocation_metrics import (
    revocation_state_unknown_total,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

logger = logging.getLogger(__name__)

#: How many final stamps ``revoke_user_tokens`` writes before it fails closed,
#: when each lands later than ``REVOCATION_CLOCK_ALLOWANCE`` after its capture.
_FINAL_STAMP_ATTEMPTS = 3

#: Exception families that mean "the revocation store could not answer" (#1478).
#:
#: The catch in ``_is_revoked`` is narrowed to these rather than to ``Exception``
#: because the two are not the same finding. A store read failure is a *storage*
#: condition an operator acts on; a ``TypeError`` or ``AttributeError`` is a bug
#: in our own code, and reporting one to a caller as "we could not read the
#: revocation store" sends them — and whoever is paged — after the wrong thing.
#: A programming error therefore propagates unclassified, which still REFUSES
#: the request (as a 500, #2165); what it does not do is get counted, or named,
#: as a storage fault.
#:
#: What actually reaches here, traced per deployment:
#:
#: * **standalone** (``SqlTokenRevocationStore`` on SQLite, since #1469/#828) —
#:   ``sqlalchemy.exc.OperationalError`` for a write lock held past
#:   ``busy_timeout``, a disk-full condition, or the mid-migration window where
#:   ``token_revocations`` is absent. All of those are ``SQLAlchemyError``.
#: * **cloud** (``RedisTokenRevocationStore``, and ``SqlTokenRevocationStore``
#:   on PostgreSQL) — ``redis.exceptions.RedisError`` (connection reset, command
#:   timeout, ``BusyLoadingError`` while a replica loads its RDB) and
#:   ``sqlalchemy.exc.TimeoutError`` for pool exhaustion, which is also a
#:   ``SQLAlchemyError``.
#: * **both** — ``OSError`` beneath either driver (a socket error, ``ENOSPC``),
#:   which is also what the builtin ``ConnectionError`` and ``TimeoutError``
#:   subclass; ``asyncio.TimeoutError`` is the builtin ``TimeoutError`` on the
#:   supported Python versions, and is listed for the reader rather than for
#:   the type system.
#: * **both** — ``CorruptRevocationEntry``, raised by a store at the ONE point
#:   where it turns a persisted watermark into a number. A row that exists and
#:   cannot be interpreted is the purest case of "we could not find out", and
#:   answering it as a generic 401 said "your token was revoked" about a value
#:   nobody could read. It is a dedicated type rather than bare
#:   ``ValueError``/``TypeError`` in this tuple precisely so the tuple stays
#:   narrow: the precision comes from WHERE the store catches (around the
#:   parse of a stored value, where the context proves the cause), not from a
#:   type this classifier would have to trust.
#:
#: ``redis`` is importable in every deployment, cloud extra or not: the core
#: ``fakeredis[lua]`` dependency requires it, and the Redis arm's code is
#: compiled in both deployments even though only cloud resolves it.
STORE_READ_FAILURES: tuple[type[BaseException], ...] = (
    OSError,
    asyncio.TimeoutError,
    SQLAlchemyError,
    RedisError,
    CorruptRevocationEntry,
)


def _failure_family(exc: BaseException) -> str:
    """The most specific ``STORE_READ_FAILURES`` class *exc* is, by name: a
    timeout is a ``TimeoutError`` before it is an ``OSError``."""
    return next(c.__name__ for c in type(exc).__mro__ if c in STORE_READ_FAILURES)


class AuthenticationError(Exception):
    """Raised when authentication fails (invalid token, expired, wrong format)."""

    def __init__(self, message: str, error_code: str = "AUTH_ERROR"):
        self.message = message
        self.error_code = error_code
        super().__init__(message)


class TokenRevocationError(Exception):
    """Raised when token has been revoked."""

    def __init__(self, message: str = "Token has been revoked"):
        self.message = message
        super().__init__(message)


class RevocationStateUnknownError(Exception):
    """The revocation store could not be read, so the request is refused (#1478).

    **A different statement from every other refusal on this path**, which is
    the whole point of it being its own type. ``TokenRevocationError`` says
    *this credential is dead*; ``AuthenticationError`` says *this credential is
    not one we accept*. This one says *we do not know*, and the remedy differs
    accordingly: the caller re-authenticates for the first two and retries for
    this one, while the operator looks at the credential for the first two and
    at storage for this one. Answering all three as a bare 401 made the third
    indistinguishable from the first — and before #1478 it was not answered at
    all, because the check swallowed the failure and ACCEPTED the token.

    Deliberately NOT a subclass of ``AuthenticationError``: three call sites
    catch that type and turn it into "unauthenticated", which would put this
    condition straight back into the shape it exists to escape.

    ``kind`` is the failing exception's class name — the publishable half of a
    storage fault, matching what ``GET /admin/config/status`` reports and what
    the counter is labelled by.
    """

    #: Distinct from every other auth error code, so a client and an operator
    #: can tell "revoked" from "could not find out".
    error_code = "REVOCATION_STATE_UNKNOWN"

    def __init__(
        self,
        kind: str,
        message: str = "Revocation state could not be determined",
    ):
        self.kind = kind
        self.message = message
        super().__init__(message)


class PartialKeyConfigurationError(RuntimeError):
    """Raised when a deployment configures one half of the RSA key pair.

    Half a key pair is an operator error, not a state to recover from. The only
    recovery available here — generating a development pair — would discard the
    half that *was* configured, so recovering is strictly worse than refusing:
    the deployment would come up looking healthy and reject every genuinely
    minted token.

    A ``RuntimeError`` deliberately. ``compose_application`` re-raises
    ``RuntimeError`` in every deployment mode while swallowing other exception
    types into a degraded boot, and a security-configuration refusal must not be
    the thing that degrades.
    """


class AuthService:
    """JWT Authentication Service — the request-path side of JWT handling.

    Handles:
    - Token verification (signature, expiry, issuer, audience, type, jti)
    - Token revocation, per token and per user
    - Extraction of the request-path identity from verified claims

    It mints nothing. Tokens are minted by ``IJWTTokenGenerator``
    (``jwt_token_generator``), which signs from a user object, refuses a
    deactivated account and resolves the organization claim. ``AuthService``
    carried a parallel mint until #853; it reached no route and was removed.

    Under ``AUTH_MODE=oauth`` verification is RS256 against the configured public
    key; under ``AUTH_MODE=local`` it is HS256 against the shared secret.
    ``AuthMode`` admits only those two values, so the RSA-presence branch at the
    end of ``_algorithm`` is unreachable and decides nothing.

    **Both RSA keys must stay configured, even though nothing here signs.**
    ``_load_keys`` runs on every construction and loads the private key as well
    as the public one, and it refuses a half-configured pair rather than filling
    the gap: ``_generate_dev_keys`` replaces **both** halves, so fabricating
    would discard the half that *was* configured. Dropping ``JWT_PRIVATE_KEY``
    from an ``AUTH_MODE=oauth`` deployment — on the reasonable-sounding grounds
    that a verify-only service has no use for it — therefore raises
    ``PartialKeyConfigurationError`` at construction instead of silently
    replacing the configured public key and 401-ing every genuinely minted
    token. Configure both halves, or neither.

    Token revocation is tracked via the deployment-wide revocation store
    (one key prefix, shared by every revoke path — #767) with TTL matching
    token expiry.
    """

    def __init__(
        self,
        revocation_store: Optional["ITokenRevocationStore"] = None,
        private_key: Optional[str] = None,
        public_key: Optional[str] = None,
    ):
        """Initialize AuthService.

        Args:
            revocation_store: Deployment-wide token revocation store. Must be
                the same instance the token generators write to, or revoked
                tokens keep working on the request path.
            private_key: RSA private key for signing (optional, loaded from config)
            public_key: RSA public key for verification (optional, loaded from config)
        """
        self._settings = get_settings()
        self._revocation_store = revocation_store
        self._private_key = private_key
        self._public_key = public_key

        # Load keys from configuration if not provided
        self._load_keys()

    def _load_keys(self) -> None:
        """Load the RSA key pair from configuration, or refuse.

        Each key can be provided via:
        1. A constructor argument
        2. A direct string in the environment (JWT_PRIVATE_KEY, JWT_PUBLIC_KEY)
        3. A file path (JWT_PRIVATE_KEY_PATH, JWT_PUBLIC_KEY_PATH)

        Exactly three outcomes, and the middle one is the point:

        * **Nothing requested** — no constructor argument, no string, no path,
          for either half. This selects development keys, deliberately, and is
          the genuine local path.
        * **Something requested but the pair is incomplete** — raise
          ``PartialKeyConfigurationError``. Never fabricate.
        * **Both halves resolved** — use them verbatim.

        "Requested" is measured on what the deployment *declared*, not on what
        resolved. A key file that is named but missing from disk is a configured
        key that failed, not an unconfigured one; collapsing those two is what
        let a typo in ``JWT_PUBLIC_KEY_PATH`` fall through to fabrication.

        This refusal exists because generating a development pair overwrites
        **both** halves. Before #853's follow-up, ``AUTH_MODE=oauth`` with a
        configured public key and a missing private key silently replaced the
        configured public key with a random one, and every token minted by the
        real signer then failed verification — a 401 storm whose only signal was
        one log line. ``_check_cloud`` in ``config.deployment_coherence`` already
        refuses this at boot, but only when ``DEPLOYMENT_MODE=cloud``; the check
        here holds for every mode and does not depend on that gate having run.
        """
        security = self._settings.security

        # Measured BEFORE loading, so a declared-but-unreadable source still
        # counts as requested.
        private_requested = bool(
            self._private_key
            or security.jwt_private_key
            or security.jwt_private_key_path
        )
        public_requested = bool(
            self._public_key or security.jwt_public_key or security.jwt_public_key_path
        )

        # Load private key
        if not self._private_key:
            if security.jwt_private_key:
                self._private_key = security.jwt_private_key.get_secret_value()
            elif security.jwt_private_key_path:
                key_path = Path(security.jwt_private_key_path)
                if key_path.exists():
                    self._private_key = key_path.read_text()
                else:
                    logger.warning(f"Private key file not found: {key_path}")

        # Load public key
        if not self._public_key:
            if security.jwt_public_key:
                self._public_key = security.jwt_public_key
            elif security.jwt_public_key_path:
                key_path = Path(security.jwt_public_key_path)
                if key_path.exists():
                    self._public_key = key_path.read_text()
                else:
                    logger.warning(f"Public key file not found: {key_path}")

        # Nothing was asked for: development keys are the deliberate selection.
        if not private_requested and not public_requested:
            self._generate_dev_keys()
            return

        missing = []
        if not self._private_key:
            missing.append("private (JWT_PRIVATE_KEY / JWT_PRIVATE_KEY_PATH)")
        if not self._public_key:
            missing.append("public (JWT_PUBLIC_KEY / JWT_PUBLIC_KEY_PATH)")

        if missing:
            raise PartialKeyConfigurationError(
                "JWT RSA key configuration is incomplete: no usable "
                f"{' and '.join(missing)} key. Refusing to generate development "
                "keys, because generation replaces BOTH halves — the configured "
                "half would be discarded and every genuinely minted token would "
                "then fail verification. Configure both halves of the pair, or "
                "neither (which selects development keys deliberately). A named "
                "key file that does not exist counts as configured-and-broken, "
                "not as unconfigured."
            )

    def _generate_dev_keys(self) -> None:
        """Generate RSA key pair for development.

        Uses cryptography library to generate 2048-bit RSA keys.
        These should NOT be used in production - use proper key management.
        """
        try:
            from cryptography.hazmat.backends import default_backend
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa

            # Generate private key
            private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048,
                backend=default_backend(),
            )

            # Serialize private key
            self._private_key = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode("utf-8")

            # Serialize public key
            public_key = private_key.public_key()
            self._public_key = public_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode("utf-8")

            logger.warning(
                "Generated development RSA keys. "
                "Configure JWT_PRIVATE_KEY_PATH and JWT_PUBLIC_KEY_PATH for production."
            )

        except ImportError:
            # Fall back to HS256 with secret key for development
            logger.warning(
                "cryptography library not installed. "
                "Using HS256 with fallback secret for development."
            )
            self._private_key = None
            self._public_key = None

    @property
    def signing_private_key(self) -> Optional[str]:
        """The RSA private key this deployment signs with, as resolved here.

        Public because key *resolution* has one authority and this is it:
        ``_load_keys`` is the only code that reads both the direct-value and
        the file-path spellings, refuses a half-configured pair, and selects
        development keys when nothing at all was declared. A second resolver
        elsewhere produces a second dev pair in the same process, and then
        tokens minted by one signer fail verification by the other — the 401
        storm ``_load_keys`` documents. The token generators are built FROM
        this pair rather than resolving their own (#959).

        Exposed as a read-only property, not by callers reaching for
        ``_private_key``: ending cross-service private-attribute reads is what
        this change is for.
        """
        return self._private_key

    @property
    def verification_public_key(self) -> Optional[str]:
        """The RSA public key matching :attr:`signing_private_key`."""
        return self._public_key

    @property
    def _algorithm(self) -> str:
        """Get JWT algorithm based on AUTH_MODE.

        Algorithm selection follows iam-design.md:
        - AUTH_MODE=local → HS256 (symmetric key with JWT_SECRET_KEY)
        - AUTH_MODE=oauth → RS256 (asymmetric key with RSA keys)

        This ensures consistent algorithm selection across token generation
        and validation, preventing "alg value is not allowed" errors.
        """
        # Respect AUTH_MODE setting for consistent token handling
        if self._settings.auth.auth_mode == "local":
            return "HS256"
        elif self._settings.auth.auth_mode == "oauth":
            return "RS256"

        # Legacy fallback: Check if RSA keys are available
        if self._private_key and self._public_key:
            return "RS256"

        # Final fallback to configured algorithm
        return self._settings.security.jwt_algorithm

    @property
    def _issuer(self) -> str:
        """Get JWT issuer from settings."""
        return self._settings.security.jwt_issuer

    @property
    def _audience(self) -> str:
        """Get JWT audience from settings."""
        return self._settings.security.jwt_audience

    def _principal_from(self, claims: Dict[str, Any]) -> "AuthenticatedUser":
        """Build the principal, in the exception vocabulary this class publishes.

        ``AuthenticatedUser.from_jwt_claims`` refuses a claim set whose ``sub``
        names nobody, and it raises the auth module's own
        ``exceptions.AuthenticationError`` — it cannot raise THIS module's,
        because this module imports it and the cycle is caught by
        ``test_no_circular_imports``. Both public methods that end in that call
        document ``Raises: AuthenticationError`` meaning the class defined here,
        which is what ``api/v1/auth_dependencies`` and ``api/middleware/auth``
        import and catch. So the translation happens once, here, rather than
        leaving two published contracts almost true.

        Unreachable through either public method today — ``verify_token``
        refuses a subject-less token first, with the same ``error_code`` — and
        kept because "unreachable" is a property of the current call order
        rather than of the contract (#1447 review).
        """
        from faultmaven.modules.auth.exceptions import (
            AuthenticationError as AuthModuleError,
        )

        try:
            return AuthenticatedUser.from_jwt_claims(claims)
        except AuthModuleError as refusal:
            raise AuthenticationError(
                str(refusal),
                error_code=refusal.error_code or "INVALID_TOKEN_SUBJECT",
            ) from refusal

    def verify_token(
        self,
        token: str,
        token_type: str = "access",
    ) -> Dict[str, Any]:
        """Verify and decode JWT token.

        Performs full validation:
        - Signature verification (RS256 with public key)
        - Expiration check (exp claim)
        - Issuer check (iss claim)
        - Audience check (aud claim)
        - Token type check (access vs refresh)

        Args:
            token: JWT token string
            token_type: Expected token type ("access" or "refresh")

        Returns:
            Decoded token claims

        Raises:
            AuthenticationError: Invalid token, expired, wrong type, etc.
        """
        try:
            refuse_non_ascii_token(token)
            # Determine signing key based on algorithm
            if self._algorithm == "RS256" and self._public_key:
                key = self._public_key
            elif self._settings.security.jwt_secret_key:
                # Fallback to HS256 with secret key
                key = self._settings.security.jwt_secret_key.get_secret_value()
            else:
                raise AuthenticationError(
                    "No JWT signing key configured",
                    error_code="CONFIG_ERROR",
                )

            # Decode and verify token
            claims = jwt.decode(
                token,
                key,
                algorithms=[self._algorithm],
                issuer=self._issuer,
                audience=self._audience,
                options={
                    # ``type`` is required, not defaulted. This check used to
                    # read ``claims.get("type", "access")``, so a token carrying
                    # no type claim at all was treated as an access token — the
                    # one permissive spot left on this path. Requiring the claim
                    # puts presence in PyJWT's hands, with a precise error, and
                    # leaves the comparison below with no absent case to invent
                    # a value for. Every mint stamps ``type``, so nothing
                    # legitimate is refused (#938, adjacent hardening).
                    "require": ["sub", "iss", "aud", "exp", "iat", "jti", "type"],
                },
            )

            # A `sub` that names nobody is not a subject. PyJWT's `require`
            # list above asserts the claim is PRESENT, not that it says
            # anything — measured on PyJWT 2.13.0, `sub: ""` decodes clean —
            # so presence and content are checked on adjacent lines rather
            # than one of them being assumed from the other.
            #
            # THIS IS THE SINGLE POINT, and that is the whole design. Every
            # path that turns a token into a principal reaches its claims
            # through this method: `verify_token_with_revocation_check` calls
            # it, and the five consumers downstream — `AuthenticatedUser`
            # (twice, here in this service), `DevUser`
            # (`api/v1/auth_dependencies`), the tenant binder
            # (`api/middleware/tenant_scope`) and idempotency keying — all read
            # what it returns. Refusing here therefore fixes the CLASS by
            # construction rather than once per constructor, which matters
            # because the class is quiet: the house shape for scoping a query
            # is `if user_id:`, so a blank id does not narrow a query, it drops
            # the predicate. `case_scope_where("")` returns None — the
            # cross-tenant platform-admin path's own semantics — and
            # `list_sessions("")` returns every session (#1447 review).
            subject = claims.get("sub")
            if not isinstance(subject, str) or not subject.strip():
                raise AuthenticationError(
                    "Token subject is empty",
                    error_code="INVALID_TOKEN_SUBJECT",
                )

            # Verify token type
            actual_type = claims.get("type")
            if actual_type != token_type:
                raise AuthenticationError(
                    f"Invalid token type. Expected {token_type}, got {actual_type}",
                    error_code="INVALID_TOKEN_TYPE",
                )

            return claims

        except jwt.ExpiredSignatureError:
            raise AuthenticationError(
                "Token has expired",
                error_code="TOKEN_EXPIRED",
            )
        except jwt.InvalidIssuerError:
            raise AuthenticationError(
                "Invalid token issuer",
                error_code="INVALID_ISSUER",
            )
        except jwt.InvalidAudienceError:
            raise AuthenticationError(
                "Invalid token audience",
                error_code="INVALID_AUDIENCE",
            )
        except jwt.DecodeError as e:
            raise AuthenticationError(
                f"Token decode error: {e}",
                error_code="DECODE_ERROR",
            )
        except jwt.InvalidTokenError as e:
            raise AuthenticationError(
                f"Invalid token: {e}",
                error_code="INVALID_TOKEN",
            )

    async def verify_token_with_revocation_check(
        self,
        token: str,
        token_type: str = "access",
    ) -> Dict[str, Any]:
        """Verify token and check revocation status.

        Extends verify_token with Redis revocation list check.

        Args:
            token: JWT token string
            token_type: Expected token type

        Returns:
            Decoded token claims

        Raises:
            AuthenticationError: Invalid or expired token
            TokenRevocationError: Token has been revoked
            RevocationStateUnknownError: The revocation store could not be
                read, so whether the token is revoked is unknown (#1478). A
                distinct type because refusing for an unknown state is a
                different statement — and a different remedy — from refusing a
                credential known to be dead.
        """
        # First, verify the token
        claims = self.verify_token(token, token_type)

        # Check revocation status (per-token jti and per-user watermark)
        if await self._is_revoked(claims):
            raise TokenRevocationError()

        return claims

    async def revoke_token(
        self,
        token_jti: str,
        expiration: int,
    ) -> None:
        """Revoke a token by adding jti to the revocation store.

        The TTL is ``revocation_entry_ttl``'s, the one rule for every jti
        entry: the seconds until ``expiration`` plus
        ``REVOCATION_ENTRY_MARGIN_SECONDS``, capped at the schema ceiling
        (#2764). An ``expiration`` that is not in the future writes nothing:
        the token has nothing left to revoke. The entry stops revoking when
        that TTL runs out. The Redis store then expires the key;
        the SQL store's reads filter the row out, and a later revocation write
        sweeps it.

        Args:
            token_jti: JWT ID (jti claim)
            expiration: Token expiration timestamp (Unix) for TTL calculation

        Raises:
            ServiceError: The revocation could not be recorded. Callers must
                not report a revocation as successful when this raises.
        """
        if self._revocation_store is None:
            raise ServiceError("Token revocation failed: no revocation store")
        try:
            # Calculate TTL from expiration
            now = int(datetime.now(timezone.utc).timestamp())
            if expiration > now:
                ttl = revocation_entry_ttl({"exp": expiration})
                await self._revocation_store.add_revoked_token(token_jti, ttl)
                logger.debug(f"Token revoked: {token_jti} (TTL: {ttl}s)")
        except Exception as e:
            logger.error(f"Failed to revoke token: {exception_log_name(e)}")
            raise ServiceError(f"Token revocation failed: {e}") from e

    def _watermark_ttl_seconds(self) -> int:
        """How long a per-user revocation watermark is held.

        A watermark that expired before the tokens it revokes would resurrect
        them, so this must bound EVERY token that could still be presented —
        not every token the CURRENT configuration would mint.

        That distinction is the whole change (#828 comment). This used to read
        ``settings.auth`` at revocation time, which covers every mint path but
        only under the configuration in force *at that instant*. An operator
        who lowers ``JWT_REFRESH_TOKEN_EXPIRY_DAYS`` while tokens minted under
        the previous value are still outstanding would then get a watermark
        that expires before them, and those tokens come back — the same
        resurrection the durable store fixes, reached from configuration
        instead of from a restart. Durability does not fix it: a persisted row
        with too short a TTL is just as gone at its deadline.

        So the bound is ``MAX_TOKEN_LIFETIME_DAYS`` — the longest lifetime ANY
        permitted configuration can mint, which the schema bounds make an
        absolute — read through ``max_revocation_entry_ttl`` so this arm and
        the per-jti arm cannot drift apart. The per-jti arm has read it since
        #830, for the same three reasons, one of them literally this one ("a
        token minted before an operator lowered the setting"). The watermark
        was the arm that did not, because it has no ``exp`` of its own to cap.

        Padded by ``MAX_MINT_BASIS_CARRY_SECONDS`` (#831): the watermark keys
        on ``iat``, which is stamped from a pre-read basis that can trail the
        mint by up to the OAuth code's TTL bound, while ``exp`` is mint-time
        plus the lifetime — so a token's life measured from its *basis* (the
        instant the watermark compares against) exceeds the configured lifetime
        by up to that carry. Without the pad, a revoked pair minted from a
        slowly-redeemed code would outlive the watermark entry that revokes it
        and rotate back to life. And by ``REVOCATION_CLOCK_ALLOWANCE``, rounded
        up to a second (#2050): the final stamp sits that far ahead of its
        write, so it covers bases up to that far past the moment its TTL starts.

        Nothing configurable is read, which is why the mis-wired-settings raise
        this method used to carry is gone: a constant cannot under-cover, and a
        guard that can no longer fire is a guard that will sit green for ever.
        The cost is a longer-lived entry — the ceiling rather than the
        configured lifetime — held from the latest write to it. Every sign-out
        writes one (``logout`` → ``_revoke_account_wide``), as does every other
        caller of ``revoke_user_tokens`` (password reset and change, role and
        membership changes, deactivation, deletion, admin revoke-tokens, the
        operator CLIs that change an account's standing), and each write
        restarts the full lifetime. No sign-in removes an entry, in any auth
        mode (#2050). What an entry costs, per store:

        - **Redis store**: a key held in memory, expiring by TTL.
        - **SQL store**: a row that stops revoking at its deadline, because
          every read filters on ``expires_at``, and is deleted by the sweep in
          the next revocation write that sweeps (a per-jti one, or the first
          watermark write of a revocation, for any user).

        The retention reasoning is in ``token_revocation_store``'s module
        docstring. That cost is set against the resurrection of every token
        that user holds.
        """
        from faultmaven.config.settings import MAX_MINT_BASIS_CARRY_SECONDS

        allowance = math.ceil(REVOCATION_CLOCK_ALLOWANCE.total_seconds())
        return max_revocation_entry_ttl() + MAX_MINT_BASIS_CARRY_SECONDS + allowance

    async def revoke_user_tokens(
        self,
        user_id: str,
    ) -> datetime:
        """Revoke every outstanding token for a user (#769).

        Writes a revocation watermark to the shared store; the request path
        and both generators then reject any token for this user whose basis is
        at or before it (``revocation_reason``). Nothing indexes issued JTIs,
        so there is no token count to report — and no need for one: the
        watermark covers every token from every mint path, which a JTI index
        could not guarantee.

        **A first write and a final stamp** (#2050). ``W1 = now`` is written
        first; once that write has returned, a final stamp
        ``W2 = now + REVOCATION_CLOCK_ALLOWANCE`` from a fresh clock read. A
        mint captured after ``W1`` was taken but before a stamp landed read no
        watermark. A final stamp that landed within the allowance of its
        capture (monotonic clock, so this process's event-loop stalls count
        as well as the store's latency) is later than every such capture,
        unless the mint's replica runs ahead of this one by more than the
        allowance less that landing time; one that landed later is written
        again from a fresh read, at most
        ``_FINAL_STAMP_ATTEMPTS`` times. The cost is that a sign-in captured
        within the allowance after this returns is born dead and needs one
        more sign-in.

        Args:
            user_id: User ID to revoke tokens for

        Returns:
            The final stamp this call wrote; the store holds it or a later one.
            Tokens whose basis is at or before it are invalid.

        Raises:
            TokenRevocationIncomplete: The revocation could not be recorded —
                any write failed, or no final stamp landed within the
                allowance; its ``error_code`` names which, and its
                ``watermark_before`` the newest watermark a write returned
                for (#3010).
                Callers must not report a revocation as successful when this
                raises.
        """
        if self._revocation_store is None:
            raise TokenRevocationIncomplete(
                "no revocation store", error_code="NO_REVOCATION_STORE"
            )

        revoked_at = datetime.now(timezone.utc)
        # The watermark must outlive the longest-lived token that could still
        # be presented, or a long refresh token would outlive the entry that
        # revokes it and spring back to life. That bound is the schema ceiling
        # on token lifetime, not the currently configured one — see
        # `_watermark_ttl_seconds` for why the difference is a resurrection.
        ttl = self._watermark_ttl_seconds()
        # The newest watermark a write returned for: what is in force if a
        # later write fails or lands late.
        in_force: Optional[datetime] = None
        stamped = False
        try:
            # Full precision, not `int(...)`: a precise basis is compared
            # against it unfloored (#2050).
            await self._revocation_store.revoke_user_tokens_before(
                user_id, revoked_at.timestamp(), ttl
            )
            in_force = revoked_at
            # The final stamps skip the store's expiry sweep: the first write
            # ran it, and a sweep would only lengthen the stamp's landing.
            for _ in range(_FINAL_STAMP_ATTEMPTS):
                captured = time.monotonic()
                revoked_at = datetime.now(timezone.utc) + REVOCATION_CLOCK_ALLOWANCE
                await self._revocation_store.revoke_user_tokens_before(
                    user_id, revoked_at.timestamp(), ttl, sweep=False
                )
                in_force, stamped = revoked_at, True
                landed = time.monotonic() - captured
                if landed <= REVOCATION_CLOCK_ALLOWANCE.total_seconds():
                    break
            else:
                raise TokenRevocationIncomplete(
                    f"no final stamp landed within the allowance in "
                    f"{_FINAL_STAMP_ATTEMPTS} attempts",
                    error_code="REVOCATION_STAMP_LATE",
                    watermark_before=in_force,
                    watermark_is_stamp=stamped,
                )
        except TokenRevocationIncomplete as e:
            logger.error(f"Failed to revoke user tokens: {exception_log_name(e)}")
            raise
        except Exception as e:
            code = "REVOCATION_STAMP_FAILED" if in_force else "REVOCATION_WRITE_FAILED"
            logger.error(
                f"Failed to revoke user tokens: TokenRevocationIncomplete[{code}] "
                f"<- {exception_log_name(e)}"
            )
            raise TokenRevocationIncomplete(
                str(e),
                error_code=code,
                watermark_before=in_force,
                watermark_is_stamp=stamped,
            ) from e

        logger.info(
            "All tokens revoked for user",
            extra={
                "target_user_id": loggable_id(user_id),
                "revoked_before": revoked_at.isoformat(),
            },
        )
        return revoked_at

    async def get_revocation_reason(self, claims: Dict[str, Any]) -> Optional[str]:
        """Why these claims are revoked, or None if they are not.

        The same rule as the request path — one rule governs every token type
        (``revocation_reason``) — with a store *error* propagating raw. For
        callers where proceeding on an unknown revocation state is worse than
        refusing, such as password reset, which is account-takeover-grade.

        Since #1478 the request path refuses too, so this no longer differs in
        POSTURE, only in shape: here the driver's exception propagates as
        itself and the caller decides what to say, where ``_is_revoked``
        classifies it into ``RevocationStateUnknownError`` because its callers
        are HTTP dependencies that must answer something specific.

        A missing store raises for the same reason, and matches
        ``revoke_token``/``revoke_user_tokens``: without one, no answer about
        revocation is available at all. Returning "not revoked" there would be
        the fail-open this method exists to avoid.

        Args:
            claims: Verified token claims (``jti``, ``sub`` and ``iat`` are read)

        Returns:
            ``"token_revoked"``, ``"user_revoked"``, or None.

        Raises:
            ServiceError: No revocation store is configured.
            Exception: Store read failures propagate.
        """
        if self._revocation_store is None:
            raise ServiceError("Revocation state unavailable: no revocation store")
        return await revocation_reason(self._revocation_store, claims)

    async def _is_revoked(self, claims: Dict[str, Any]) -> bool:
        """Check whether a token's claims are revoked.

        **Fails CLOSED on a store read failure** (#1478). A store that cannot
        be read is refused with :class:`RevocationStateUnknownError`, not
        answered "not revoked".

        This used to catch every exception and return ``False``, which was
        written when standalone's store was the in-process FakeRedis
        and could not fail. #828/#1469 moved standalone's request-path check
        onto a SQLite table, so the path became reachable there for the first
        time — a write lock held past ``busy_timeout`` (a revocation write
        sweeps elapsed rows in the same transaction), disk-full, the
        mid-migration window, or pool exhaustion on PostgreSQL — and a revoked
        token was then ACCEPTED with a log line as the only signal.

        The availability objection is real and was weighed: refusing turns a
        storage blip into an outage for every authenticated request at once,
        where accepting would have turned it into nothing visible. That is
        exactly why refusing wins. The failure it creates is loud, bounded and
        diagnosable — it is counted
        (``faultmaven_auth_revocation_state_unknown_total``), it carries its own
        error code, and it stops when the store comes back. The failure it
        prevents is a security control that is off and indistinguishable from
        working.

        **The catch is narrow on purpose** — see ``STORE_READ_FAILURES``. A bug
        in our own code (a ``TypeError``, an ``AttributeError`` from a store
        that does not implement the interface) propagates unclassified: it
        still refuses the request (a 500, #2165), but it is not reported to
        anyone as a storage fault.

        A stored watermark that cannot be parsed IS classified, and is the one
        case worth spelling out because it looks like the exception to that
        rule. It is not: the store raises ``CorruptRevocationEntry`` from a
        three-line ``try`` around the parse itself, where the context proves
        the failure is a corrupt stored value. A row that exists and cannot be
        interpreted is the purest "we could not find out" there is, and before
        it had its own type it answered a generic 401 — the sentence "your
        token was revoked", about a value nobody could read. Widening this
        tuple to a bare ``ValueError``/``TypeError`` would have labelled it at
        the cost of labelling every arithmetic bug in the package the same
        way; catching at the parse buys the label without the cost.

        Refresh-token validation in the generators fails closed too: a store
        error propagates out of it and the refresh answers 500 (#2165).

        Args:
            claims: Verified token claims (``jti``, ``sub`` and ``iat`` are
                read; the composite rule lives in ``revocation_reason``)

        Returns:
            True if the token is revoked

        Raises:
            RevocationStateUnknownError: The store could not be read, so
                whether this token is revoked is unknown.
        """
        if self._revocation_store is None:
            return False
        try:
            reason = await revocation_reason(self._revocation_store, claims)
        except STORE_READ_FAILURES as e:
            kind = type(e).__name__
            revocation_state_unknown_total.labels(kind=_failure_family(e)).inc()
            logger.error(
                "Revocation state unknown, refusing the request: %s",
                exception_log_name(e),
                exc_info=e,
            )
            raise RevocationStateUnknownError(kind=kind) from e
        return reason is not None

    def extract_user_from_token(self, token: str) -> AuthenticatedUser:
        """Extract AuthenticatedUser from a valid access token.

        Convenience method that verifies token and returns AuthenticatedUser.

        Args:
            token: JWT access token

        Returns:
            AuthenticatedUser instance

        Raises:
            AuthenticationError: Invalid or expired token
        """
        claims = self.verify_token(token, token_type="access")
        return self._principal_from(claims)

    async def extract_user_from_token_with_revocation_check(
        self,
        token: str,
    ) -> AuthenticatedUser:
        """Extract AuthenticatedUser with revocation check.

        Args:
            token: JWT access token

        Returns:
            AuthenticatedUser instance

        Raises:
            AuthenticationError: Invalid or expired token
            TokenRevocationError: Token has been revoked
            RevocationStateUnknownError: The revocation store could not be read
        """
        claims = await self.verify_token_with_revocation_check(
            token,
            token_type="access",
        )
        return self._principal_from(claims)
