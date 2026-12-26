"""Auth module exceptions.

This module defines exceptions specific to the authentication
and authorization module.
"""

from datetime import datetime
from typing import Any, Dict, Optional

from faultmaven.exceptions import FaultMavenException, ServiceError
from faultmaven.utils.exception_name import exception_log_name


class AuthException(FaultMavenException):
    """Base exception for authentication/authorization errors."""

    pass


class AuthenticationError(AuthException):
    """Raised when authentication fails.

    This exception is raised for invalid credentials, expired tokens,
    or other authentication failures.
    """

    def __init__(
        self,
        message: str = "Authentication failed",
        error_code: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ):
        self.error_code = error_code
        super().__init__(message, details={**(details or {}), "error_code": error_code})


class SSOAuthenticationError(AuthException):
    """Raised when an external IdP (e.g. WorkOS AuthKit) rejects or fails a code
    exchange.

    Carries no provider-specific detail by design: callers surface a uniform
    failure so the SSO callback cannot become an error oracle. See ADR-015.
    """


class SSOProvisioningError(AuthException):
    """Raised when the IdP half of a personal tenant cannot be provisioned.

    Distinct from :class:`SSOAuthenticationError` because the identity is not in
    doubt: the code exchange already succeeded and the subject is known. What
    failed is creating (or confirming) the IdP organization that holds that one
    member — a provider outage, a rejected request, or a provider with no such
    concept at all.

    Carries no provider-specific detail, for the same no-error-oracle reason.
    The login refuses; the next attempt can complete from where this one stopped
    because the IdP-side work is keyed on a deterministic external id.

    ``memberships_deleted`` counts the removals a teardown had confirmed before it
    failed.
    """

    def __init__(self, message: str, *, memberships_deleted: int = 0):
        self.memberships_deleted = memberships_deleted
        super().__init__(message)


class TokenError(AuthException):
    """Raised when token operations fail.

    This exception is raised for token generation, validation,
    refresh, or revocation failures.
    """

    def __init__(
        self,
        message: str,
        token_type: Optional[str] = None,
        error_code: Optional[str] = None,
    ):
        self.token_type = token_type
        self.error_code = error_code
        super().__init__(
            message, details={"token_type": token_type, "error_code": error_code}
        )


class TokenExpiredError(TokenError):
    """Raised when a token has expired."""

    def __init__(
        self, message: str = "Token has expired", token_type: Optional[str] = None
    ):
        super().__init__(message, token_type=token_type, error_code="TOKEN_EXPIRED")


class TokenInvalidError(TokenError):
    """Raised when a token is invalid."""

    def __init__(
        self,
        message: str = "Invalid token",
        token_type: Optional[str] = None,
        reason: Optional[str] = None,
    ):
        self.reason = reason
        super().__init__(message, token_type=token_type, error_code="TOKEN_INVALID")


class TokenClientMismatchError(TokenError):
    """A revocation names a client other than the one the token was issued to.

    RFC 7009 §2.1: the request is refused and nothing is revoked (#2765).
    """

    def __init__(self, message: str = "The token was not issued to this client."):
        super().__init__(message, error_code="CLIENT_MISMATCH")


class TokenRevocationIncomplete(ServiceError):
    """``AuthService.revoke_user_tokens`` did not complete, and which writes returned.

    ``error_code`` names the mode: ``NO_REVOCATION_STORE``,
    ``REVOCATION_WRITE_FAILED`` (the first write raised),
    ``REVOCATION_STAMP_FAILED`` (a final stamp write raised after the first
    returned) or ``REVOCATION_STAMP_LATE`` (no final stamp landed within the
    allowance). ``watermark_before`` is the newest watermark a write returned
    for (the first write, or the last stamp), or ``None`` (#3010);
    ``watermark_is_stamp`` whether it is a stamp (#3149).
    """

    def __init__(
        self,
        detail: str,
        *,
        error_code: str,
        watermark_before: Optional[datetime] = None,
        watermark_is_stamp: bool = False,
    ):
        self.error_code = error_code
        self.watermark_before = watermark_before
        self.watermark_is_stamp = watermark_is_stamp
        super().__init__(
            f"Token revocation failed: {detail}", details={"error_code": error_code}
        )


def revocation_watermark(exc: BaseException) -> Optional[datetime]:
    """The watermark ``exc`` reports in force: a :class:`TokenRevocationIncomplete`'s
    ``watermark_before`` when it is exactly a ``datetime``, else ``None``.
    Holds no exception text (the log-message census's safe call, #2889)."""
    if not isinstance(exc, TokenRevocationIncomplete):
        return None
    watermark = exc.watermark_before
    return watermark if type(watermark) is datetime else None


def revocation_outcome(exc: BaseException, still_valid: str) -> str:
    """What a failed ``revoke_user_tokens`` left in force, as one clause.

    With a watermark (:func:`revocation_watermark`), tokens issued up to it are
    refused and one minted while the call ran (or shortly before, when it is
    the first write's) may survive; with none known, ``still_valid``, the
    caller's sentence for that case, follows. #3146's ruled wording, shared by
    every caller that reports the failure (#3149). Built from
    :func:`exception_log_name`, never the exception's text (#2889)."""
    watermark = revocation_watermark(exc)
    if watermark is None:
        return (
            "their token revocation watermark could not be written: "
            f"{exception_log_name(exc)}. {still_valid}"
        )
    since = "" if exc.watermark_is_stamp is True else "shortly before or "
    return (
        f"a revocation watermark at or after {watermark.isoformat()} "
        "IS in force, so tokens issued up to it are refused, but no "
        "final stamp was confirmed within the clock allowance "
        f"({exception_log_name(exc)}): a token minted {since}while this "
        "call ran, on any replica, may survive."
    )


class SessionError(AuthException):
    """Raised when session operations fail."""

    def __init__(
        self,
        message: str,
        session_id: Optional[str] = None,
        error_code: Optional[str] = None,
    ):
        self.session_id = session_id
        self.error_code = error_code
        super().__init__(
            message, details={"session_id": session_id, "error_code": error_code}
        )


class UserNotFoundError(AuthException):
    """Raised when a user is not found."""

    def __init__(
        self,
        message: str = "User not found",
        user_id: Optional[str] = None,
        email: Optional[str] = None,
    ):
        self.user_id = user_id
        self.email = email
        super().__init__(message, details={"user_id": user_id, "email": email})


class UserStoreError(AuthException):
    """Raised when user store operations fail.

    This exception is raised for database/persistence errors
    in user operations.
    """

    def __init__(
        self,
        message: str,
        operation: Optional[str] = None,
        user_id: Optional[str] = None,
    ):
        self.operation = operation
        self.user_id = user_id
        super().__init__(message, details={"operation": operation, "user_id": user_id})


class AccountOwnsCasesError(AuthException):
    """The database refused to delete an account that created cases (#1923).

    ``cases.user_id`` refuses the delete — ``ON DELETE RESTRICT`` on PostgreSQL,
    the ``users_delete_refuses_case_creator`` trigger on SQLite — and it is the
    one reference to ``users`` that refuses: every other key on
    ``users.user_id`` cascades or sets NULL. So the store raises this from the
    ``IntegrityError`` by its type, never by parsing the driver's text, and the
    account still exists when it is raised.
    """

    def __init__(self, user_id: str):
        self.user_id = user_id
        super().__init__(
            f"Account {user_id} created cases and was not deleted",
            details={"user_id": user_id},
        )


class OrganizationError(AuthException):
    """Raised when organization operations fail."""

    def __init__(
        self,
        message: str,
        organization_id: Optional[str] = None,
        error_code: Optional[str] = None,
    ):
        self.organization_id = organization_id
        self.error_code = error_code
        super().__init__(
            message,
            details={"organization_id": organization_id, "error_code": error_code},
        )


class TeamOperationRefused(AuthException):
    """A team or invitation operation the caller may not perform (ADR-017 D4).

    Carries the HTTP status the API answers with and a **reason slug** — a
    stable, machine-readable name for the rule that refused, so a client can
    tell "you are already a member" from "that address is not in your
    enterprise" without parsing prose.

    The slug is the whole of what a refusal discloses, and two of the rules
    deliberately share one. An address on another domain and an address that
    exists but is anchored to a different enterprise both answer
    ``address_outside_enterprise_domain`` at the same status: distinguishing
    them would turn the invitation endpoint into an account-existence oracle
    for the domain, which is exactly what D3's domain rule exists to avoid
    (nothing here enumerates accounts).
    """

    def __init__(self, reason: str, message: str, status_code: int = 403):
        self.reason = reason
        self.status_code = status_code
        super().__init__(message, details={"reason": reason})
