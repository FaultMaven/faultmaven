"""The request sweep: no record of a request holds text its client sent, over
the served routes (#3621, #3635). ``test_request_sweep_*`` run it, a file for
each state of the stores and three while they answer: CI gives a file to one
worker.

Every operation the app serves, OAuth and the contract probe included, is sent
one request that runs to its end (but for :data:`REFUSED`), then the same request
with :data:`MARKER` in one place: each path parameter, query parameter, header
the code read and text of the body its published schema declares, a file part's
media type, an undeclared query name and an undeclared body key.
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
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio
import sqlalchemy as sa
from anyio.from_thread import start_blocking_portal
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
from faultmaven.container import container
from faultmaven.container.providers import services
from faultmaven.infrastructure import embedding_guard, index_slot, query_embedder
from faultmaven.infrastructure.llm.providers.base import LLMResponse
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.logging.config import build_log_formatter
from faultmaven.infrastructure.persistence.database import (
    close_database,
    get_db_session,
)
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.infrastructure.redis_client import reset_fakeredis_client
from faultmaven.infrastructure.storage.factory import reset_storage_backend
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


#: The operations a file of their own sweeps while the stores answer.
KNOWLEDGE, CASES = "/api/v1/knowledge", "/api/v1/cases"


def operations(under="/", but=()):
    """Every served operation under a path, but those under another of ``but``."""
    return [
        (path, method)
        for path, method in sorted(_operations(app))
        if path.startswith(under) and not path.startswith(tuple(but))
    ]


def _optional(request: Request):
    return OPERATOR if request.headers.get("authorization") == CREDENTIAL else None


OPERATORS = {
    require_authentication: lambda: OPERATOR,
    get_current_user: lambda: CLAIMED,
    get_current_user_optional: _optional,
}
#: What the app is built under, whatever the job sets. It names a model provider, so
#: that a turn asks for the same with a preset and with none; nothing listens there,
#: and no call reaches it, since ``send`` answers for the model.
ENVIRONMENT = {
    "CHAT_PROVIDER": "local",
    "CHAT_MODEL": "none",
    "LOCAL_LLM_URL": "http://127.0.0.1:9",
    "LOCAL_LLM_TOOL_CALLING": "true",
    "SKIP_SERVICE_CHECKS": "false",
    "OAUTH_ENABLED": "true",
    "FAULTMAVEN_RECLASSIFY_ENABLED": "true",
}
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
#: What a file holds: a runbook every route that takes one accepts.
RUNBOOK = Path("resources/knowledge/pack/runbooks/global/database/redis-oom.md")
RUNBOOK = (Path(__file__).parents[3] / RUNBOOK).read_text()
#: What a conversion takes: a document that is no runbook yet.
SOURCE = "# Disk full\n\n" + "error: disk full, so the service failed. " * 40
FAILURE = {
    **{"id": "disk-full", "title": "Disk full", "severity": "high"},
    **{"domain": "database", "service": "redis", "symptom_class": ["resource"]},
    **{"symptoms_summary": "Writes fail.", "resolution_summary": "Free the disk."},
}
#: The model's reply to a turn, and to a document it is to convert.
REPLY = {
    "agent_response": "The disk is full.",
    **{"is_actionable": True, "confidence": 1.0, "reason": "It names a cause."},
    "failure_modes": [FAILURE],
    "source_assessment": {
        "content_type": "runbook",
        **{"actionability_rating": "high", "missing_information": []},
    },
}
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
    "/api/v1/sessions/{session_id}": {"metadata": {"type": "object"}},
    "/api/v1/cases/{case_id}/evidence/{evidence_id}/classification": {
        "data_type": TEXT
    },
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
    *("dev_roles", "settings"),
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
    "evidence": {
        "category": "symptom_evidence",
        "source_type": "logs",
        "processing_mode": "direct",
    },
    "kb_request_receipts": {"conversion_id": None},
    "operator_access_grants": {"revoked_by": None},
    "team_invitations": {"revoked_by": None},
    "team_members": {"team_role": "admin"},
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
#: An account beside the operator's own, for what no one may do to themselves.
COLLEAGUE = {
    "user_id": str(uuid.uuid5(uuid.NAMESPACE_OID, "colleague")),
    "username": "colleague",
    "email": "colleague@example.com",
    "sso_provider_id": None,
}
SETTLED = {"cases": {"state": "resolved", "resolved_at": AWARE, "closed_at": AWARE}}
_USER = "/api/v1/admin/users/{user_id}"
#: What an operation asks of its request, and of the rows, to run to its end,
#: where the published schema and :data:`VALID` do not say.
ASKS = {
    f"POST {_USER}/activate": (
        {"user_id": COLLEAGUE["user_id"]},
        {"colleague": {"is_active": False}},
    ),
    f"POST {_USER}/deactivate": ({"user_id": COLLEAGUE["user_id"]}, {}),
    f"POST {_USER}/roles": ({"user_id": COLLEAGUE["user_id"], "role": "admin"}, {}),
    f"DELETE {_USER}/roles/{{role}}": (
        {"user_id": COLLEAGUE["user_id"], "role": "admin"},
        {"colleague": {"dev_roles": json.dumps(["admin"])}},
    ),
    "DELETE /api/v1/auth/users/{username}": ({"username": "colleague"}, {}),
    "POST /api/v1/auth/dev-register": ({"username": "newcomer"}, {}),
    "POST /api/v1/auth/register": ({"username": "newcomer"}, {}),
    "PUT /api/v1/cases/{case_id}": ({"title": "Disk full"}, {}),
    "PUT /api/v1/sessions/{session_id}": ({"metadata": {}}, {}),
    "PATCH /api/v1/cases/{case_id}/evidence/{evidence_id}/classification": (
        {"data_type": "logs_and_errors"},
        {},
    ),
    "GET /api/v1/cases/{case_id}/report-recommendations": ({}, SETTLED),
    "POST /api/v1/cases/{case_id}/reports": ({}, SETTLED),
    "POST /api/v1/reports/generate": ({}, SETTLED),
    "POST /api/v1/cases/{case_id}/title": (
        {},
        {"evidence": {"summary": "The disk is full. " * 20 + MARKER}},
    ),
    "POST /api/v1/teams/{team_id}/invitations": (
        {},
        {"enterprises": {"domain": "example.com"}},
    ),
    "POST /api/v1/admin/llm/config/test": ({"provider": "openai"}, {}),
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


#: The one share: the case, with the team.
ROWS["resource_shares"] = {
    "resource_id": _key("cases"),
    "scope_id": _key("teams"),
}


def _row(table, asked):
    """One row of ``table``: the marker in each text column nothing closes, and
    ``asked``, what an operation asks of it."""
    given = {**ROWS.get(table.name, {}), **asked}
    closed = {}
    for check in table.constraints:
        if isinstance(check, sa.CheckConstraint):
            for name, first in re.findall(r"(\w+) IN \('(\w+)'", str(check.sqltext)):
                closed.setdefault(name, first)
    row = {}
    for column in table.columns:
        name, kind = column.name, column.type
        default = column.server_default
        if name in given:
            value = given[name]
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


async def _seed(asked):
    """One row in every table, a colleague's account, and nothing else."""
    async with get_db_session() as session:
        await session.execute(sa.text("PRAGMA defer_foreign_keys = ON"))
        kept = set((await session.execute(sa.text(APPEND_ONLY))).scalars())
        for table in reversed(Base.metadata.sorted_tables):
            if table.name not in kept:
                await session.execute(table.delete())
        for table in Base.metadata.sorted_tables:
            row = _row(table, asked.get(table.name, {}))
            insert = table.insert().values(row)
            if table.name in kept:  # append-only: the first row stands
                insert = insert.prefix_with("OR IGNORE")
            if table.name not in UNSEEDED:
                await session.execute(insert)
            if table.name == "users":
                row.update({**COLLEAGUE, **asked.get("colleague", {})})
                await session.execute(table.insert().values(row))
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
        self.given, self.rows = ASKS.get(f"{method} {path}", ({}, {}))
        self.public = not served.get("security")
        self.parameters = served.get("parameters", [])
        content = served.get("requestBody", {}).get("content", {})
        self.media = next(iter(sorted(content)), None)
        self.body = content[self.media]["schema"] if self.media else {}
        if named := OPEN.get(path) if self.media else None:
            self.body = {"properties": named, "required": list(named)}
        self.fields = _resolved(self.body).get("properties", {})

    def variants(self):
        """The body as it is, and with each value of a field of it that takes one
        of two; and without a credential, where the operation asks for none."""
        if self.public:
            yield ANONYMOUS
        for name, field in self.fields.items():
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
        for name in self._file_fields():
            yield "part", (name,)

    def _file_fields(self):
        return [n for n, f in self.fields.items() if "contentMediaType" in str(f)]

    def request(self, where=None, at=(), variant=None):
        """The arguments of a valid request with the marker at ``at``."""
        query, placed = {}, {}
        for parameter in self.parameters:
            name, schema = parameter["name"], parameter["schema"]
            value = MARKER if (where, at) == (parameter["in"], (name,)) else None
            if parameter["in"] == "path":
                placed[name] = value or self.given.get(name) or _value(name, schema)
            elif parameter["in"] == "query" and (value or parameter["required"]):
                query[name] = value or _value(name, schema)
        if (where, at) == ("query", (UNDECLARED,)):
            query[MARKER] = "1"
        sent = {} if variant is ANONYMOUS else {"authorization": CREDENTIAL}
        if self.path == "/api/v1/auth/logout":  # it reads the token itself
            sent = {"authorization": f"Bearer {LIVE['token']}"}
        if where == "header":
            sent.update(dict.fromkeys(at, MARKER))
            if "authorization" in at:
                sent["authorization"] = f"Bearer {MARKER}"
        url = re.sub(r"{(\w+)}", lambda p: str(placed.get(p[1], MARKER)), self.path)
        request = {"url": url, "params": query, "headers": sent}
        if self.body:
            body = _value("", self.body, at if where == "body" else None, MARKER)
            for given in (self.given, variant or {}):
                body.update(
                    (name, value)
                    for name, value in given.items()
                    if name in self.fields and at[:1] != (name,)
                )
            if self.media != "multipart/form-data":
                return {**request, "json": body}
            content = SOURCE if self.path.endswith("/convert") else RUNBOOK
            kind = [f"{MARKER}/{MARKER}"] if where == "part" else []
            if kind:  # a field left out of the least valid body
                body.setdefault(at[0], "x")
            request["files"] = [
                (name, (f"{value}.md", content.encode(), *kind))
                for name in self._file_fields()
                if name in body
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


def _drop_stores():
    """Every store this process keeps once built, and its registry of the models'
    providers, so that the next app builds its own from its settings."""
    with start_blocking_portal() as portal:
        portal.call(container.release_every_hold)
        portal.call(close_database)
    reset_storage_backend()
    reset_fakeredis_client()
    reset_registry()
    reset_settings()


@pytest.fixture(scope="module")
def booted(tmp_path_factory):
    """The app over stores of its own: the seeded rows reach no other file."""
    boot = _RealAppBoot(lambda: app)
    stores = data_paths_under(str(tmp_path_factory.mktemp("sweep")))
    # What the row of an uploaded file names.
    evidence = Path(stores["EVIDENCE_STORAGE_ROOT"])
    evidence.mkdir()
    (evidence / MARKER).write_text("error: disk full\n")
    with pytest.MonkeyPatch.context() as environment:
        # Teams form by consent, as under several tenants, over SQLite.
        create_team_service = services.create_team_service
        environment.setattr(
            services,
            "create_team_service",
            lambda _, *stores: create_team_service(object(), *stores),
        )
        for name, value in {**ENVIRONMENT, **stores}.items():
            environment.setenv(name, value)
        _drop_stores()
        try:
            yield boot
        finally:
            boot.release()
            _drop_stores()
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
    monkeypatch.setattr(query_embedder, "embed", AsyncMock(return_value=vector))
    monkeypatch.setattr(LLMRouter, "route", _model)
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

    def fresh(path, rows={}):
        """The stores as every request to ``path`` meets them, no limit spent."""
        LIVE.clear()
        reset_rate_limiter()
        call(app.state.redis_client.flushall)
        if request.wrote:
            call(_seed, rows)
            request.wrote = False
        call(start)
        if "/oauth/" in path:
            call(mint)
        elif path in ("/api/v1/auth/refresh", "/api/v1/auth/logout"):
            login = {"username": ROWS["users"]["username"]}
            pair = client.post("/api/v1/auth/dev-login", json=login).json()
            LIVE.update(token=pair["access_token"], refresh_token=pair["refresh_token"])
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


async def _model(*_args, conversion_id=None, response_format=None, **_kwargs):
    """Stands for the model: a runbook where a conversion asks for text, and
    everywhere else the one document that answers each caller."""
    text = conversion_id and not response_format
    return LLMResponse(
        content=RUNBOOK if text else json.dumps(REPLY),
        **{"confidence": 1.0, "provider": "local", "model": "none"},
        **{"tokens_used": 2, "response_time_ms": 1},
    )


def _layers(app):
    layer = app.middleware_stack
    while layer is not None:
        yield layer
        layer = getattr(layer, "app", None)


#: Its request cannot run to its end here, and why.
REFUSED = {
    "PUT /api/v1/admin/llm/config": "a standalone deployment's configuration is"
    " read-only; only the cloud's is written",
    "GET /api/v1/cases/{case_id}/record": "nothing archives a case yet; the lines"
    " of a read that fails are in test_case_record_3576",
}


def _swept(send, operation, unreachable):
    """Every line of ``operation``'s that held the marker, and its answers."""
    held, answers, read = set(), {}, set()

    def sweep(where, at, variant):
        send.fresh(operation.path, operation.rows)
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


def sweep_operation(send, path, method, unreachable):
    """No line of the operation's holds the marker, wherever it was sent."""
    held, answers = _swept(send, _Operation(app, path, method), unreachable)

    # Not vacuous: the route's own code ran, and only the store named is down.
    for variant, (status, text) in answers.items():
        assert status not in (405, 429), text
        if variant != str(ANONYMOUS):
            assert "Authentication required" not in text
    if unreachable is None:
        done = any(status < 300 for status, _ in answers.values())
        assert done is not (f"{method} {path}" in REFUSED), answers
    assert held == set()
