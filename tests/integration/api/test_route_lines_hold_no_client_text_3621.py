"""No record of a request holds text its client sent, swept over the served
routes (#3621, #3635).

Every operation the app serves, OAuth and the contract probe included, is sent
one valid request, then the same request with :data:`MARKER` in one place: each
path parameter, query parameter, header the code read and text of the body its
published schema declares, an undeclared query name and an undeclared body key.
Nothing here names them: a field added to a model is swept because the app
publishes it. A header counts as read when the valid request looked it up.

Each is sent with the stores answering, with the database unreachable and with
Redis unreachable, over one row in every table, its free text the marker too.
While a store is down the headers are marked in one request. A POST with the
marker in its body is sent twice, for the lines of a resumed session, and one
with a marked ``Idempotency-Key`` three times: a replay, then a reused key.

A line these states do not reach is a test's own to drive, under
``tests/log_guard.py``.
"""

import io
import json
import logging
import re
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import fields
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from faultmaven.api.middleware.auth import get_current_user
from faultmaven.api.middleware.contract_probe import ContractProbeMiddleware
from faultmaven.api.v1.auth_dependencies import (
    get_current_user_optional,
    require_authentication,
)
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.settings import reset_settings
from faultmaven.exceptions import LLMException
from faultmaven.infrastructure import embedding_guard, index_slot, query_embedder
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.logging.config import build_log_formatter
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.models.api_models import QueryIntent
from faultmaven.modules.auth.api.rate_limiting import reset_rate_limiter
from faultmaven.modules.auth.contracts import (
    AuthenticatedUser,
    DevUser,
    OAuthAuthorizationDTO,
)
from tests import log_guard
from tests.conftest import _RealAppBoot, data_paths_under
from tests.integration._app_rebuild import rebuild_app_under
from tests.integration.api.test_one_correlation_id_per_request_2278 import _at_debug
from tests.unit.api.test_loggable_path_3621 import _operations

pytestmark = [pytest.mark.integration, pytest.mark.security]

#: Four characters no id, number or word of ours holds, repeated: a slice of the
#: marker, a slug of it and its JSON all hold the unit, whatever their case.
UNIT = "qz7x"
MARKER = UNIT * 4
ADDRESS = f"{MARKER}@example.com"
OURS = "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11"
ROLES = ["user", "admin", "platform_admin"]
ACCOUNT = {
    "user_id": str(uuid.uuid5(uuid.NAMESPACE_OID, "3621")),
    "email": "op@example.com",
    "roles": ROLES,
}
NOW = datetime.now(timezone.utc)
OPERATOR = DevUser(**ACCOUNT, username="op", display_name="op", created_at=NOW)
CLAIMED = AuthenticatedUser(
    **ACCOUNT, enterprise_id=STANDALONE_ENTERPRISE_ID, permissions=[]
)


def _optional(request: Request):
    return OPERATOR if request.headers.get("authorization") == CREDENTIAL else None


OPERATORS = {
    require_authentication: lambda: OPERATOR,
    get_current_user: lambda: CLAIMED,
    get_current_user_optional: _optional,
}
ENVIRONMENT = {"SKIP_SERVICE_CHECKS": "false", "OAUTH_ENABLED": "true"}
with patch("faultmaven.bootstrap.middleware._is_test_environment", lambda: False):
    # As deployed: the contract probe and the request ids are mounted.
    app = rebuild_app_under(ENVIRONMENT)

REDIRECT = f"https://{'a' * 32}.chromiumapp.org/"
#: A value each of these fields accepts, where its schema does not say one.
VALID = {
    "client_id": "faultmaven-copilot",
    "redirect_uri": REDIRECT,
    "response_type": "code",
    "code_challenge_method": "S256",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "code_verifier": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
    "email": "ann@example.com",
    "pasted_content": "error: disk full",
    "intent_type": "hypothesis_action",
    "role": "member",
    "scope": "personal",
    "username": "operator",
    "action": "retire",
}
#: A form field that holds a JSON document, and the model it is read as.
DOCUMENTS = {"intent_data": QueryIntent}
TEXT = {"type": "string"}
CHANGES = {"title": TEXT, "category": TEXT, "document_type": TEXT}
IDS = {"type": "array", "items": TEXT}
#: What the code reads from a body whose published schema names no field.
OPEN = {
    "/api/v1/cases/{case_id}/title": {"hint": TEXT},
    "/api/v1/knowledge/documents/bulk-delete": {"document_ids": IDS},
    "/api/v1/knowledge/documents/bulk-update": {
        "document_ids": IDS,
        "updates": {"type": "object", "properties": CHANGES, "required": ["title"]},
    },
    "/api/v1/knowledge/documents/{document_id}": CHANGES,
    "/api/v1/sessions/search": {"query": TEXT, "status": TEXT},
}
#: A path parameter or field that names a row by another name than its key's.
NAMED = {
    "document_id": "knowledge_items",
    "job_id": "conversion_jobs",
    "conversion_id": "conversion_jobs",
    "draft_id": "conversion_drafts",
}


#: The prefix of an id of these tables; any other table's is a bare UUID.
PREFIXES = {
    "cases": "case",
    "causal_edges": "ce",
    "causal_nodes": "cn",
    "evidence": "ev",
    "evidence_needs": "eneed",
    "hypotheses": "hyp",
    "solutions": "sol",
    "uploaded_files": "file",
}
#: A text column that holds a JSON document.
JSON_TEXT = {
    *("disposition_eligibility", "problem_verification", "working_conclusion"),
    *("root_cause_conclusion", "escalation_state", "implementation_steps"),
    *("commands", "risks", "investigation_strategy", "motivating_hypothesis_ids"),
}
CONFIRMED = {
    "proposed_problem_statement": MARKER,
    "problem_statement_confirmed": True,
    "problem_statement_confirmed_at": NOW.isoformat(),
}
#: A time as the case store writes one, with its zone.
AWARE = sa.literal(NOW.isoformat(), sa.String)
#: What a constraint, or the row's reader, asks of a column that its type and a
#: closed set do not say.
ROWS = {
    "case_actions": {
        "from_state": "inquiry",
        "to_state": "investigating",
        "transitioned_at": AWARE,
    },
    "causal_nodes": {"category": "code", "refutation_reason": None},
    "hypotheses": {
        "category": "code",
        "generation_mode": "systematic",
        "retirement_reason": None,
        "refutation_reason": None,
    },
    "conversion_drafts": {"status": "draft", "source_type": "document"},
    "conversion_jobs": {
        "status": "completed",
        "scope": "personal",
        "source_type": "document",
    },
    "evidence_needs": {"superseded_reason": None},
    "kb_request_receipts": {"conversion_id": None},
    "sso_personal_enterprises": {"retirement_state": None},
    "cases": {
        **{"state": "investigating", "source": "api", "closure_reason": None},
        "inquiry": json.dumps(CONFIRMED),
        **dict.fromkeys(("created_at", "updated_at", "last_activity_at"), AWARE),
    },
    "knowledge_items": {"scope": "personal"},
    "users": {"username": "operator"},
    "solutions": {"solution_type": "restart"},
}
#: An edge joins two nodes, and every table holds one row.
UNSEEDED = {"causal_edges"}
APPEND_ONLY = "SELECT tbl_name FROM sqlite_master WHERE sql LIKE '%BEFORE DELETE%'"
UNDECLARED = "<undeclared>"
#: Ids minted for each request.
LIVE = {}
ANONYMOUS = {}
CREDENTIAL = "Bearer op"
SIGNED = {"authorization": CREDENTIAL}
#: The least a column of this type takes, where not 1.
LEAST = {datetime: NOW + timedelta(days=1), date: NOW.date()}
#: The published models, and those a form field's document is read as.
SCHEMAS = {}


# --- the rows -----------------------------------------------------------------


def _key(table):
    """The id of the one row of ``table``."""
    if table == "enterprises":
        return STANDALONE_ENTERPRISE_ID
    if table == "users":
        return ACCOUNT["user_id"]
    minted = uuid.uuid5(uuid.NAMESPACE_OID, table)
    prefix = PREFIXES.get(table)
    return f"{prefix}_{minted.hex[:12]}" if prefix else str(minted)


def _row(table):
    """One row of ``table``: the marker in each text column nothing closes."""
    closed = {}
    for check in table.constraints:
        if isinstance(check, sa.CheckConstraint):
            for name, first in re.findall(r"(\w+) IN \('(\w+)'", str(check.sqltext)):
                closed.setdefault(name, first)
    row = {}
    for column in table.columns:
        name, kind = column.name, column.type
        default = column.server_default
        if name in ROWS.get(table.name, {}):
            value = ROWS[table.name][name]
        elif column.foreign_keys:
            value = _key(next(iter(column.foreign_keys)).column.table.name)
        elif name in closed:
            value = closed[name]
        elif column.primary_key and isinstance(kind, sa.String):
            value = _key(table.name)
        elif name.endswith(("_id", "_by")) and isinstance(kind, sa.String):
            value = OURS
        elif isinstance(kind, sa.JSON):
            value = None if column.nullable else {}
        elif isinstance(kind, sa.String):
            document = default is not None and str(default.arg)[:1] in ("[", "{")
            if document or name in JSON_TEXT:
                continue
            value = ADDRESS if name == "email" else MARKER[: kind.length]
        elif column.nullable or default is not None:
            continue
        else:
            value = LEAST.get(kind.python_type, 1)
        row[name] = value
    return row


async def _seed():
    """One row in every table, and nothing else."""
    async with get_db_session() as session:
        await session.execute(sa.text("PRAGMA defer_foreign_keys = ON"))
        kept = set((await session.execute(sa.text(APPEND_ONLY))).scalars())
        for table in reversed(Base.metadata.sorted_tables):
            if table.name not in kept:
                await session.execute(table.delete())
        for table in Base.metadata.sorted_tables:
            insert = table.insert().values(_row(table))
            if table.name in kept:  # append-only: the first row stands
                insert = insert.prefix_with("OR IGNORE")
            if table.name not in UNSEEDED:
                await session.execute(insert)
        await session.commit()


# --- the requests -------------------------------------------------------------


def _resolved(schema):
    while "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        schema = SCHEMAS[name]
    options = [o for o in schema.get("anyOf", ()) if o.get("type") != "null"]
    return _resolved(options[0]) if options else schema


def _document_schema(name):
    schema = DOCUMENTS[name].model_json_schema()
    SCHEMAS.update(schema.get("$defs", {}))
    return schema


def _named(name):
    """The id of the seeded row, or the live session, that ``name`` means."""
    if name in LIVE:
        return LIVE[name]
    for table in Base.metadata.sorted_tables:
        if NAMED.get(name) == table.name or name in table.primary_key.columns:
            return _key(table.name)
    return _key("users")


def _value(name, schema, at=None, text=None):
    """A value ``schema`` accepts, with ``text`` at the place ``at`` in it."""
    if at == ():
        return ADDRESS if "email" in schema.get("format", "") else text
    if name in DOCUMENTS:
        return json.dumps(_value("", _document_schema(name), at, text))
    schema = _resolved(schema)
    kind, declared = schema.get("type"), schema.get("properties", {})
    if kind == "object" or declared:
        required = schema.get("required", ())
        value = {
            key: _value(key, field)
            for key, field in declared.items()
            if key in {*required, *VALID, *LIVE, *DOCUMENTS} or key.endswith("_id")
        }
        if at and at[0] == UNDECLARED:
            value[text] = []
        elif at:
            value[at[0]] = _value(at[0], declared.get(at[0], {}), at[1:], text)
        return value
    if kind == "array":
        return [_value(name, schema["items"], at and at[1:], text)]
    if name in VALID or name in LIVE:
        return LIVE.get(name) or VALID[name]
    for key in ("const", "default"):
        if schema.get(key) is not None:
            return schema[key]
    if "enum" in schema:
        return schema["enum"][0]
    if kind == "string":
        if name.endswith(("_id", "_ids")):
            return _named(name.removesuffix("s"))
        if "date" in schema.get("format", ""):
            return NOW.isoformat()
        return "x" * schema.get("minLength", 1)
    return {"boolean": False, "integer": schema.get("minimum", 1)}.get(kind, 1)


def _places(name, schema, at=()):
    """Where a client may write text in a value of ``schema``."""
    if name in DOCUMENTS:
        yield at
        schema = _document_schema(name)
    schema = _resolved(schema)
    kind, declared = schema.get("type"), schema.get("properties", {})
    if len(at) > 6:
        return
    if kind == "object" or declared:
        yield (*at, UNDECLARED)
        for key, field in (declared or {"free": {}}).items():
            yield from _places(key, field, (*at, key))
    elif kind == "array":
        yield from _places("", schema["items"], (*at, 0))
    elif kind in ("string", None):
        yield at


class _Operation:
    """One served operation, and the requests the sweep sends it."""

    def __init__(self, app, path, method):
        self.path, self.method = path, method
        SCHEMAS.update(app.openapi()["components"]["schemas"])
        served = app.openapi()["paths"].get(path, {}).get(method.lower(), {})
        self.public = not served.get("security")
        self.parameters = served.get("parameters", [])
        content = served.get("requestBody", {}).get("content", {})
        self.media = next(iter(sorted(content)), None)
        self.body = content[self.media]["schema"] if self.media else {}
        if named := OPEN.get(path) if self.media else None:
            self.body = {"properties": named, "required": list(named)}

    def variants(self):
        """The body as it is, and with each value of a field of it that takes one
        of two; and without a credential, where the operation asks for none."""
        if self.public:
            yield ANONYMOUS
        fields = _resolved(self.body).get("properties", {}) if self.body else {}
        for name, field in fields.items():
            field = _resolved(field)
            flag = [False, True] if field.get("type") == "boolean" else []
            values = field.get("enum", flag)
            for value in values if len(values) == 2 else ():
                yield {name: value}
        yield {}

    def places(self):
        for parameter in self.parameters:
            if parameter["in"] != "header":
                yield parameter["in"], (parameter["name"],)
        yield "query", (UNDECLARED,)
        if self.body:
            for at in _places("", self.body):
                yield "body", at

    def request(self, where=None, at=(), variant=None):
        """The arguments of a valid request with the marker at ``at``."""
        query, placed = {}, {}
        for parameter in self.parameters:
            name, schema = parameter["name"], parameter["schema"]
            value = MARKER if (where, at) == (parameter["in"], (name,)) else None
            if parameter["in"] == "path":
                placed[name] = value or _value(name, schema)
            elif parameter["in"] == "query" and (value or parameter["required"]):
                query[name] = value or _value(name, schema)
        if (where, at) == ("query", (UNDECLARED,)):
            query[MARKER] = "1"
        sent = {} if variant is ANONYMOUS else {"authorization": CREDENTIAL}
        if where == "header":
            sent.update(dict.fromkeys(at, MARKER))
            if "authorization" in at:
                sent["authorization"] = f"Bearer {MARKER}"
        url = re.sub(r"{(\w+)}", lambda p: str(placed.get(p[1], MARKER)), self.path)
        request = {"url": url, "params": query, "headers": sent}
        if self.body:
            body = _value("", self.body, at if where == "body" else None, MARKER)
            if isinstance(body, dict) and at[:1] != tuple(variant or ()):
                body.update(variant or {})
            if self.media != "multipart/form-data":
                return {**request, "json": body}
            fields = _resolved(self.body)["properties"]
            request["files"] = [
                (name, (f"{value}.md", b"# Disk full\n\nerror: disk full\n"))
                for name in list(body)
                if "contentMediaType" in str(fields.get(name))
                for value in (
                    [body.pop(name)] if type(body[name]) is str else body.pop(name)
                )
            ] or None
            request["data"] = {k: v for k, v in body.items() if v is not None}
        return request


# --- the sweep ----------------------------------------------------------------


class _Written(logging.Handler):
    """Each record as the root handler writes it, traceback included, and where
    it was logged. The test client logs the URL it calls; it is not the app."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.setFormatter(build_log_formatter("json", False, io.StringIO()))
        self.lines = []

    def emit(self, record):
        if not record.name.startswith("httpx"):
            self.lines.append((log_guard.caller(), self.format(record)))


@contextmanager
def _written():
    """Every line written inside, at ``DEBUG``."""
    written = _Written()
    logging.getLogger().addHandler(written)
    try:
        with _at_debug():
            yield written.lines
    finally:
        logging.getLogger().removeHandler(written)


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


@contextmanager
def _headers_read(names):
    """Adds each request header the code looks up to ``names``."""
    real = Headers.__getitem__, Headers.__contains__

    def looked_up(lookup):
        def noted(self, name):
            if type(self) is Headers:
                names.add(name.lower())
            return lookup(self, name)

        return noted

    with (
        patch.object(Headers, "__getitem__", looked_up(real[0])),
        patch.object(Headers, "__contains__", looked_up(real[1])),
    ):
        yield


@pytest.fixture(scope="module")
def booted(tmp_path_factory):
    """The app over stores of its own: the seeded rows reach no other file."""
    boot = _RealAppBoot(lambda: app)
    stores = data_paths_under(str(tmp_path_factory.mktemp("sweep")))
    with pytest.MonkeyPatch.context() as environment:
        for name, value in {**ENVIRONMENT, **stores}.items():
            environment.setenv(name, value)
        reset_settings()
        try:
            yield boot
        finally:
            boot.release()
    reset_settings()


@pytest.fixture
def send(booted, monkeypatch):
    """Sends one request; returns its answer and every line the app wrote."""
    client = booted.client()
    monkeypatch.setattr(client._transport, "raise_server_exceptions", False)
    for identity, answer in OPERATORS.items():
        monkeypatch.setitem(app.dependency_overrides, identity, answer)
    vector = [1.0] + [0.0] * 1023
    monkeypatch.setattr(
        index_slot, "encode_in_worker", lambda _, texts, __: [vector for _ in texts]
    )
    counted = AsyncMock(return_value=(1, 1))
    monkeypatch.setattr(embedding_guard, "count_index_tokens", counted)
    monkeypatch.setattr(query_embedder, "embed", _no_model)
    monkeypatch.setattr(LLMRouter, "route", _no_model)
    call = client.portal.call

    async def start():
        session, _ = await app.state.session_service.create_session(ACCOUNT["user_id"])
        LIVE["session_id"] = session.session_id

    async def mint():
        """A code, and the token pair another code was exchanged for."""
        oauth = app.state.oauth_service
        asked = OAuthAuthorizationDTO(
            **{f.name: VALID.get(f.name, "x") for f in fields(OAuthAuthorizationDTO)}
        )
        code, spent = [
            await oauth.create_authorization_code(ACCOUNT["user_id"], asked)
            for _ in range(2)
        ]
        pair = await oauth.exchange_code_for_token(
            spent, VALID["code_verifier"], REDIRECT, VALID["client_id"]
        )
        LIVE.update(
            code=code, refresh_token=pair.refresh_token, token=pair.access_token
        )

    def fresh(path):
        """The stores as every request to ``path`` meets them, no limit spent."""
        reset_rate_limiter()
        call(app.state.redis_client.flushall)
        if request.wrote:
            call(_seed)
            request.wrote = False
        call(start)
        if "/oauth/" in path:
            call(mint)
        for layer in _layers(app):
            if isinstance(layer, ContractProbeMiddleware):
                layer._failure_cache.clear()

    def request(sent, unreachable=None):
        client.cookies.clear()
        with _written() as lines, _unreachable(unreachable):
            answer = client.request(**sent)
        if sent["method"] != "GET" and answer.status_code < 300:
            request.wrote = True
        return answer, lines

    request.fresh, request.wrote = fresh, True
    yield request
    booted.restore_state()


async def _no_model(*_args, **_kwargs):
    raise LLMException("no model in a test")


def _layers(app):
    layer = app.middleware_stack
    while layer is not None:
        yield layer
        layer = getattr(layer, "app", None)


def _swept(send, operation, unreachable):
    """Every line of ``operation``'s that held the marker, and its answers."""
    held, answers, read = set(), {}, set()

    def sweep(where, at, variant):
        send.fresh(operation.path)
        sent = {"method": operation.method, **operation.request(where, at, variant)}
        answer, lines = send(sent, unreachable)
        if where is None:
            answers[str(variant)] = (answer.status_code, answer.text)
        keyed = where == "header" and "idempotency-key" in at
        if operation.method == "POST" and answer.status_code < 300:
            if keyed or (where == "body" and unreachable is None):
                lines += send(sent, unreachable)[1]
            if keyed:
                lines += send({**sent, "json": {"another": "body"}}, unreachable)[1]
        held.update(
            (logged, where, at) for logged, line in lines if UNIT in line.lower()
        )

    # Such a field chooses which of the route's lines are written while the stores
    # answer; while one is down the request fails before them.
    variants = list(operation.variants()) if unreachable is None else [{}]
    with _headers_read(read):
        for variant in variants:
            sweep(None, (), variant)
    for where, at in operation.places():
        for variant in variants if where == "body" else variants[-1:]:
            if at[:1] != tuple(variant):
                sweep(where, at, variant)
    alone = sorted(read)
    if unreachable is not None:  # one request, but for a length that refuses it
        alone = [name for name in alone if name == "content-length"]
        sweep("header", tuple(sorted(read.difference(alone))), {})
    for header in alone:
        sweep("header", (header,), {})
    return held, answers


#: Its valid request fails while the stores answer: no model answers here, the
#: credential is no token of ours, a grant's row is never rewritten, and the
#: provider registry is not built.
FAILS = {
    "/api/v1/cases/{case_id}/turns",
    "/api/v1/auth/logout",
    "/api/v1/admin/grants/{grant_id}/revoke",
    "/api/v1/admin/debug/llm-routing",
}


@pytest.mark.parametrize("unreachable", [None, "database", "redis"])
@pytest.mark.parametrize("path, method", sorted(_operations(app)))
def test_no_line_holds_what_a_client_sent(send, path, method, unreachable):
    held, answers = _swept(send, _Operation(app, path, method), unreachable)

    # Not vacuous: the route's own code ran, and only the store named is down.
    for variant, (status, text) in answers.items():
        assert status not in (405, 429), text
        if variant != str(ANONYMOUS):
            assert "Authentication required" not in text
        if unreachable is None and path not in FAILS:
            assert status < 500, text
    assert held == set()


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
    ],
)
def test_the_sweep_reaches_the_routes_own_lines(send, path, method, unreachable, said):
    """The positive control: the same request with an id of ours shows it."""
    send.fresh(path)
    request = {"url": re.sub(r"{\w+}", OURS, path), "headers": SIGNED}
    _, lines = send({"method": method, **request}, unreachable)

    assert any(f"{said}{OURS}" in line for _, line in lines), lines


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
