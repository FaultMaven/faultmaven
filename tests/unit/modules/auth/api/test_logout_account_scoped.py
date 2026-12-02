"""Deliberate sign-out is account-scoped, not session-scoped.

The dashboard and the browser extension hold INDEPENDENT token chains — the
extension's is minted by FaultMaven's own OAuth server with its own refresh
token. Revoking only the presented ``jti`` therefore signed out one client and
left the other running as the previous user: two identities in one browser, with
the extension still authoring cases as the wrong one.

The rule these pin: deliberate sign-out means everywhere; expiry means here.
Involuntary teardown is not routed through this and stays session-scoped.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt as jwt_lib
import pytest

from faultmaven.modules.auth.api import auth as auth_routes
from faultmaven.modules.auth.api.auth import _revoke_account_wide, logout
from faultmaven.modules.auth.exceptions import (
    TokenRevocationIncomplete,
    revocation_outcome,
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_revokes_every_token_for_the_user():
    auth_service = AsyncMock()

    ended, watermark = await _revoke_account_wide(auth_service, "user-1")

    assert ended is True
    assert watermark is False
    auth_service.revoke_user_tokens.assert_awaited_once_with("user-1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reports_failure_instead_of_raising():
    """The presented token is already revoked when this runs.

    Raising would claim the caller is not signed out when they are. Swallowing
    silently would be worse: the user asked to sign out and would be told they
    had, while their other clients kept running. The boolean is the third
    option, and the only honest one.
    """
    auth_service = AsyncMock()
    auth_service.revoke_user_tokens.side_effect = RuntimeError("store down")

    ended, watermark = await _revoke_account_wide(auth_service, "user-1")

    assert ended is False
    assert watermark is False


# --------------------------------------------------------------------------- #
# The jti-less token: no revocation HANDLE is not no revocation MECHANISM
# --------------------------------------------------------------------------- #


def _request(auth_service):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(auth_service=auth_service, sso_login_service=None)
        )
    )


def _token(claims):
    # Never verified — logout decodes with verify_signature=False, because
    # require_authentication already checked it. Length only silences PyJWT's
    # short-key warning.
    return jwt_lib.encode(
        claims, "unit-test-secret-key-please-ignore", algorithm="HS256"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jti_less_token_still_revokes_the_account():
    """A token with no ``jti`` cannot be revoked by identifier — and the
    account-wide watermark does not need one, because it keys on ``sub``.

    Returning early on a missing ``jti`` declined to use the one mechanism that
    still applied: the caller got a 200 saying they were logged out while the
    token stayed valid until natural expiry and nothing at all was revoked.
    """
    auth_service = AsyncMock()

    result = await logout(
        request=_request(auth_service),
        current_user=SimpleNamespace(user_id="user-1"),
        token=_token({"sub": "user-1", "exp": 9999999999}),
        x_session_id=None,
    )

    auth_service.revoke_user_tokens.assert_awaited_once_with("user-1")
    auth_service.revoke_token.assert_not_awaited()
    assert result.revoked_tokens == 0
    assert result.all_sessions_ended is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jti_less_token_says_so_when_the_account_revocation_failed():
    """Nothing was revoked and the token remains usable. Reporting a clean
    sign-out here would be the one claim the caller cannot check."""
    auth_service = AsyncMock()
    auth_service.revoke_user_tokens.side_effect = RuntimeError("store down")

    result = await logout(
        request=_request(auth_service),
        current_user=SimpleNamespace(user_id="user-1"),
        token=_token({"sub": "user-1", "exp": 9999999999}),
        x_session_id=None,
    )

    assert result.all_sessions_ended is False
    assert "may remain usable" in result.message


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ordinary_logout_revokes_both_the_jti_and_the_account():
    auth_service = AsyncMock()

    result = await logout(
        request=_request(auth_service),
        current_user=SimpleNamespace(user_id="user-1"),
        token=_token({"sub": "user-1", "jti": "jti-1", "exp": 9999999999}),
        x_session_id=None,
    )

    auth_service.revoke_token.assert_awaited_once_with("jti-1", 9999999999)
    auth_service.revoke_user_tokens.assert_awaited_once_with("user-1")
    assert result.revoked_tokens == 1
    assert result.all_sessions_ended is True


# --------------------------------------------------------------------------- #
# What a failed account-wide revocation left in force (#3149)
# --------------------------------------------------------------------------- #

_WATERMARK = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)

_MODES = [
    ("REVOCATION_STAMP_LATE", _WATERMARK),
    ("REVOCATION_STAMP_FAILED", _WATERMARK),
    ("REVOCATION_WRITE_FAILED", None),
]


def _incomplete(code, watermark):
    return TokenRevocationIncomplete(
        "secret-detail", error_code=code, watermark_before=watermark
    )


@pytest.mark.unit
@pytest.mark.parametrize(("code", "watermark"), _MODES)
async def test_the_log_line_states_what_is_in_force(caplog, code, watermark):
    """The log carries the shared clause: the watermark and the exception's
    name, never its text, and "STILL VALID" only when no watermark landed."""
    auth_service = AsyncMock()
    error = _incomplete(code, watermark)
    auth_service.revoke_user_tokens.side_effect = error

    with caplog.at_level(logging.ERROR, logger=auth_routes.logger.name):
        ended, in_force = await _revoke_account_wide(auth_service, "user-1")

    assert ended is False
    assert in_force is (watermark is not None)
    (line,) = [
        r.getMessage() for r in caplog.records if "Account-wide" in r.getMessage()
    ]
    assert line == "Account-wide revocation did not complete for user-1: " + (
        revocation_outcome(
            error,
            "Their outstanding tokens are STILL VALID but for the presented "
            "one, which logout revokes by its jti.",
        )
    )
    assert f"TokenRevocationIncomplete[{code}]" in line
    assert ("STILL VALID" in line) is (watermark is None)
    assert "only this session was ended" not in line
    assert "secret-detail" not in line


@pytest.mark.unit
@pytest.mark.parametrize(("code", "watermark"), _MODES)
async def test_jti_less_logout_message_states_what_is_in_force(code, watermark):
    """A watermark in force refuses the presented token (``revocation_reason``
    matches ``sub`` and ``iat``, not the jti), so the answer says so; with none
    known, the token may remain usable. Never a time or an exception name."""
    auth_service = AsyncMock()
    auth_service.revoke_user_tokens.side_effect = _incomplete(code, watermark)

    result = await logout(
        request=_request(auth_service),
        current_user=SimpleNamespace(user_id="user-1"),
        token=_token({"sub": "user-1", "iat": 1, "exp": 9999999999}),
        x_session_id=None,
    )

    assert result.all_sessions_ended is False
    if watermark is None:
        assert result.message == (
            "Logged out, but this token carries no jti and the account-wide "
            "revocation did not take; it may remain usable"
        )
    else:
        assert result.message == (
            "Logged out. This token is refused, but a session started while "
            "you were signing out may remain usable."
        )
    assert "2026" not in result.message
    assert "TokenRevocationIncomplete" not in result.message
    assert code not in result.message
