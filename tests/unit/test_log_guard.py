"""``tests/log_guard.py`` reports a line that holds what a test sent (#3635)."""

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import faultmaven
from tests import log_guard

pytestmark = [pytest.mark.unit]

SENT = "a value of the client's"
PLANTED = """
import logging

def write(line, *values):
    logging.getLogger("faultmaven.planted").warning(line, *values)
"""


@pytest.fixture
def client():
    """An app whose one route logs all it was sent, from a file of ours."""
    ours = {}
    planted = str(Path(faultmaven.__file__).with_name("planted.py"))
    exec(compile(PLANTED, planted, "exec"), ours)
    app = FastAPI()

    @app.post("/named/{rest:path}")
    async def log_all(rest: str, request: Request):
        body = (await request.body()).decode()
        ours["write"](
            "%s | %s | %s", rest, dict(request.query_params), dict(request.headers)
        )
        ours["write"](body)

    return TestClient(app)


@pytest.mark.parametrize(
    "sent",
    [
        {"url": f"/named/{SENT}"},
        {"url": "/named/x", "params": {"q": SENT}},
        {"url": "/named/x", "params": {SENT: "1"}},
        {"url": "/named/x", "headers": {"x-any": SENT}},
        {"url": "/named/x", "json": {"deep": [{"leaf": SENT}]}},
        {"url": "/named/x", "json": {SENT: 1}},
        {"url": "/named/x", "params": {"q": 'said "so" twice'}},
        {"url": "/named/x", "files": {"file": (f"{SENT}.log", b"x")}},
        {"url": "/named/x", "files": {"intent": (None, f'{{"action": "{SENT}"}}')}},
    ],
)
def test_a_line_that_holds_a_sent_value_is_found(client, sent):
    with log_guard.expecting() as found:
        client.post(**sent)

    assert found and all("faultmaven/planted.py:" in line for line in found)


@pytest.mark.parametrize(
    "resolved",
    [
        "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11",
        "case_0a1b2c3d4e5f",
        "12345678.25",
        "2026-12-31T00:00:00+00:00",
        "2001:db8::0001:2",
        "faultmaven-copilot",
        "investigating",
        "short",
    ],
)
def test_a_resolved_value_may_be_logged(client, resolved):
    with log_guard.expecting() as found:
        client.post("/named/x", params={"q": resolved})

    assert found == []


def test_what_one_test_sent_is_not_held_against_the_next(client):
    client.post("/named/x", params={"q": SENT})
    assert log_guard.take() != []

    log_guard.start()
    client.post("/named/x")
    assert log_guard.take() == []
