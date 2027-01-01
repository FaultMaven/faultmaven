"""A case marked as being deleted (#3566) or archived (#3576), through every
route that names one.

The routes come from the served application, so a new write route that does not
refuse a marked case fails here, and so does a new read that answers an archived
one, until it is listed in ``_OPEN_WHEN_ARCHIVED``. They are driven in the world of
``test_case_route_refusal_labels_2806`` (the real routers, handlers and
``CaseService`` over the in-memory repository), as the case's creator, who also
drives it; ``test_deletion_mark_triggers.py`` holds the databases' refusals.
"""

import json
from datetime import datetime, timedelta, timezone
from enum import Enum
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from faultmaven.api.exception_handlers import (
    get_exception_handlers,
    http_exception_handler,
)
from faultmaven.api.middleware.route_policy import policy_for
from faultmaven.api.route_enumeration import iter_served_routes
from faultmaven.api.v1.dependencies import get_evidence_reclassifier
from faultmaven.config.idempotency_key import IDEMPOTENCY_KEY_REUSE
from faultmaven.config.settings import get_settings
from faultmaven.exceptions import (
    CASE_ARCHIVED,
    CASE_DELETE_IN_PROGRESS,
    CaseArchivedError,
    CaseBeingDeletedError,
    ServiceException,
)
from faultmaven.modules.agent.domain.services.investigation_service.reclassification import (
    EvidenceReclassifier,
)
from faultmaven.modules.case.contracts import (
    CaseReport,
    CaseState,
    ReportStatus,
    ReportType,
    TurnReceipt,
)
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION
from faultmaven.modules.report.api import routes as report_routes
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.deletion_records import RecordsInMemory
from tests.integration.api.test_debug_causal_graph_access import (  # noqa: F401
    app as debug_app,
)
from tests.integration.modules.case.case_roundtrip_guard import roundtrip_fixtures
from tests.unit.modules.case.api.test_case_route_refusal_labels_2806 import (  # noqa: F401
    _tenant,
    world,
)
from tests.unit.modules.case.test_case_driver_1898 import (
    CASE_ID,
    CREATOR,
    ENTERPRISE,
    _case,
)

pytestmark = [pytest.mark.integration]

#: What a write route needs to get past its own validation.
_BODIES = {
    "PUT /cases/{case_id}": {"title": "Renamed"},
    "PUT /cases/{case_id}/driver": {"driver_id": CREATOR},
    "PUT /cases/{case_id}/runbook-use": {
        "use_runbooks": False,
        "use_builtin_runbooks": True,
    },
    "POST /cases/{case_id}/reports": {"report_types": ["closure_summary"]},
    "POST /cases/{case_id}/team-shares": {"team_id": "t1"},
    "PATCH /cases/{case_id}/evidence/{evidence_id}/classification": {
        "data_type": "logs_and_errors"
    },
    "POST /reports/generate": {"report_types": ["closure_summary"]},
    "PUT /reports/{report_id}": {"title": "Closure of the case, renamed"},
}
_IDS = {"case_id": CASE_ID, "team_id": "t1", "report_id": "r1"}

_DELETE = ("DELETE", "/cases/{case_id}")
_UNSHARE = ("DELETE", "/cases/{case_id}/team-shares/{team_id}")
_DETAIL = ("GET", "/cases/{case_id}")
_CANDIDATES = ("GET", "/cases/{case_id}/driver-candidates")
_RECORD = ("GET", "/cases/{case_id}/record")
#: What still answers an archived case. Each was decided: a route is added here
#: only when it returns none of the case's content and writes nothing to it, or
#: is one of the two writes the design keeps.
_OPEN_WHEN_ARCHIVED = {
    _DELETE,
    _UNSHARE,
    _DETAIL,  # without its content
    _CANDIDATES,  # names of accounts
    _RECORD,  # what an archived case is read by: test_case_record_3576
    # A runbook draft made from the case: the design leaves drafts alone. Not
    # served by this file's application.
    ("GET", "/knowledge/conversions/by-case/{case_id}"),
}
#: In every content field of ``_full_case``, and not in the case's title.
_MARKER = "Zanzibar"


def _routes_naming_a_case(app, *, debug: bool = False) -> list[tuple[str, str]]:
    return sorted(
        (method, route.path.removeprefix("/api/v1"))
        for route in iter_served_routes(app)
        for method in route.methods
        if "{case_id}" in route.path
        or "{report_id}" in route.path
        or any(p.name == "case_id" for p in route.dependant.query_params)
        if "/admin/" not in route.path and (debug or "/debug/" not in route.path)
    )


def _with_marker(value, name=""):
    """``value`` with the marker in each free text of it, at any depth. A key
    (an id, a role, a time) is left as it is."""
    key = name.endswith(("id", "_at", "_by", "_ref")) or name == "role"
    if isinstance(value, BaseModel):
        texts = (str, str | None)
        fields = type(value).model_fields
        for field, info in fields.items():
            held = getattr(value, field)
            if held is None and info.annotation in texts:
                held = ""  # an unset text is filled too
            if not isinstance(held, str) or info.annotation in texts:
                object.__setattr__(value, field, _with_marker(held, field))
        return value
    if isinstance(value, dict):
        return {k: _with_marker(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_with_marker(v, name) for v in value]
    if isinstance(value, str) and not isinstance(value, Enum) and not key:
        return f"{value} {_MARKER}"
    return value


def _full_case():
    """A resolved case with a row of every kind and the marker in its content."""
    case = roundtrip_fixtures(ENTERPRISE, "org_1", CREATOR, CREATOR)[0]
    ended = case.created_at + timedelta(hours=1)
    case = case.model_copy(
        update={
            "case_id": CASE_ID,
            "driver_id": None,
            "state": CaseState.RESOLVED,
            "resolved_at": ended,
            "closed_at": ended,
        }
    )
    title = case.title
    case = _with_marker(case)
    case.title = title
    return case


@pytest.fixture
async def marked(world, monkeypatch):  # noqa: F811
    """The world with its case driven by its creator, holding one report.
    ``mark()`` marks it; ``call(method, path)`` asks as the creator."""
    monkeypatch.setattr(get_settings().preprocessing, "reclassify_enabled", True)
    repository = world.repository
    case = await _case(repository)
    case.driver_id = None
    repository._store_report(
        CaseReport(
            report_id="r1",
            case_id=CASE_ID,
            report_type=ReportType.CLOSURE_SUMMARY,
            title="Closure of the case",
            content="x" * 200,
            format="markdown",
            generation_status=ReportStatus.COMPLETED,
            generated_at="2026-01-01T00:00:00Z",
            generation_time_ms=1,
        )
    )
    world.app.include_router(report_routes.router, prefix="/api/v1")
    overrides = world.app.dependency_overrides
    overrides[report_routes.get_case_service] = lambda: world.service
    overrides[report_routes.get_report_generation_service] = lambda: None
    overrides[get_evidence_reclassifier] = lambda: EvidenceReclassifier(
        repository, None, None
    )

    async def ask(method, path, headers=None):
        url = path + "?case_id={case_id}" if path == "/reports/generate" else path
        for name in ("case_id", "session_id", "evidence_id", "report_id", "file_id"):
            url = url.replace(f"{{{name}}}", world.ids.get(name, "x1"))
        url = url.replace("{team_id}", "t1")
        body = _BODIES.get(f"{method} {path}")
        return await world.call(method, url, body, as_user=CREATOR, headers=headers)

    def mark():
        case.deleting_since = datetime.now(timezone.utc)

    world.service.deletion_records = RecordsInMemory()
    world.ask, world.mark, world.ids = ask, mark, dict(_IDS)
    return world


@pytest.fixture
async def full(debug_app, marked):  # noqa: F811 - the rebuild resets settings, so first
    """``marked``, holding ``_full_case`` and serving the debug causal graph.
    ``archive()`` archives the case."""
    repository = marked.repository
    case = repository._cases[CASE_ID] = _full_case()
    report = await repository.get_report("r1")
    report.title, report.content = f"Report {_MARKER}", _MARKER * 30
    marked.ids |= {
        "evidence_id": case.evidence[0].evidence_id,
        "file_id": case.uploaded_files[0].file_id,
    }
    graph = next(  # served by the application itself, not by a router of it
        r.endpoint for r in debug_app.router.routes if r.name == "debug_causal_graph"
    )
    marked.app.add_api_route("/api/v1/debug/cases/{case_id}/causal-graph", graph)
    marked.app.state.case_service = marked.service

    def archive():
        case.archived_at = datetime(2026, 4, 1, tzinfo=timezone.utc)

    marked.case, marked.archive = case, archive
    marked.routes = _routes_naming_a_case(debug_app, debug=True)
    return marked


def _refusal(answer):
    return answer.status_code, answer.headers.get("x-error-code")


async def test_an_archived_case_takes_no_write_and_shows_no_content(
    full, debug_app  # noqa: F811
):
    routes = set(full.routes)
    assert _OPEN_WHEN_ARCHIVED <= routes
    assert ("GET", "/debug/cases/{case_id}/causal-graph") in routes
    before = {r: await full.ask(*r) for r in routes if r[0] == "GET"}
    # The control: these answers do hold the content that must not be shown.
    silent = {r[1] for r, a in before.items() if _MARKER not in a.text}
    assert silent == {
        "/cases/{case_id}/analytics",  # numbers
        "/cases/{case_id}/report-recommendations",  # searches the runbooks
        _CANDIDATES[1],
        _RECORD[1],  # there is none yet
        "/knowledge/conversions/by-case/{case_id}",
    }

    full.archive()
    stored = full.case.model_dump_json()

    answers = {r: await full.ask(*r) for r in sorted(routes - _OPEN_WHEN_ARCHIVED)}
    assert {r: _refusal(a) for r, a in answers.items()} == {
        r: (409, CASE_ARCHIVED) for r in answers
    }
    assert [r for r, a in answers.items() if _MARKER in a.text] == []
    assert full.case.model_dump_json() == stored
    assert (await full.repository.get_report("r1")).title == f"Report {_MARKER}"
    paths = debug_app.openapi()["paths"]
    for method, path in answers:
        path = path if "/debug/" in path else f"/api/v1{path}"
        conflict = paths[path][method.lower()]["responses"]["409"]
        codes = conflict["headers"]["x-error-code"]["schema"]["enum"]
        assert CASE_ARCHIVED in codes, (method, path)

    detail = await full.ask(*_DETAIL)
    assert detail.json() == before[_DETAIL].json() | {
        "description": ARCHIVED_DESCRIPTION,
        "evidence_count": 0,
        "hypothesis_count": 0,
        "solution_count": 0,
        "escalated": False,
        "archive": {"archived_at": "2026-04-01T00:00:00Z"},
    }
    assert before[_DETAIL].json()["archive"] is None
    assert before[_DETAIL].json()["escalated"] is True
    assert _MARKER not in detail.text
    assert (await full.ask(*_CANDIDATES)).json() == before[_CANDIDATES].json()
    assert (await full.ask(*_UNSHARE)).status_code == 204
    assert (await full.ask(*_DELETE)).status_code == 204


async def test_a_write_to_a_case_with_both_marks_is_refused_for_the_delete(full):
    full.archive()
    full.case.deleting_since = datetime.now(timezone.utc)

    for route in sorted(set(full.routes) - {_DELETE}):
        if route[0] != "GET":
            assert _refusal(await full.ask(*route)) == (409, CASE_DELETE_IN_PROGRESS)
    ui = await full.ask("GET", "/cases/{case_id}/ui")
    assert _refusal(ui) == (409, CASE_ARCHIVED)
    detail = (await full.ask(*_DETAIL)).json()
    assert detail["deleting"] and detail["archive"]


async def test_a_used_key_is_not_replayed_on_an_archived_case(full):
    """The receipt's step is reached before the mark (it refuses this turn as
    another one), and is not after: a stored answer is content."""
    receipt = TurnReceipt(
        case_id=CASE_ID,
        author_id=CREATOR,
        idempotency_key="key-3576",
        request_fingerprint="another turn's",
        turn_number=1,
        response={},
        created_at=datetime.now(timezone.utc),
    )
    full.repository._receipts[ENTERPRISE, CASE_ID, CREATOR, "key-3576"] = receipt

    async def turn():
        transport = httpx.ASGITransport(app=full.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post(
                f"/api/v1/cases/{CASE_ID}/turns",
                data={"query": "what was it?"},
                headers={"Idempotency-Key": "key-3576"},
            )

    await full.ask(*_DETAIL)  # as the case's creator
    assert _refusal(await turn()) == (409, IDEMPOTENCY_KEY_REUSE)
    full.archive()
    assert _refusal(await turn()) == (409, CASE_ARCHIVED)


async def test_every_write_route_refuses_a_marked_case_and_every_read_answers(marked):
    from faultmaven.main import app

    routes = _routes_naming_a_case(app)
    reads = [r for r in routes if r[0] == "GET"]
    writes = [r for r in routes if r[0] != "GET"]
    writes.remove(_DELETE)
    assert len(writes) >= 14 and len(reads) >= 14, routes
    before = {route: await marked.ask(*route) for route in reads}

    marked.mark()

    refused = {route: await marked.ask(*route) for route in writes}
    assert {
        route: (answer.status_code, answer.headers.get("x-error-code"))
        for route, answer in refused.items()
    } == {route: (409, CASE_DELETE_IN_PROGRESS) for route in writes}
    for route in reads:
        now = await marked.ask(*route)
        assert (now.status_code, now.headers.get("x-error-code")) == (
            before[route].status_code,
            before[route].headers.get("x-error-code"),
        ), route
        if route == ("GET", "/cases/{case_id}"):
            assert now.json() == before[route].json() | {"deleting": True}
        elif now.status_code == 200:
            assert now.content == before[route].content, route
    assert (await marked.ask(*_DELETE)).status_code == 204


@pytest.mark.parametrize("error", [CaseBeingDeletedError, CaseArchivedError])
@pytest.mark.parametrize("refused_at", [1, 2])
@pytest.mark.parametrize(
    "path", ["/reports/generate?case_id={id}", "/cases/{id}/reports"]
)
async def test_a_report_the_database_refuses_is_the_409_whichever_type_met_it(
    marked, monkeypatch, path, refused_at, error
):
    """The mark lands while the reports are generated: ``add_report`` of the
    first or of the second type is refused, behind the store's own error."""
    repository, case_id = marked.repository, "case_00000000c105"
    await _case(repository, case_id=case_id, state=CaseState.CLOSED)
    service = ReportGenerationService(case_repository=repository)
    marked.app.dependency_overrides[report_routes.get_report_generation_service] = (
        lambda: service
    )
    marked.app.state.report_generation_service = service
    marked.app.add_exception_handler(HTTPException, http_exception_handler)  # as main
    stored, add_report = [], repository.add_report

    async def refuse(report):
        if len(stored) + 1 == refused_at:
            raise RuntimeError("the store failed") from error()
        stored.append(await add_report(report))

    monkeypatch.setattr(repository, "add_report", refuse)
    body = {"report_types": ["closure_summary", "closure_summary"]}

    answer = await marked.call("POST", path, body, as_user=CREATOR, case_id=case_id)

    assert _refusal(answer) == (409, error().error_code), answer.text
    assert len(stored) == refused_at - 1


def test_a_declared_409_lists_the_codes_the_middleware_answers_with():
    """``DeduplicationMiddleware`` answers any write, and
    ``IdempotencyMiddleware`` any POST, except on a route declared
    ``never_replayed`` (which is never deduplicated either)."""
    from faultmaven.main import app

    policy = policy_for(SimpleNamespace(scope={"app": app}))
    checked = {}
    for path, operations in app.openapi()["paths"].items():
        for method, operation in operations.items():
            conflict = operation["responses"].get("409", {})
            headers = conflict.get("headers", {})
            codes = headers.get("x-error-code", {}).get("schema", {}).get("enum", [])
            # By its text too: a 409 that says so without a list must have one.
            published = json.dumps(conflict)
            if not (
                CASE_DELETE_IN_PROGRESS in published or "being deleted" in published
            ) or (method == "post" and policy.templated(path).never_replayed):
                continue
            expected = {"DUPLICATE_REQUEST"}
            if method == "post":
                expected |= {"IDEMPOTENCY_KEY_REUSE", "IDEMPOTENCY_REQUEST_IN_PROGRESS"}
            assert expected <= set(codes), (method, path)
            assert all(code in conflict["description"] for code in codes), path
            assert "Retry-After" in headers, (method, path)
            checked.setdefault(method, []).append((path, conflict["description"]))

    assert set(checked) == {"post", "put", "patch", "delete"}
    ((_, reclassify),) = (c for c in checked["patch"] if "/classification" in c[0])
    assert "Without an `x-error-code`" in reclassify


@pytest.mark.parametrize("error", [CaseBeingDeletedError, CaseArchivedError])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("answered", ["itself", "its own 500"])
async def test_a_refusal_behind_any_route_is_the_409(
    client_for, wrapped, answered, error
):
    """The mark can land after the write's own check; the database, or the save
    of an archived case, then refuses the write under a service and a route that
    answer an unexpected failure."""

    async def write():
        try:
            try:
                raise error()
            except error as refused:
                if wrapped:
                    raise ServiceException("Turn processing failed") from refused
                raise
        except Exception:
            if answered == "itself":
                raise
            raise HTTPException(status_code=500, detail="Failed to write")

    answer = await client_for(write).post("/write")

    assert answer.status_code == 409, answer.text
    assert answer.headers["x-error-code"] == error().error_code


@pytest.fixture
async def client_for():
    clients = []

    def build(endpoint):
        app = FastAPI()
        for exc_type, handler in get_exception_handlers().items():
            app.add_exception_handler(exc_type, handler)
        app.add_exception_handler(HTTPException, http_exception_handler)
        app.post("/write")(endpoint)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        clients.append(httpx.AsyncClient(transport=transport, base_url="http://test"))
        return clients[-1]

    yield build
    for client in clients:
        await client.aclose()
