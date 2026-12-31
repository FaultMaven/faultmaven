"""No log line written while a test runs holds a value the test sent in (#3635,
#3626).

Rule 1 of "What a log line may hold" (principles §7): a value from outside our
code is on a line only as what our code resolved it to. Each earlier check drove
the lines its own fix had changed, so a line added later, or a failure branch
nobody listed, was not checked. This one covers whichever lines a test drives.
Installed once, at conftest import, like ``tests/network_guard.py``:

* every request an app answers under test (``Starlette.__call__``) records what
  the client sent: query names and values, header values, path segments that are
  no route's own text, and each name and leaf value of a JSON or form body, a
  file part's name and media type included;
* every reply of a model (``LLMResponse``, whichever provider or double built it)
  records, when its text or its tool calls are read, that text, each call's id,
  name and arguments, and each name and leaf value of the JSON they hold;
* every record a logger emits (``Logger.callHandlers``) is rendered by the
  formatter the root handler uses, and a rendered line holding one of those
  values is reported. The test it belongs to fails.

What a line may hold of them is exempt: a value under :data:`SHORTEST`
characters, an id of a shape we mint, a number, a date or an address, a member of
a set our code declares (:func:`_is_member`), a word of our own source
(:func:`_is_our_word`), and the name of a class the logging code holds
(:func:`_names_a_class`).

Not covered: a sent word our source also holds; a line no test drives, or one
below the level the test runs at; a value a line holds in part or transformed; a
record emitted before the value was read or after the test ended; and what a test
hands to our code without an app or a reply: a response already parsed, a bare
string in place of a reply.
"""

import ast
import contextlib
import functools
import io
import ipaddress
import json
import logging
import os
import re
import sys
from datetime import datetime
from email import message_from_bytes
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, unquote

from starlette.requests import Request

SHORTEST = 8

_SPEC = Path(__file__).parents[1] / "docs/reference/api/openapi.json"
#: Beside a UUID: what ``X-Request-ID`` may be, and an offer's ``proposal_id``.
_ID = re.compile(r"(?:[0-9a-f]{16}){1,2}")
#: Set by the client or the transport, not by the person using it.
_TRANSPORT_HEADERS = frozenset(
    "host accept accept-encoding connection content-length content-type".split()
)
_TEST_CLIENTS = ("testclient", "python-httpx/")
#: Ids of test doubles: an id our store returned, in a shape we do not mint. A
#: new test gives its double an id of a shape we mint instead of adding one here.
_DOUBLES = frozenset(
    "u_creator u_driver u_outsider user-member-a user-member-b session_abc123"
    " case_123abc case_2278_one_id token-unknown".split()
)

_sent: dict[str, None] = {}
_scopes: list[Any] = []
_segments: set[str] = set()
_found: list[str] = []
_expected: list[list[str]] = []


def _nodes(root: Any) -> Iterator[Any]:
    """Each value of a JSON document, containers included, at any depth."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (dict, list)):
            stack.extend(node.values() if isinstance(node, dict) else node)


@functools.cache
def _declared() -> frozenset[str]:
    """Every name and closed value the published API declares."""
    names: set[str] = set()
    for node in _nodes(json.loads(_SPEC.read_text())):
        if isinstance(node, dict):
            closed = [node.get(key) for key in ("const", "default", "name")]
            if isinstance(node.get("enum"), list):
                closed += node["enum"]
            if isinstance(node.get("properties"), dict):
                closed += node["properties"]
            names.update(value for value in closed if isinstance(value, str))
    return frozenset(names)


def _is_member(value: str) -> bool:
    """Whether a set the code declares holds ``value``: the published API's
    names and closed values, a media type a line names, a segment of any route
    template of an app that answered in this test, or a field of the body of a
    request it sent (a small app's own are in no published API). Nothing here
    depends on what else the process loaded."""
    from faultmaven.api.exception_handlers import _declared_names
    from faultmaven.utils.loggable_key import MEDIA_TYPES

    return (
        value in _declared()
        or value in MEDIA_TYPES
        or value in _DOUBLES
        or value in _segments
        or any(value in _declared_names(Request(scope)) for scope in _scopes)
    )


def _is_parsed(value: str) -> bool:
    """A number, a time or an address: what our code can hold parsed. A zone is
    text its client wrote."""
    if "%" in value:
        return False
    for parse in (float, datetime.fromisoformat, ipaddress.ip_address):
        with contextlib.suppress(ValueError):
            parse(value)
            return True
    return False


def note(value: object) -> None:
    """Record one value the running test sent in."""
    from faultmaven.utils.loggable_key import is_minted_id

    if not isinstance(value, str):
        return
    value = value.strip()
    if (
        len(value) < SHORTEST
        or value in _sent
        or is_minted_id(value)
        or _ID.fullmatch(value)
        or _is_parsed(value)
    ):
        return
    _sent[value] = None


def _note_document(document: Any) -> None:
    for node in _nodes(document):
        for value in node if isinstance(node, dict) else [node]:
            note(value)


def _note_field(value: str) -> None:
    """A form field, and the leaves of the JSON document it may hold."""
    note(value)
    with contextlib.suppress(ValueError, RecursionError):
        _note_document(json.loads(value))


def _note_body(content_type: str, body: bytes) -> None:
    if "multipart/" in content_type:
        head = f"Content-Type: {content_type}\r\n\r\n".encode("latin-1")
        for part in message_from_bytes(head + body).walk():
            if not part.is_multipart():
                note(part.get_param("name", header="content-disposition"))
                note(part.get_filename())
                note(part.get("content-type"))
                content = part.get_payload(decode=True) or b""
                _note_field(content.decode("utf-8", "replace"))
    elif "x-www-form-urlencoded" in content_type:
        for name, value in parse_qsl(body.decode("utf-8", "replace")):
            note(name)
            _note_field(value)
    else:
        with contextlib.suppress(ValueError, RecursionError):
            _note_document(json.loads(body))


def _note_request(scope: Any) -> str:
    """Record the request line and headers of ``scope``; its content type."""
    from faultmaven.api.loggable_path import _table

    content_type = ""
    for name, value in scope["headers"]:
        name, value = name.decode("latin-1").lower(), value.decode("latin-1")
        if name == "content-type":
            content_type = value
        if name in _TRANSPORT_HEADERS or value.startswith(_TEST_CLIENTS):
            continue
        for part in (value, *value.split(","), value.partition(" ")[2]):
            note(part)
    query = scope.get("query_string", b"").decode("latin-1")
    for name, value in parse_qsl(query, keep_blank_values=True):
        note(name)
        note(value)
    app = scope.get("app")
    for route in _table(app).compiled if app else ():
        _segments.update(route.template.split("/"))
    for segment in unquote(scope["path"]).split("/"):
        note(segment)
    return content_type


@functools.cache
def _formatter() -> logging.Formatter:
    from faultmaven.infrastructure.logging.config import build_log_formatter

    return build_log_formatter("json", False, io.StringIO())


def _logger_frame() -> Any:
    """The product's frame that logged, past the logging helpers of its own."""
    frame = sys._getframe(1)
    while frame:
        name = frame.f_code.co_filename
        if f"{os.sep}faultmaven{os.sep}" in name and not any(
            part in name
            for part in ("site-packages", "/infrastructure/logging/", "/tests/")
        ):
            return frame
        frame = frame.f_back
    return None


def caller() -> str:
    """The product line that logged, by file and number."""
    frame = _logger_frame()
    if frame is None:
        return ""
    return f"{os.path.relpath(frame.f_code.co_filename)}:{frame.f_lineno}"


def _names_a_class(value: str) -> bool:
    """Whether the code that logged holds a class of this name: a reply calls the
    schema it answers in by its name, and a line may say which schema that was."""
    held = _logger_frame().f_locals.values()
    return any(isinstance(each, type) and each.__name__ == value for each in held)


#: A frame of a rendered traceback: its place and the source lines under it.
_FRAME = re.compile(r'^  File ".*\n(?:    .*(?:\n|$))*', re.MULTILINE)


@functools.cache
def _is_our_word(value: str) -> bool:
    """Whether the product's own text holds ``value``: a string or a keyword in its
    source, docstrings aside. On a line nobody can tell such a word from the same
    word sent by a client."""
    # A literal can be escaped or split over lines, a run of letters is not.
    run = max(re.findall("[A-Za-z0-9]+", value), key=len, default="")
    for path in (Path(__file__).parents[1] / "faultmaven").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if run not in source:
            continue
        tree = list(ast.walk(ast.parse(source)))
        prose = {id(node.value) for node in tree if isinstance(node, ast.Expr)}
        for node in tree:
            if isinstance(node, ast.keyword) and value in (node.arg or ""):
                return True
            if isinstance(node, ast.Constant) and id(node) not in prose:
                if isinstance(node.value, str) and value in node.value:
                    return True
    return False


def _holds(line: str, record: logging.LogRecord, value: str) -> bool:
    """Whether a field of ``line`` holds ``value``, the source lines a traceback
    quotes aside."""
    escaped = json.dumps(value)[1:-1]
    for node in _nodes(json.loads(line)):
        for text in (*node, node) if isinstance(node, dict) else (node,):
            if isinstance(text, str) and text != record.name:
                text = _FRAME.sub("", text)
                if value in text or escaped in text:
                    return True
    return False


def _check(record: logging.LogRecord) -> None:
    where = caller() if _sent else ""
    if not where:  # a library's line, or a test's own
        return
    try:
        line = _formatter().format(record)
    except Exception:  # a record that cannot be rendered is the handler's to report
        return
    for value in list(_sent):
        if value in line or json.dumps(value)[1:-1] in line:
            if not _holds(line, record, value):
                continue
            if _is_member(value) or _is_our_word(value) or _names_a_class(value):
                continue
            found = f"{where} logged the value sent as {value[:80]!r}"
            (_expected[-1] if _expected else _found).append(found)


def _note_reply(name: str, value: Any) -> None:
    """Record a field of a model's reply: its text, a tool call's name, id and
    arguments, and each name and leaf of a JSON document either holds."""
    if name == "tool_calls":
        for call in value or ():
            note(call.id)
            for part in call.function.values():
                _note_reply("content", part)
    elif isinstance(value, str):
        from faultmaven.infrastructure.llm.json_response import json_payload_text

        note(value)
        _note_field(json_payload_text(value))
    else:
        _note_document(value)


class _ReplyField:
    """A field of ``LLMResponse``, recorded each time it is read: a reply that one
    test built may be read by the next."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __get__(self, reply: Any, owner: Any = None) -> Any:
        if reply is None:
            return self
        value = reply.__dict__[self.name]
        _note_reply(self.name, value)
        return value

    def __set__(self, reply: Any, value: Any) -> None:
        reply.__dict__[self.name] = value


def start() -> None:
    """A new test runs: nothing was sent yet."""
    for noted in (_sent, _scopes, _segments, _found):
        noted.clear()


def take() -> list[str]:
    """What the running test's lines held, each once, then forget it."""
    found = list(dict.fromkeys(_found))
    _found.clear()
    return found


@contextlib.contextmanager
def expecting() -> Iterator[list[str]]:
    """Lines that hold a sent value inside the block are the test's subject."""
    sink: list[str] = []
    _expected.append(sink)
    try:
        yield sink
    finally:
        _expected.remove(sink)


def install() -> None:
    """Patch the process once; ``tests/conftest.py`` is imported twice in one."""
    from starlette.applications import Starlette

    from faultmaven.infrastructure.llm.providers.base import LLMResponse

    if getattr(Starlette.__call__, "_log_guard", False):
        return
    serve, emit = Starlette.__call__, logging.Logger.callHandlers

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await serve(self, scope, receive, send)
        content_type = _note_request({**scope, "app": self})
        _scopes.append(scope)
        body = bytearray()

        async def noted():
            message = await receive()
            body.extend(message.get("body", b""))
            if message["type"] == "http.request" and not message.get("more_body"):
                _note_body(content_type, bytes(body))
            return message

        return await serve(self, scope, noted, send)

    def callHandlers(self, record):
        _check(record)
        return emit(self, record)

    for name in ("content", "tool_calls"):
        setattr(LLMResponse, name, _ReplyField(name))
    __call__._log_guard = True
    Starlette.__call__ = __call__
    logging.Logger.callHandlers = callHandlers
