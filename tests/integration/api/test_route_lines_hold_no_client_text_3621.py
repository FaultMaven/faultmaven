"""What the request sweep (``request_sweep.py``) rests on, and the lines it does
not reach (#3621, #3635)."""

import logging
import re
from unittest.mock import AsyncMock

import pytest
import redis.asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from tests.integration.api.request_sweep import (
    ACCOUNT,
    MARKER,
    OURS,
    ROWS,
    SIGNED,
    UNIT,
    _Operation,
    _written,
    app,
    booted,  # noqa: F401 - the fixture `send` asks for
    send,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.parametrize(
    "path, method, unreachable, said",
    [
        ("/api/v1/cases/{case_id}", "DELETE", None, "idempotent success: "),
        ("/api/v1/sessions/{session_id}", "GET", "redis", "Failed to get session "),
        (
            "/api/v1/knowledge/documents/{document_id}",
            "GET",
            "database",
            "Failed to retrieve document ",
        ),
    ],
)
def test_the_sweep_reaches_the_routes_own_lines(send, path, method, unreachable, said):
    """The positive control: the same request with an id of ours shows it."""
    send.fresh(path)
    request = {"url": re.sub(r"{\w+}", OURS, path), "headers": SIGNED}
    _, lines = send({"method": method, **request}, unreachable)

    assert any(f"{said}{OURS}" in line for _, line in lines), [
        l[:300] for _, l in lines
    ]


def test_a_field_added_to_a_model_is_swept():
    """A route that logs a new field of its body is caught, unnamed here."""

    class Before(BaseModel):
        title: str

    class After(Before):
        nested: list[Before]
        note: str = ""

    small, log = FastAPI(), logging.getLogger("added_field_3635")

    @small.post("/before")
    def before(body: Before):
        log.warning("read a body")

    @small.post("/after")
    def after(body: After):
        log.warning("note %s, first %s", body.note, body.nested[0].title)

    def held(path):
        client, found = TestClient(small), set()
        operation = _Operation(small, path, "POST")
        for where, at in operation.places():
            with _written() as lines:
                client.post(**operation.request(where, at))
            found.update(at for _, line in lines if UNIT in line)
        return found

    assert held("/before") == set()
    assert held("/after") == {("note",), ("nested", 0, "title")}


# --- lines the sweep does not reach -------------------------------------------


def _resent(send, sent, unreachable=None):
    """One request the sweep does not send. ``tests/log_guard.py`` fails the test
    on a line that holds the marker; the last line shows that the route ran."""
    send.fresh(sent["url"])
    answer, lines = send({"headers": SIGNED, "method": "POST", **sent}, unreachable)
    return answer, "".join(line for _, line in lines)


def test_a_refresh_with_no_valid_token_names_no_client(send, monkeypatch):
    refresh = {
        "url": "/api/v1/auth/oauth/token",
        "json": {
            **{"grant_type": "refresh_token", "refresh_token": "x" * 40},
            "client_id": MARKER,
        },
    }
    assert "invalid refresh token" in _resent(send, refresh)[1]

    tokens = app.state.oauth_service.token_generator
    no_subject = AsyncMock(return_value={"jti": "x"})
    monkeypatch.setattr(tokens, "validate_refresh_token", no_subject)
    assert "invalid token payload" in _resent(send, refresh)[1]


async def test_a_client_index_that_fails_names_no_client(send, monkeypatch):
    down = AsyncMock(side_effect=redis.asyncio.ConnectionError("refused"))
    start = {"url": "/api/v1/sessions", "json": {"client_id": MARKER}}
    monkeypatch.setattr(redis.asyncio.client.Pipeline, "execute", down)
    assert "index_session_by_client failed" in _resent(send, start)[1]

    # No route calls this one.
    client = app.state.redis_client
    monkeypatch.setattr(type(client), "delete", down)
    store = app.state.session_service.session_store
    with _written() as lines:
        await store.remove_client_index(ACCOUNT["user_id"], MARKER)
    assert "remove_client_index failed" in lines[-1][1]


def test_an_action_on_a_refuted_hypothesis_is_not_named(send, monkeypatch):
    monkeypatch.setitem(ROWS["hypotheses"], "state", "retired")
    turn = _Operation(app, "/api/v1/cases/{case_id}/turns", "POST")
    _, lines = _resent(send, turn.request("body", ("intent_data", "action")))
    assert "is terminal" in lines


def test_a_claim_is_not_named_by_its_clients_key(send, monkeypatch):
    """Redis grants the claim and fails on its release."""
    upload = _Operation(app, "/api/v1/knowledge/documents", "POST")
    send.fresh(upload.path)
    down = AsyncMock(side_effect=redis.asyncio.ConnectionError("refused"))
    monkeypatch.setattr(type(app.state.redis_client), "eval", down)
    _, lines = send(
        {"method": "POST", **upload.request("header", ("idempotency-key",))}
    )
    released = "Could not release the claim of keyed KB uploads and conversions"
    assert any(released in line for _, line in lines)
