"""No record of a request holds the text sent where one of our ids belongs
(#3621), swept over the served routes.

Every operation with a path parameter, and the ones that read a session, case or
document id from the body or the query, is sent :data:`MARKER` for each path
parameter, whatever its name, and for each such id: once against stores that
answer and hold no such row, once with the database unreachable and once with
Redis unreachable. The two faults reach the lines a handler writes when its
lookup fails. A path parameter whose declaration refuses the marker is sent it
all the same, for the refusal's own lines, and then a value it accepts. A line
written after the row was found is out of reach here: its id is one the store
holds.
"""

import logging
import re
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.api.middleware.auth import get_current_user
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.infrastructure.logging.config import FaultMavenLogger
from faultmaven.main import app
from faultmaven.modules.auth.contracts import AuthenticatedUser, DevUser
from tests.integration.api.test_one_correlation_id_per_request_2278 import (
    _at_debug,
)
from tests.unit.api.test_loggable_path_3621 import _operations

pytestmark = [pytest.mark.integration, pytest.mark.security]

MARKER = "ann.marker"
OURS = "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11"
ROLES = ["user", "admin", "platform_admin"]
ACCOUNT = {"user_id": "user_3621", "email": "op@example.com", "roles": ROLES}
OPERATOR = DevUser(
    **ACCOUNT, username="op", display_name="op", created_at=datetime.now(timezone.utc)
)
CLAIMED = AuthenticatedUser(
    **ACCOUNT, enterprise_id=STANDALONE_ENTERPRISE_ID, permissions=[]
)
OPERATORS = {
    require_authentication: lambda: OPERATOR,
    get_current_user: lambda: CLAIMED,
}
# These name an id outside the path.
CLAIMS = [
    ("/api/v1/cases", "POST"),
    ("/api/v1/reports/generate", "POST"),
    ("/api/v1/admin/grants", "POST"),
    ("/api/v1/knowledge/drafts/verify-batch", "POST"),
]
# Its handler refuses any text but a role's, before it reads the account.
A_ROLE = ("/api/v1/admin/users/{user_id}/roles/member", "DELETE")
# Sorted: the workers of one run must collect the same order.
SWEPT = sorted(
    [*CLAIMS, A_ROLE] + [served for served in _operations(app) if "{" in served[0]]
)


class _Written(logging.Handler):
    """Each record as the root handler writes it, traceback included."""

    def __init__(self, formatter):
        super().__init__(level=logging.DEBUG)
        self.setFormatter(formatter)
        self.lines = []

    def emit(self, record):
        # The test client logs the URL it calls; it is not the app.
        if not record.name.startswith("httpx"):
            self.lines.append(self.format(record))


def _value(name, schema, text):
    """A value ``schema`` accepts: ``text`` for an id, else the least that will do."""
    if "$ref" in schema:
        schema = app.openapi()["components"]["schemas"][schema["$ref"].split("/")[-1]]
    if options := schema.get("anyOf"):
        return _value(name, options[0], text)
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    if schema.get("type") == "object":
        required = schema.get("required", ())
        return {
            key: _value(key, value, text)
            for key, value in schema.get("properties", {}).items()
            if key in required or key.endswith(("_id", "_ids"))
        }
    if schema.get("type") == "array":
        return [_value(name, schema["items"], text)]
    if schema.get("type") == "string":
        if name.endswith(("_id", "_ids")):
            return text
        return "member" if name == "role" else "x" * schema.get("minLength", 1)
    return 1


@contextmanager
def _unreachable(store):
    with ExitStack() as faults:
        if store == "database":
            down = OperationalError("SELECT", {}, OSError("connection refused"))
            for name in ("execute", "scalar", "scalars", "get", "flush", "commit"):
                fault = AsyncMock(side_effect=down)
                faults.enter_context(patch.object(AsyncSession, name, fault))
        elif store == "redis":
            client = type(app.state.redis_client)
            down = redis.asyncio.ConnectionError("connection refused")
            fault = AsyncMock(side_effect=down)
            faults.enter_context(patch.object(client, "execute_command", fault))
        yield


@pytest.fixture
def send(booted_app_client, monkeypatch):
    """Sends one operation with ``text`` for each id and each path parameter, bar
    those in ``valid``; returns its answer and every line the app wrote for it."""
    client = booted_app_client
    monkeypatch.setattr(client._transport, "raise_server_exceptions", False)
    for identity, answer in OPERATORS.items():
        monkeypatch.setitem(app.dependency_overrides, identity, answer)
    # Each request is the first of its account and its address.
    client.portal.call(app.state.redis_client.flushall)

    def request(path, method, unreachable, text, valid=()):
        documented = app.openapi()["paths"].get(path, {}).get(method.lower(), {})
        body = documented.get("requestBody", {}).get("content", {})
        sent = {
            "params": {
                query["name"]: _value(query["name"], query["schema"], text)
                for query in documented.get("parameters", ())
                if query["in"] == "query" and query["required"]
            }
        }
        for media_type, content in body.items():
            key = "json" if media_type == "application/json" else "data"
            sent[key] = _value("", content["schema"], text)
        placed = {
            parameter["name"]: _value("", parameter["schema"], text)
            for parameter in documented.get("parameters", ())
            if parameter["in"] == "path" and parameter["name"] in valid
        }
        url = re.sub(r"{(\w+)}", lambda p: str(placed.get(p[1], text)), path)
        [root] = [
            handler
            for handler in logging.getLogger().handlers
            if getattr(handler, FaultMavenLogger._ROOT_HANDLER_MARKER, False)
        ]
        written = _Written(root.formatter)
        logging.getLogger().addHandler(written)
        try:
            with _at_debug(), _unreachable(unreachable):
                return client.request(method, url, **sent), written.lines
        finally:
            logging.getLogger().removeHandler(written)

    return request


def _refused(response):
    """Where each value stood that the route's declaration refused."""
    errors = response.json().get("errors") if response.status_code == 422 else None
    return [error["loc"] for error in errors or ()]


@pytest.mark.parametrize("unreachable", [None, "database", "redis"])
@pytest.mark.parametrize("path, method", SWEPT)
def test_no_line_holds_what_was_sent_for_an_id(send, path, method, unreachable):
    response, lines = send(path, method, unreachable, MARKER)
    refusal = []
    if in_path := [loc[1] for loc in _refused(response) if loc[0] == "path"]:
        refusal = lines
        response, lines = send(path, method, unreachable, MARKER, valid=in_path)

    # Not vacuous: the route's own code ran, and only the store named is down.
    assert response.status_code not in (405, 429), response.text
    assert _refused(response) == [], response.text
    assert "Authentication required" not in response.text
    assert any("Request started" in line for line in lines)
    if unreachable is None:
        assert response.status_code < 500, response.text
        assert [line for line in lines if '"level": "error"' in line] == []
    assert [line for line in refusal + lines if MARKER in line] == []


@pytest.mark.parametrize(
    "path, method, unreachable, said",
    [
        ("/api/v1/cases/{case_id}", "DELETE", None, "idempotent success: "),
        ("/api/v1/sessions/{session_id}", "GET", "redis", "Failed to get session "),
        (
            "/api/v1/knowledge/documents/{document_id}",
            "GET",
            "database",
            "Failed to get visible knowledge item ",
        ),
        ("/api/v1/cases", "POST", "redis", "Cannot evaluate session ownership for "),
    ],
)
def test_the_sweep_reaches_the_routes_own_lines(send, path, method, unreachable, said):
    """The positive control: the same request with an id of ours shows it."""
    _, lines = send(path, method, unreachable, OURS)

    assert any(f"{said}{OURS}" in line for line in lines), lines
