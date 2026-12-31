"""``tests/log_guard.py`` reports a line that holds what a test sent (#3635)."""

import linecache
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

import faultmaven
from tests import log_guard

pytestmark = [pytest.mark.unit]

SENT = "a value of the client's"
#: A file of ours, by a name coverage leaves out: it is on no disk.
PLANTED = Path(faultmaven.__file__).with_name("test_planted.py")
SOURCE = """
import logging

logger = logging.getLogger("faultmaven.gatekeeper")
REFUSED = "the operator is refused"

def write(line, *values):
    logger.warning(line, *values)

def in_an_f_string(sent):
    logger.warning(f"The platform operator signed in: {sent}")

def in_a_template(sent):
    logger.warning("The platform operator %s signed in", sent)

def in_a_field(sent):
    logger.warning("signed in", extra={"operator": 1, "by": sent})

def in_a_key_set_later(sent):
    fields = {"by": sent}
    fields["operator"] = 1
    logger.warning("signed in", extra=fields)

def in_a_constant(sent):
    logger.warning(REFUSED, extra={"by": sent})

def in_a_variable(sent):
    said = f"The operator signed in: {sent}"
    logger.warning(said)

def in_a_helper(sent):
    write("%s: %s", "operator", sent)

def in_the_loggers_name(sent):
    logger.warning(f"signed in: {sent}")

def in_a_traceback(sent):
    try:
        raise ValueError(operator := sent)
    except ValueError:
        logger.exception("signed in: %s", sent)
"""


@pytest.fixture
def ours(monkeypatch):
    """What a file of ours holds, its source where a traceback finds it."""
    lines = SOURCE.splitlines(keepends=True)
    entry = (len(SOURCE), None, lines, str(PLANTED))
    monkeypatch.setitem(linecache.cache, str(PLANTED), entry)
    held = {}
    exec(compile(SOURCE, str(PLANTED), "exec"), held)
    return held


@pytest.fixture
def client(ours):
    """An app whose routes log what they were sent, from a file of ours."""
    app = FastAPI()

    @app.post("/told/{how}")
    async def tell(how: str, word: str, sent: str):
        ours[how](sent)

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

    assert found and all("faultmaven/test_planted.py:" in line for line in found)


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


@pytest.mark.parametrize(
    "how, word",
    [
        ("in_an_f_string", "operator"),
        ("in_a_template", "operator"),
        ("in_a_field", "operator"),
        ("in_a_key_set_later", "operator"),
        ("in_a_constant", "operator"),
        ("in_a_variable", "operator"),
        ("in_a_helper", "operator"),
        ("in_the_loggers_name", "gatekeeper"),
        ("in_a_traceback", "operator"),
    ],
)
def test_a_word_of_our_own_text_is_not_the_clients(client, how, word):
    """The word is sent, and the line holds it as our text; then as its value."""
    with log_guard.expecting() as found:
        client.post(f"/told/{how}", params={"word": word, "sent": "x"})
    assert found == []

    with log_guard.expecting() as found:
        client.post(f"/told/{how}", params={"word": word, "sent": word})
    assert found != []


def test_a_sent_media_type_and_a_zone_are_text(client):
    for sent in (
        {"files": {"file": ("x.log", b"x", "a-name/of-hers")}},
        {"params": {"q": "fe80::1%a-name"}},
    ):
        with log_guard.expecting() as found:
            client.post("/named/x", **sent)
        assert found != []


def test_what_is_exempt_does_not_depend_on_what_is_loaded(client):
    """A field of a model no request of this test met is a client's word."""

    class Loaded(BaseModel):
        a_name_of_hers: str

    with log_guard.expecting() as found:
        client.post("/named/x", params={"q": "a_name_of_hers"})
    assert found != []


def test_what_one_test_sent_is_not_held_against_the_next(client):
    client.post("/named/x", params={"q": SENT})
    assert log_guard.take() != []

    log_guard.start()
    client.post("/named/x")
    assert log_guard.take() == []
