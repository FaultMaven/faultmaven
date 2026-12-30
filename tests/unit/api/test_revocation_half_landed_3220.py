"""An operator route whose token revocation did not finish says what landed (#3220).

The four routes run over the real ``UserService`` and ``AuthService``; only the
revocation store misbehaves. It fails on its first write (nothing known to be in
force), fails on the final stamp, or lands every stamp past the allowance (both
leave a watermark in force).
"""

import itertools
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.middleware import auth as middleware_auth
from faultmaven.api.routes.admin import get_user_service
from faultmaven.api.routes.admin import router as admin_router
from faultmaven.api.v1 import auth_dependencies
from faultmaven.infrastructure.persistence.user_repository import (
    InMemoryUserRepository,
    User,
)
from faultmaven.modules.auth.api.auth import router as auth_router
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from faultmaven.modules.auth.domain.services import auth_service as auth_module
from faultmaven.modules.auth.domain.services.user_service import UserService
from tests.utils import InMemoryRevocationStore

pytestmark = [pytest.mark.unit, pytest.mark.security]

TARGET = "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11"
IN_FORCE, NONE_KNOWN = "REVOCATION_UNCONFIRMED", "REVOCATION_NOT_IN_FORCE"
MODES = {"first-write": NONE_KNOWN, "stamp": IN_FORCE, "late": IN_FORCE}

REFUSED = (
    "are refused, but a session started shortly before or during this request "
    "may still be active."
)
ROLE_UNCONFIRMED = (
    "The user's sessions were not confirmed signed out: an access token already "
    "issued keeps the old role until it expires; a refreshed one carries the new "
    "role."
)
FINISH = (
    "Do not repeat this request. To finish, revoke the user's tokens with POST "
    "/api/v1/auth/users/5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11/revoke-tokens. This is an API call; the "
    "dashboard has no control for it. Reload the list to see the saved change."
)
AGAIN = (
    "This answer does not confirm that the id names an account. Send this "
    "request again to finish."
)
ASSIGNED = "The role change was saved: the user now has role 'admin'."
REMOVED = "The role change was saved: role 'member' was removed."
DEACTIVATED = (
    "The user was deactivated: no new sign-in or token refresh is accepted "
    "while the account is inactive."
)
#: route -> (method, path, body, answer by code, status of a repeat)
ROUTES = {
    "assign": (
        "POST",
        f"/api/v1/admin/users/{TARGET}/roles",
        {"role": "admin"},
        {
            IN_FORCE: f"{ASSIGNED} Tokens issued earlier {REFUSED} {FINISH}",
            NONE_KNOWN: f"{ASSIGNED} {ROLE_UNCONFIRMED} {FINISH}",
        },
        409,
    ),
    "remove": (
        "DELETE",
        f"/api/v1/admin/users/{TARGET}/roles/member",
        None,
        {
            IN_FORCE: f"{REMOVED} Tokens issued earlier {REFUSED} {FINISH}",
            NONE_KNOWN: f"{REMOVED} {ROLE_UNCONFIRMED} {FINISH}",
        },
        404,
    ),
    "deactivate": (
        "POST",
        f"/api/v1/admin/users/{TARGET}/deactivate",
        None,
        {
            IN_FORCE: f"{DEACTIVATED} Tokens issued earlier {REFUSED} {FINISH}",
            NONE_KNOWN: (
                f"{DEACTIVATED} Signing out the user's existing sessions could "
                "not be confirmed: treat their access tokens as valid until they "
                f"expire. {FINISH}"
            ),
        },
        409,
    ),
    "revoke": (
        "POST",
        f"/api/v1/auth/users/{TARGET}/revoke-tokens",
        None,
        {
            IN_FORCE: f"Tokens issued earlier to '5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11' {REFUSED} {AGAIN}",
            NONE_KNOWN: (
                "No revocation was confirmed for '5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11': treat that account's "
                f"existing tokens as valid until they expire. {AGAIN}"
            ),
        },
        200,
    ),
}


class _FailingStore(InMemoryRevocationStore):
    """Raises on the watermark writes numbered in ``fail``."""

    def __init__(self, fail=()):
        super().__init__()
        self.fail, self.writes = set(fail), 0

    async def revoke_user_tokens_before(self, *args, **kwargs):
        self.writes += 1
        if self.writes in self.fail:
            raise ConnectionError("store went away")
        await super().revoke_user_tokens_before(*args, **kwargs)


@pytest.fixture
def world(monkeypatch):
    """The two routers over real services; ``break_store(mode)`` half-lands the
    next revocation."""
    store, repo, audit = _FailingStore(), InMemoryUserRepository(), AsyncMock()
    now = datetime.now(timezone.utc)
    repo._users[TARGET] = User(
        user_id=TARGET,
        username="t",
        display_name="T",
        email="t@example.com",
        roles=["user", "member"],
        created_at=now,
        updated_at=now,
    )
    auth_service = auth_module.AuthService(revocation_store=store)
    service = UserService(
        user_repo=repo,
        auth_service=auth_service,
        token_generator=MagicMock(),
        audit_log=audit,
    )
    operator = AuthenticatedUser(
        user_id="op-1", enterprise_id="e", email="o@e.com", roles=[], permissions=[]
    )
    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(auth_router, prefix="/api/v1")
    app.exception_handlers.update(get_exception_handlers())
    app.state.auth_service = auth_service
    app.state.user_store = SimpleNamespace(get_user=repo.get, user_repository=repo)
    for module in (middleware_auth, auth_dependencies):
        app.dependency_overrides[module.require_platform_admin] = lambda: operator
    app.dependency_overrides[get_user_service] = lambda: service

    def break_store(mode):
        store.fail = {"first-write": {1}, "stamp": {2}, "late": set()}[mode]
        if mode == "late":
            late = SimpleNamespace(monotonic=itertools.count().__next__)
            monkeypatch.setattr(auth_module, "time", late)

    client = TestClient(app, raise_server_exceptions=False)

    def call(route):
        method, path, body, *_ = ROUTES[route]
        return client.request(method, path, json=body)

    world = SimpleNamespace(repo=repo, audit=audit, store=store, call=call)
    world.break_store, world.auth_service = break_store, auth_service
    return world


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("route", ROUTES)
def test_a_half_landed_revocation_says_what_landed(world, caplog, route, mode):
    code = MODES[mode]
    world.break_store(mode)

    with caplog.at_level(logging.ERROR):
        resp = world.call(route)

    assert resp.status_code == 500
    assert resp.headers.get("x-error-code") == code
    assert resp.json()["detail"] == ROUTES[route][3][code]
    assert "retry-after" not in resp.headers
    for leak in ("Failed to", "TokenRevocation", "ConnectionError", "+00:00"):
        assert leak not in resp.text
    logged = [r for r in caplog.records if "did not finish" in r.getMessage()]
    assert len(logged) == 1 and "TokenRevocationIncomplete[" in logged[0].getMessage()
    assert logged[0].target_user_id == TARGET and logged[0].exc_info


@pytest.mark.parametrize("route", ROUTES)
def test_the_sentence_is_true_and_a_repeat_answers_as_it_says(world, route):
    """The change is saved, and a repeat over a working store is refused on the
    routes that say not to repeat, and finishes the revoke."""
    world.break_store("first-write")
    world.call(route)

    saved = world.repo._users[TARGET]
    assert saved.is_active is (route != "deactivate")
    expected = {"assign": ["user", "admin"], "remove": ["user", "viewer"]}
    assert saved.roles == expected.get(route, ["user", "member"])

    world.store.fail = set()
    assert world.call(route).status_code == ROUTES[route][4]
    # The remedy the other three name works, on a deactivated account too.
    assert world.call("revoke").status_code == 200


@pytest.mark.parametrize(
    ("route", "event"), [("assign", "role_assigned"), ("remove", "role_removed")]
)
@pytest.mark.parametrize("mode", MODES)
def test_a_saved_role_change_is_audited_once_whatever_the_revocation_did(
    world, route, event, mode
):
    world.break_store(mode)

    assert world.call(route).status_code == 500

    world.audit.log_event.assert_awaited_once()
    logged = world.audit.log_event.await_args.kwargs
    assert logged["event_type"].value == event
    assert logged["details"]["changed_by"] == "op-1"


@pytest.mark.parametrize(
    ("route", "detail"),
    [
        ("assign", "Failed to assign role"),
        ("remove", "Failed to remove role"),
        ("deactivate", "Failed to deactivate user"),
        ("revoke", "Token revocation failed"),
    ],
)
def test_any_other_failure_keeps_the_generic_answer(world, route, detail):
    world.auth_service.revoke_user_tokens = AsyncMock(side_effect=RuntimeError("x"))

    resp = world.call(route)

    assert (resp.status_code, resp.json()["detail"]) == (500, detail)
    assert "x-error-code" not in resp.headers


@pytest.mark.parametrize("route", ROUTES)
def test_the_published_contract_names_both_codes(route):
    spec = Path(__file__).resolve().parents[3] / "docs/reference/api/openapi.json"
    paths = json.loads(spec.read_text())["paths"]
    method, path, *_ = ROUTES[route]
    template = path.replace(TARGET, "{user_id}").replace("/member", "/{role}")

    answer = paths[template][method.lower()]["responses"]["500"]

    schema = answer["headers"]["x-error-code"]["schema"]
    assert set(schema["enum"]) == {IN_FORCE, NONE_KNOWN}
