"""No log line written while a test runs holds a value the test sent in (#3635).

Rule 1 of "What a log line may hold" (principles §7): a value from outside our
code is on a line only as what our code resolved it to. Each earlier check drove
the lines its own fix had changed, so a line added later, or a failure branch
nobody listed, was not checked. This one covers whichever lines a test drives.
Installed once, at conftest import, like ``tests/network_guard.py``:

* every request an app answers under test (``Starlette.__call__``) records what
  the client sent: query names and values, header values, path segments that are
  no route's own text, and each name and leaf value of a JSON or form body, a
  file part's name and media type included;
* every record a logger emits (``Logger.callHandlers``) is rendered by the
  formatter the root handler uses, and a rendered line holding one of those
  values is reported. The test it belongs to fails.

What a line may hold of them is exempt: a value under :data:`SHORTEST`
characters, an id of a shape we mint, a number, a date or an address, and a
member of a set our code declares (:func:`_is_member`). A sent word can also be a
word of ours: what the logging statement and its callers wrote themselves is no
sent value (:func:`_holds`).

Not covered: a line no test drives, or one below the level the test runs at; a
value a line holds in part or transformed; a record emitted before the value was
read or after the test ended; and what a test hands to our code without an app.
"""

import ast
import contextlib
import functools
import io
import ipaddress
import json
import linecache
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
    from faultmaven.models.api import DataType
    from faultmaven.models.api_models import QueryIntent
    from faultmaven.modules.auth.domain.services.service_account_provisioning import (
        SERVICE_CLIENT_ID,
    )

    # The shipped ``oauth_allowed_clients``, and our service client.
    names = {"faultmaven-copilot", SERVICE_CLIENT_ID}
    # The spec publishes these two as plain text: a turn's intent, a JSON document
    # in a form field, and the class a reclassification takes.
    classes = {"enum": [kind.value for kind in DataType]}
    unpublished = [QueryIntent.model_json_schema(), classes]
    for node in _nodes([json.loads(_SPEC.read_text()), *unpublished]):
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
    names and closed values, a media type a line names, or a field of the body
    or a part of the route of a request this test sent (a small app's own are in
    no published API). Nothing here depends on what else the process loaded."""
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


def _product_frames() -> Iterator[Any]:
    """The frames of the product's code on the stack, innermost first, past the
    logging helpers of its own."""
    frame = sys._getframe(1)
    while frame:
        name = frame.f_code.co_filename
        if f"{os.sep}faultmaven{os.sep}" in name and not any(
            part in name for part in ("site-packages", "/infrastructure/logging/")
        ):
            if f"{os.sep}tests{os.sep}" not in name:
                yield frame
        frame = frame.f_back


def caller() -> str:
    """The product line that logged."""
    for frame in _product_frames():
        return f"{os.path.relpath(frame.f_code.co_filename)}:{frame.f_lineno}"
    return ""


#: A frame of a rendered traceback: its place and the source lines under it.
_FRAME = re.compile(r'^  File ".*\n(?:    .*(?:\n|$))*', re.MULTILINE)
#: What a template puts a value in place of, for ``%`` and for ``str.format``.
_PLACEHOLDER = re.compile(r"%[-#0 +]*\d*(?:\.\d+)?[sdrfxi]|{\w*}")


@functools.cache
def _parsed(path: str) -> list[ast.AST]:
    return list(ast.walk(ast.parse("".join(linecache.getlines(path)))))


def _targets(node: ast.Assign | ast.AugAssign) -> set[str]:
    """The names an assignment gives a value: ``fields`` and ``key`` of
    ``fields["key"]``."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    named = [part for target in targets for part in ast.walk(target)]
    names = {part.id for part in named if isinstance(part, ast.Name)}
    keys = {part.value for part in named if isinstance(part, ast.Constant)}
    return names | {key for key in keys if isinstance(key, str)}


def _literals(frame: Any) -> Iterator[tuple[bool, str]]:
    """The text our code wrote in the statement ``frame`` is at: its literals,
    keywords included, and those of the names it reads: a constant of the
    module, or a variable the function assigned before it. Each with whether it
    is a key: a key accounts for a field's name, never for its value."""
    code = frame.f_code
    _, end, _, column = list(code.co_positions())[frame.f_lasti // 2]
    tree = _parsed(code.co_filename)
    todo: list[ast.AST] = [
        node
        for node in tree
        if isinstance(node, (ast.Call, ast.Await))
        and (node.end_lineno, node.end_col_offset) == (end, column)
    ]
    names, scope = set(), range(code.co_firstlineno, frame.f_lineno + 1)
    while todo:
        nodes = list(ast.walk(todo.pop()))
        keys = [k for node in nodes if isinstance(node, ast.Dict) for k in node.keys]
        for node in nodes:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for text in _PLACEHOLDER.split(node.value):
                    yield node in keys, text
            elif isinstance(node, ast.keyword) and node.arg:
                yield True, node.arg
            elif isinstance(node, ast.Name) and node.id not in names:
                names.add(node.id)
                constant = frame.f_globals.get(node.id)
                if isinstance(constant, str):
                    yield from ((False, t) for t in _PLACEHOLDER.split(constant))
                for assigned in tree:
                    if (
                        isinstance(assigned, (ast.Assign, ast.AugAssign))
                        and assigned.lineno in scope
                        and node.id in (named := _targets(assigned))
                    ):
                        todo.append(assigned.value)
                        yield from ((True, name) for name in named)


def _holds(line: str, record: logging.LogRecord, value: str) -> bool:
    """Whether ``line`` holds ``value`` beyond the text our code wrote there.

    A sent word can stand in a line's own words: ``operator`` in "the platform
    operator". Each literal of the product statements on the stack accounts for
    one occurrence in each field, so a second one is the client's."""
    ours = [each for frame in _product_frames() for each in _literals(frame)]
    for node in _nodes(json.loads(line)):
        named = [(True, name) for name in node] if isinstance(node, dict) else []
        for is_key, text in (*named, (False, node)):
            if not isinstance(text, str) or text == record.name:
                continue
            text = _FRAME.sub("", text)
            for literal in (t for key, t in ours if key is is_key and value in t):
                text = text.replace(literal, "", 1)
            if value in text or json.dumps(value)[1:-1] in text:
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
            if _is_member(value) or not _holds(line, record, value):
                continue
            found = f"{where} logged the value sent as {value[:80]!r}"
            (_expected[-1] if _expected else _found).append(found)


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

    __call__._log_guard = True
    Starlette.__call__ = __call__
    logging.Logger.callHandlers = callHandlers
