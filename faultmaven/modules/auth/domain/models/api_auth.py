"""Authentication API Models

Purpose: Request/response models for authentication endpoints

This module provides Pydantic models for authentication API operations,
including login requests, token responses, and user profiles. These models
ensure proper validation and consistent API contracts.

Key Components:
- DevLoginRequest: Development login input validation
- AuthTokenResponse: Standard OAuth2-style token response
- UserProfile: Public user information for API responses
- AuthError: Structured error responses
"""

import re
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DevLoginRequest(BaseModel):
    """Request model for development login

    Validates user input for the dev-login endpoint.
    Supports username-based login with optional user details.
    """

    username: str = Field(
        ...,
        min_length=3,
        max_length=50,
        description="Username or email address (3-50 chars)",
    )
    email: Optional[str] = Field(
        None, description="Optional email (else the username, or one made from it)"
    )
    display_name: Optional[str] = Field(
        None,
        max_length=100,
        description="Optional display name (will auto-generate if not provided)",
    )

    @field_validator("username")
    @classmethod
    def validate_username(cls, v):
        """Validate username format (allows email addresses)"""
        # Allow email addresses OR traditional usernames
        email_pattern = r"^[^@]+@[^@]+\.[^@]+$"
        username_pattern = r"^[a-zA-Z0-9._-]+$"

        if not (re.match(email_pattern, v) or re.match(username_pattern, v)):
            raise ValueError(
                "Username must be a valid email address or contain only letters, numbers, dots, underscores, and hyphens"
            )
        return v.lower()  # Store usernames in lowercase for consistency

    @field_validator("email")
    @classmethod
    def validate_email(cls, v):
        """Validate email format if provided"""
        if v is not None:
            if not re.match(r"^[^@]+@[^@]+\.[^@]+$", v):
                raise ValueError("Invalid email format")
            return v.lower()  # Store emails in lowercase for consistency
        return v

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "username": "john.doe",
                "email": "john.doe@example.com",
                "display_name": "John Doe",
            }
        }
    )


class UserProfile(BaseModel):
    """Public user profile information

    Represents user information safe for API responses.
    Excludes sensitive information like hashed passwords.
    """

    user_id: str = Field(..., description="Unique user identifier")
    username: str = Field(..., description="Username")
    email: str = Field(..., description="Email address")
    display_name: str = Field(..., description="Display name")
    created_at: str = Field(..., description="Account creation timestamp (ISO format)")
    is_dev_user: bool = Field(default=True, description="Development user flag")
    roles: List[str] = Field(
        default=["user"],
        description="User roles for access control (e.g., ['user'], ['user', 'admin'])",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "user_id": "550e8400-e29b-41d4-a716-446655440000",
                "username": "john.doe",
                "email": "john.doe@example.com",
                "display_name": "John Doe",
                "created_at": "2025-01-15T10:00:00Z",
                "is_dev_user": True,
                "roles": ["user", "admin"],
            }
        }
    )


class AuthTokenResponse(BaseModel):
    """Authentication token response

    Standard OAuth2-compatible token response format.
    Includes token, expiration, user information, and session ID.
    """

    access_token: str = Field(..., description="Bearer access token")
    token_type: str = Field(
        default="bearer", description="Token type (always 'bearer')"
    )
    expires_in: int = Field(..., description="Token expiration time in seconds")
    refresh_token: Optional[str] = Field(
        default=None,
        description=(
            "Long-lived refresh token used to mint a new access token via "
            "POST /auth/refresh without re-authenticating. Issued in local "
            "mode; clients should persist it and refresh before the access "
            "token expires."
        ),
    )
    session_id: str = Field(
        ..., description="Session identifier for multi-turn conversations"
    )
    user: UserProfile = Field(..., description="Authenticated user profile")
    idp_logout_url: Optional[str] = Field(
        default=None,
        description=(
            "Where to send the browser to end the identity provider's own "
            "session. Populated only for SSO logins; null for password and "
            "dev logins, which have no IdP session. A client signing a user "
            "out must navigate here after clearing local state: revoking "
            "FaultMaven's token does not end the IdP session, so omitting it "
            "leaves the next sign-in answered silently, the account "
            "unswitchable, and a shared browser one click from being signed "
            "back in."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "access_token": "550e8400-e29b-41d4-a716-446655440000",
                "token_type": "bearer",
                "expires_in": 86400,
                "refresh_token": "770e8400-e29b-41d4-a716-446655442222",
                "session_id": "session-550e8400-e29b-41d4-a716-446655440000",
                "user": {
                    "user_id": "550e8400-e29b-41d4-a716-446655440000",
                    "username": "john.doe",
                    "email": "john.doe@example.com",
                    "display_name": "John Doe",
                    "created_at": "2025-01-15T10:00:00Z",
                    "is_dev_user": True,
                    "roles": ["user", "admin"],
                },
            }
        }
    )


class TokenRefreshRequest(BaseModel):
    """Request body for POST /auth/refresh (local mode)."""

    refresh_token: str = Field(
        ..., description="The refresh token issued at login or a prior refresh"
    )


class TokenRefreshResponse(BaseModel):
    """Response for POST /auth/refresh.

    A new access token (and rotated refresh token). The session and user are
    unchanged, so they are not re-sent — the client keeps its existing
    session_id and user profile and only swaps the tokens.
    """

    access_token: str = Field(..., description="New bearer access token")
    token_type: str = Field(
        default="bearer", description="Token type (always 'bearer')"
    )
    expires_in: int = Field(..., description="Token expiration time in seconds")
    refresh_token: str = Field(
        ..., description="New refresh token (the old one is revoked — rotation)"
    )


class LogoutResponse(BaseModel):
    """Logout response model

    ``revoked_tokens`` counts tokens revoked by identifier — the presented one.
    It is not the reach of the sign-out: ``all_sessions_ended`` is, and the two
    answer different questions on purpose. A watermark revokes an unbounded set,
    so there is no count to report for it.
    """

    message: str = Field(
        default="Logged out successfully", description="Logout confirmation message"
    )
    revoked_tokens: int = Field(
        ..., description="Number of tokens revoked by identifier (the presented one)"
    )
    all_sessions_ended: bool = Field(
        default=False,
        description=(
            "Whether every session for this account was ended, not just this "
            "one. A deliberate sign-out is account-scoped: the dashboard and "
            "the browser extension hold independent token chains, so ending "
            "only the presented one leaves the other signed in as the previous "
            "user. False means the account-wide revocation did not complete, "
            "which may leave a watermark in force that refuses every token "
            "issued up to it, and other clients may still be active — the "
            "caller should say so rather than report a clean sign-out."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "message": "Logged out successfully",
                "revoked_tokens": 1,
                "all_sessions_ended": True,
            }
        }
    )


class RevokeUserTokensResponse(BaseModel):
    """Per-user token revocation response (#769).

    Reports the revocation watermark rather than a token count: revocation is
    enforced by rejecting every token issued at or before ``revoked_before``,
    and nothing indexes a user's outstanding JTIs to count.
    """

    message: str = Field(..., description="Revocation confirmation message")
    revoked_before: str = Field(
        ...,
        description=(
            "Revocation watermark (ISO 8601). Every token for this user "
            "issued at or before this instant is now invalid."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "message": "All tokens revoked for user",
                "revoked_before": "2026-07-25T14:30:00+00:00",
            }
        }
    )


class AuthError(BaseModel):
    """Authentication error response

    Structured error information for authentication failures.
    Follows RFC 6749 OAuth2 error response format.
    """

    error: str = Field(..., description="Error code")
    error_description: str = Field(..., description="Human-readable error description")
    correlation_id: Optional[str] = Field(
        None, description="Request correlation ID for debugging"
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "error": "invalid_request",
                "error_description": "Username is required and must be between 3-50 characters",
                "correlation_id": "550e8400-e29b-41d4-a716-446655440000",
            }
        }
    )


class TokenValidationError(AuthError):
    """Token validation error response"""

    def __init__(self, description: str, correlation_id: str = None):
        super().__init__(
            error="invalid_token",
            error_description=description,
            correlation_id=correlation_id,
        )


class AuthenticationRequiredError(AuthError):
    """Authentication required error response"""

    def __init__(self, correlation_id: str = None):
        super().__init__(
            error="authentication_required",
            error_description="Authentication is required to access this resource",
            correlation_id=correlation_id,
        )


class OrganizationSummary(BaseModel):
    """The tenant a session is bound to, named for display.

    Deliberately the id and the name only. This exists so a client can tell the
    user *which tenant they are writing into*, not so it can make authorization
    decisions — those are made server-side from the token's organization claim,
    never from anything echoed back here.
    """

    organization_id: str = Field(description="Organization identifier")
    name: str = Field(description="Human-readable organization name")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "organization_id": "9f2b1c7e-1f3a-4c5d-8e91-0a2b3c4d5e6f",
                "name": "Northwind Engineering",
            }
        }
    )


class RunbookDefaults(BaseModel):
    """What a new case starts with when its creator chose nothing."""

    use_runbooks: bool
    use_builtin_runbooks: bool


class UserPreferencesUpdate(BaseModel):
    """What the caller's new cases start with. Both are sent; null is the
    deployment's default."""

    model_config = ConfigDict(extra="forbid")

    use_runbooks: Optional[bool] = Field(
        ...,
        description=(
            "Whether the investigation of a new case searches runbooks. Null: the "
            "deployment's default."
        ),
    )
    use_builtin_runbooks: Optional[bool] = Field(
        ...,
        description=(
            "Whether that includes the built-in runbooks. Null: the deployment's "
            "default."
        ),
    )


class UserPreferences(UserPreferencesUpdate):
    """The caller's preferences, with what stands in for a null."""

    defaults: RunbookDefaults = Field(
        description="The deployment's values, in force where a preference is null"
    )


# Response model for user info endpoint
class UserInfoResponse(UserProfile):
    """Extended user information response

    Includes additional metadata for the current user.
    """

    last_login: Optional[str] = Field(
        None, description="Last login timestamp (ISO format)"
    )
    organization: Optional[OrganizationSummary] = Field(
        None,
        description=(
            "The organization this session is bound to, or null when there is "
            "no usable tenant for this request or its row could not be read. "
            "Under multi-tenant this is the tenant a case is written into; "
            "under single-tenant it is the deployment's one organization. "
            "Absence means 'nothing to show', never 'no access' — the request "
            "itself already succeeded, so a client must not read null as a "
            "permission signal."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "user_id": "550e8400-e29b-41d4-a716-446655440000",
                "username": "john.doe",
                "email": "john.doe@example.com",
                "display_name": "John Doe",
                "created_at": "2025-01-15T10:00:00Z",
                "is_dev_user": True,
                "roles": ["user", "admin"],
                "last_login": "2025-01-15T14:30:00Z",
                "organization": {
                    "organization_id": "9f2b1c7e-1f3a-4c5d-8e91-0a2b3c4d5e6f",
                    "name": "Northwind Engineering",
                },
            }
        }
    )
