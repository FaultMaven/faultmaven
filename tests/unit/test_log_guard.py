"""``tests/log_guard.py`` reports a line that holds what a test sent (#3635), or
what a model's reply held (#3626)."""

import linecache
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

import faultmaven
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from tests import log_guard

pytestmark = [pytest.mark.unit]

SENT = "a grumbelow of hers"
#: A file of ours, by a name coverage leaves out: it is on no disk.
PLANTED = Path(faultmaven.__file__).with_name("test_planted.py")
#: Every way a value reaches a line beside a word of ours, ``operator``.
SOURCE = """
import logging

logger = logging.getLogger("faultmaven.gatekeeper")
REFUSED = "the operator is refused"
label: str = "the operator role"

class Named:
    title = "operator"

def write(line, *values, **fields):
    logger.warning(line, *values, extra=fields)

def in_a_schemas_name(schema):
    logger.warning("asked in %s", getattr(schema, "__name__", schema))

def in_an_f_string(sent):
    logger.warning(f"The platform operator signed in: {sent}")

def in_a_template(sent):
    logger.warning("The platform operator %s signed in", sent)

def as_a_key(sent):
    logger.warning("the operator signed in", extra={sent: 1})

def beside_a_key(sent):
    logger.warning("signed in", extra={"operator": 1, "by": sent})

def beside_a_value(sent):
    logger.warning("signed in", extra={"role": "operator", "by": sent})

def beside_a_key_set_later(sent):
    fields = {"by": sent}
    fields["operator"] = 1
    logger.warning("signed in", extra=fields)

def beside_a_constant(sent):
    logger.warning(REFUSED, extra={"by": sent})

def beside_an_annotated_constant(sent):
    logger.warning("%s: %s", label, sent)

def beside_a_class_attribute(sent):
    logger.warning("%s: %s", Named.title, sent)

def in_a_variable(sent):
    said = f"The operator signed in: {sent}"
    logger.warning(said)

def in_a_helper(sent):
    write("%s: %s", "operator", sent)

def in_a_helpers_keyword(sent):
    write("signed in", kind="operator", by=sent)

def in_a_default(sent):
    kind = sent or "operator"
    logger.warning(f"signed in: {kind}")

def in_a_traceback(sent):
    grumbelow_of_ours = sent
    try:
        raise ValueError(grumbelow_of_ours)
    except ValueError:
        logger.exception("the operator signed in: %s", sent)
"""
SHAPES = re.findall(r"^def (\w+)\(sent\)", SOURCE, re.MULTILINE)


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
    async def tell(how: str, sent: str, word: str = ""):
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
        {"url": "/named/x", "params": {"q": 'said "grumbelow" twice'}},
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


@pytest.mark.parametrize("how", SHAPES)
def test_a_word_of_our_own_source_is_never_reported(client, how):
    """On a line nobody can tell it from ours, sent or not."""
    for sent in ("operator", "x"):
        with log_guard.expecting() as found:
            client.post(f"/told/{how}", params={"word": "operator", "sent": sent})
        assert found == []


@pytest.mark.parametrize("how", SHAPES)
def test_any_other_word_is_reported_wherever_the_line_holds_it(client, how):
    with log_guard.expecting() as found:
        client.post(f"/told/{how}", params={"sent": SENT})
    assert found != []


def test_a_loggers_name_and_a_quoted_source_line_are_ours(client):
    for word in ("gatekeeper", "grumbelow_of_ours"):
        with log_guard.expecting() as found:
            client.post("/told/in_a_traceback", params={"word": word, "sent": "x"})
        assert found == []


def test_a_word_is_ours_as_a_string_or_a_keyword_not_as_prose():
    assert log_guard._is_our_word("client not in OAUTH_ALLOWED_CLIENTS")
    assert log_guard._is_our_word("timeout_keep_alive")
    # Of a docstring, of ``faultmaven/server.py``.
    assert not log_guard._is_our_word("every launch path executes")


def test_a_sent_media_type_and_a_zone_are_text(client):
    for sent in (
        {"files": {"file": ("x.log", b"x", "grumbelow/of-hers")}},
        {"params": {"q": "fe80::1%grumbelow"}},
    ):
        with log_guard.expecting() as found:
            client.post("/named/x", **sent)
        assert found != []


def test_what_is_exempt_does_not_depend_on_what_is_loaded(client):
    """A field of a model no request of this test met is a client's word."""

    class Loaded(BaseModel):
        grumbelow_of_hers: str

    with log_guard.expecting() as found:
        client.post("/named/x", params={"q": "grumbelow_of_hers"})
    assert found != []


def test_what_one_test_sent_is_not_held_against_the_next(client):
    client.post("/named/x", params={"q": SENT})
    assert log_guard.take() != []

    log_guard.start()
    client.post("/named/x")
    assert log_guard.take() == []


def _reply(text="", **call):
    function = {"name": call.get("name", ""), "arguments": call.get("arguments", "{}")}
    calls = [ToolCall(id=call.get("id", ""), type="function", function=function)]
    given = {"confidence": 1.0, "provider": "local", "model": "none"}
    given |= {"tokens_used": 1, "response_time_ms": 1}
    return LLMResponse(content=text, tool_calls=calls, **given)


@pytest.mark.parametrize(
    "reply",
    [
        _reply(SENT),
        _reply(f'{{"deep": [{{"leaf": "{SENT}"}}]}}'),
        _reply(f'```json\n{{"{SENT}": 1}}\n```'),
        _reply(name=SENT),
        _reply(id=SENT),
        _reply(arguments=f'{{"query": "{SENT}"}}'),
        _reply(arguments={"query": SENT}),
        _reply(arguments=SENT),
    ],
)
def test_a_line_that_holds_a_value_of_a_reply_is_found(ours, reply):
    """In every test that reads the reply, not only the one that built it."""
    for _ in range(2):
        log_guard.start()
        with log_guard.expecting() as found:
            assert reply.content or reply.tool_calls
            ours["write"]("the model said %s", SENT)
        assert found != []


def test_a_line_may_name_the_schema_a_reply_was_asked_in(ours):
    for schema, reported in ((type(SENT, (BaseModel,), {}), False), (SENT, True)):
        with log_guard.expecting() as found:
            assert _reply(name=SENT).tool_calls
            ours["in_a_schemas_name"](schema)
        assert bool(found) is reported
