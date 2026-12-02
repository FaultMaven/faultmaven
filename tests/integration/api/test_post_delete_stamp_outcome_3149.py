"""The delete route's answer when its post-delete stamp fails (#3149).

A full revocation completed before the delete, so the stamp after it covers
only a token minted from the account just before the delete. With a stamp in
force that window is covered, and the answer says so; with only the first
write's watermark, or none, the token may stay valid until it expires. Never "STILL VALID" (the earlier
revocation landed), and never a watermark time or an exception name in the
response.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from faultmaven.api.operator_user_scope import (
    OperatorUserScope,
    get_operator_user_scope,
)
from faultmaven.api.v1.auth_dependencies import require_platform_admin
from faultmaven.modules.auth.api import auth as auth_routes
from faultmaven.modules.auth.exceptions import TokenRevocationIncomplete

pytestmark = [pytest.mark.integration]

USER_ID = "doomed-user-id"
WATERMARK = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)


class _Users:
    def __init__(self):
        self.users = {"doomed": SimpleNamespace(user_id=USER_ID, username="doomed")}

    async def get_user_by_username(self, username):
        return self.users.get(username)

    async def delete_user(self, user_id):
        return self.users.pop("doomed", None) is not None


class _AuthService:
    """The first revocation (before the delete) completes; the stamp raises."""

    def __init__(self, error):
        self.calls = 0
        self.error = error

    async def revoke_user_tokens(self, user_id):
        self.calls += 1
        if self.calls == 2:
            raise self.error
        return datetime.now(timezone.utc)


class _UserService:
    async def count_cases_created_by(self, user_id):
        return 0


def _client(auth_service, users):
    app = FastAPI()
    app.include_router(auth_routes.router, prefix="/api/v1")
    app.dependency_overrides[require_platform_admin] = lambda: SimpleNamespace(
        user_id="operator"
    )
    app.dependency_overrides[get_operator_user_scope] = lambda: OperatorUserScope(
        users=None
    )
    app.state.user_store = users
    app.state.auth_service = auth_service
    app.state.user_service = _UserService()
    return TestClient(app)


@pytest.mark.parametrize(
    ("code", "watermark", "is_stamp"),
    [
        ("REVOCATION_STAMP_LATE", WATERMARK, True),
        ("REVOCATION_STAMP_FAILED", WATERMARK, True),
        # Ruling A: the first write's watermark is no stamp, so no "refused".
        ("REVOCATION_STAMP_FAILED", WATERMARK, False),
        ("REVOCATION_WRITE_FAILED", None, False),
    ],
)
def test_the_answer_states_what_the_failed_stamp_left_in_force(
    caplog, code, watermark, is_stamp
):
    error = TokenRevocationIncomplete(
        "secret-detail",
        error_code=code,
        watermark_before=watermark,
        watermark_is_stamp=is_stamp,
    )
    auth_service = _AuthService(error)
    users = _Users()

    with caplog.at_level(logging.ERROR, logger=auth_routes.logger.name):
        response = _client(auth_service, users).delete("/api/v1/auth/users/doomed")

    assert response.status_code == 200, response.text
    assert auth_service.calls == 2
    assert "doomed" not in users.users
    message = response.json()["message"]
    assert message.startswith("User 'doomed' deleted successfully")
    if not is_stamp:
        assert message.endswith(
            ", but the final revocation stamp failed: a token minted from the "
            "account just before the delete may stay valid until it expires"
        )
    else:
        assert message.endswith(
            ", and the final revocation stamp was not confirmed, but a "
            "revocation stamp written after the delete is in force, so a "
            "token minted from the account before the delete is refused"
        )
    assert "STILL VALID" not in message
    assert "TokenRevocationIncomplete" not in message
    assert code not in message
    assert "2026" not in message
    assert "secret-detail" not in message

    (line,) = [r for r in caplog.records if "Post-delete" in r.getMessage()]
    assert line.target_user_id == USER_ID
    logged = line.getMessage()
    assert f"TokenRevocationIncomplete[{code}]" in logged
    assert ("IS in force" in logged) is is_stamp
    if is_stamp:
        assert watermark.isoformat() in logged
    assert "secret-detail" not in logged
