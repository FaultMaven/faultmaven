"""A case marked as being deleted, through every route that names one (#3566).

The routes come from the served application, so a new write route that does not
refuse a marked case fails here. They are driven in the world of
``test_case_route_refusal_labels_2806`` (the real routers, handlers and
``CaseService`` over the in-memory repository), as the case's creator, who also
drives it; ``test_deletion_mark_triggers.py`` holds the databases' refusals.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from faultmaven.api.exception_handlers import (
    get_exception_handlers,
    http_exception_handler,
)
from faultmaven.api.middleware.route_policy import policy_for
from faultmaven.api.route_enumeration import iter_served_routes
from faultmaven.api.v1.dependencies import get_evidence_reclassifier
from faultmaven.config.settings import get_settings
from faultmaven.exceptions import (
    CASE_DELETE_IN_PROGRESS,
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
)
from faultmaven.modules.report.api import routes as report_routes
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.deletion_records import RecordsInMemory
from tests.unit.modules.case.api.test_case_route_refusal_labels_2806 import (  # noqa: F401
    _tenant,
    world,
)
from tests.unit.modules.case.test_case_driver_1898 import CASE_ID, CREATOR, _case

pytestmark = [pytest.mark.integration]

#: What a write route needs to get past its own validation.
_BODIES = {
    "PUT /cases/{case_id}": {"title": "Renamed"},
    "PUT /cases/{case_id}/driver": {"driver_id": CREATOR},
    "POST /cases/{case_id}/reports": {"report_types": ["closure_summary"]},
    "POST /cases/{case_id}/team-shares": {"team_id": "t1"},
    "PATCH /cases/{case_id}/evidence/{evidence_id}/classification": {
        "data_type": "logs_and_errors"
    },
    "POST /reports/generate": {"report_types": ["closure_summary"]},
    "PUT /reports/{report_id}": {"title": "Closure of the case, renamed"},
}
_IDS = {"case_id": CASE_ID, "team_id": "t1", "report_id": "r1"}


def _routes_naming_a_case(app) -> list[tuple[str, str]]:
    return sorted(
        (method, route.path.removeprefix("/api/v1"))
        for route in iter_served_routes(app)
        for method in route.methods
        if "{case_id}" in route.path
        or "{report_id}" in route.path
        or any(p.name == "case_id" for p in route.dependant.query_params)
        if "/admin/" not in route.path and "/debug/" not in route.path
    )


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

    async def ask(method, path):
        url = path + "?case_id={case_id}" if path == "/reports/generate" else path
        for name in ("case_id", "session_id", "evidence_id", "report_id", "file_id"):
            url = url.replace(f"{{{name}}}", _IDS.get(name, "x1"))
        url = url.replace("{team_id}", "t1")
        return await world.call(
            method, url, _BODIES.get(f"{method} {path}"), as_user=CREATOR
        )

    def mark():
        case.deleting_since = datetime.now(timezone.utc)

    world.service.deletion_records = RecordsInMemory()
    world.ask, world.mark = ask, mark
    return world


async def test_every_write_route_refuses_a_marked_case_and_every_read_answers(marked):
    from faultmaven.main import app

    routes = _routes_naming_a_case(app)
    reads = [r for r in routes if r[0] == "GET"]
    writes = [r for r in routes if r[0] != "GET"]
    delete = ("DELETE", "/cases/{case_id}")
    writes.remove(delete)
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
    assert (await marked.ask(*delete)).status_code == 204


@pytest.mark.parametrize("refused_at", [1, 2])
@pytest.mark.parametrize(
    "path", ["/reports/generate?case_id={id}", "/cases/{id}/reports"]
)
async def test_a_report_the_database_refuses_is_the_409_whichever_type_met_it(
    marked, monkeypatch, path, refused_at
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
            raise RuntimeError("the store failed") from CaseBeingDeletedError()
        stored.append(await add_report(report))

    monkeypatch.setattr(repository, "add_report", refuse)
    body = {"report_types": ["closure_summary", "closure_summary"]}

    answer = await marked.call("POST", path, body, as_user=CREATOR, case_id=case_id)

    assert (answer.status_code, answer.headers.get("x-error-code")) == (
        409,
        CASE_DELETE_IN_PROGRESS,
    ), answer.text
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


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("answered", ["itself", "its own 500"])
async def test_a_refusal_by_the_database_behind_any_route_is_the_409(
    client_for, wrapped, answered
):
    """The mark can land after the write's own check; the database then refuses
    the write under a service and a route that answer an unexpected failure."""

    async def write():
        try:
            try:
                raise CaseBeingDeletedError()
            except CaseBeingDeletedError as refused:
                if wrapped:
                    raise ServiceException("Turn processing failed") from refused
                raise
        except Exception:
            if answered == "itself":
                raise
            raise HTTPException(status_code=500, detail="Failed to write")

    answer = await client_for(write).post("/write")

    assert answer.status_code == 409, answer.text
    assert answer.headers["x-error-code"] == CASE_DELETE_IN_PROGRESS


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
