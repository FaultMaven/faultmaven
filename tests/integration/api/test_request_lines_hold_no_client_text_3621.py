"""No record of a request holds text its client wrote in the path, or where a
request, session or case id belongs (#3621).

Driven through the real app with the deployed middleware stack, at DEBUG, each
record rendered as the root handler renders it. :data:`MARKER` stands for a
person's name. The app also serves three routes of this module's own, added after
it was built, to answer a 200, a 2xx with a violation of the contract and an
unhandled 500 with nothing behind them.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from faultmaven.api.middleware import body_size, performance
from faultmaven.modules.auth.api import auth as auth_routes
from tests.integration.api.test_one_correlation_id_per_request_2278 import (
    _at_debug,
    _log_lines,
)
from tests.integration.api.test_unhandled_500_names_the_requests_id_2294 import (
    _app_with_routes,
)

pytestmark = [pytest.mark.integration, pytest.mark.security]

logger = logging.getLogger(__name__)

MARKER = "ann.marker"
N = len(MARKER)
CASE = "case_0a1b2c3d4e5f"
FILE = "file_0a1b2c3d4e5f"
SESSION = "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11"
OURS = "/api/v1/cases/{case_id}/marked/{item_id}"


@pytest.fixture(scope="module")
def app():
    app = _app_with_routes(skip_service_checks=False, request_ids=True)
    layers = {entry.cls.__name__ for entry in app.user_middleware}
    assert {"ContractProbeMiddleware", "RequestIdMiddleware"} <= layers, layers

    @app.api_route(OURS, methods=["GET", "POST"])
    async def answered(case_id: str, item_id: str):
        logger.info("serving 3621")
        return {"ok": True}

    @app.put(OURS)
    async def fault(case_id: str, item_id: str):
        raise RuntimeError("fault 3621")

    app.dependency_overrides[auth_routes.require_platform_admin] = lambda: MagicMock()
    app.dependency_overrides[auth_routes.get_operator_user_scope] = lambda: MagicMock()
    return app


@pytest.fixture
def metrics(monkeypatch):
    """What the request gave the metrics, the APM and the alerts."""
    recorded = MagicMock()
    for name in ("metrics_collector", "apm_integration", "alert_manager"):
        monkeypatch.setattr(performance, name, getattr(recorded, name))
    return recorded


@pytest.fixture
def call(app, metrics, monkeypatch):
    """Sends one request; returns its answer and every record of the app's."""
    store = MagicMock(get_user_by_username=AsyncMock(return_value=None))
    monkeypatch.setattr(auth_routes, "get_user_store", AsyncMock(return_value=store))
    client = TestClient(app, raise_server_exceptions=False)

    def send(method, path, **request):
        with _log_lines() as lines, _at_debug():
            response = client.request(method, path, **request)
        # The test client logs the URL it calls; it is not the app.
        return response, [
            line for line in lines if not str(line.get("logger")).startswith("httpx")
        ]

    return send


def _line(lines, start):
    """The one line that starts so; the request's own end line, not
    ``RequestIdMiddleware``'s."""
    found = [
        line
        for line in lines
        if str(line["event"]).startswith(start)
        and line["logger"] != "faultmaven.api.middleware.request_id"
    ]
    assert len(found) == 1, (start, [line["event"] for line in lines])
    return found[0]


def _holds_no_marker(lines, metrics):
    assert lines, "nothing was logged"
    for line in lines:
        assert MARKER not in json.dumps(line, default=str), line
    assert MARKER not in str(metrics.mock_calls)


SHOWN = f"/api/v1/cases/{{case_id, {N} characters}}/marked/{{item_id, {N} characters}}"
MARKED = f"/api/v1/cases/{MARKER}/marked/{MARKER}"


@pytest.mark.parametrize(
    "method, path, status, shown",
    [
        (
            "DELETE",
            f"/api/v1/auth/users/{MARKER}",
            404,
            f"/api/v1/auth/users/{{username, {N} characters}}",
        ),
        (
            "GET",
            f"/health/components/{MARKER}",
            200,
            f"/health/components/{{component_name, {N} characters}}",
        ),
        (
            "GET",
            f"/api/v1/cases/{CASE}/uploaded-files/{MARKER}",
            401,
            f"/api/v1/cases/{CASE}/uploaded-files/{{file_id, {N} characters}}",
        ),
        (
            "GET",
            f"/api/v1/cases/{CASE}/{MARKER}/{MARKER}/",
            404,
            f"/api/v1/cases/<unmatched, 3 segments, {len(CASE) + 2 * N + 2} characters>",
        ),
        ("GET", f"{MARKED}?limit=1", 200, SHOWN),
        ("PUT", MARKED, 500, SHOWN),
    ],
)
def test_the_path(call, metrics, method, path, status, shown):
    response, lines = call(method, path)

    assert response.status_code == status, response.text
    end = "Request failed" if status == 500 else "Request completed"
    for start in ("Request started", end):
        assert _line(lines, start)["path"] == shown
        assert f"{method} {shown}" in _line(lines, start)["event"]
    _holds_no_marker(lines, metrics)
    if "limit=1" in path or status == 500:
        assert shown in _line(lines, "CONTRACT_VIOLATION")["event"]
    operation = metrics.apm_integration.record_operation.call_args.kwargs
    template = "unmatched" if "<unmatched" in shown else operation["tags"]["http.path"]
    assert operation["operation_name"] == f"{method} {template}"
    assert str(N) not in template


@pytest.mark.parametrize(
    "request_, session, case",
    [
        (
            {
                "headers": {
                    "X-Session-ID": MARKER,
                    "X-Case-ID": MARKER,
                    "X-Request-ID": MARKER,
                }
            },
            f"<unrecognized id, {N} characters>",
            f"<unrecognized id, {N} characters>",
        ),
        (
            {"params": {"session_id": MARKER, "investigation_id": MARKER}},
            f"<unrecognized id, {N} characters>",
            f"<unrecognized id, {N} characters>",
        ),
        (
            {"json": {"session_id": [MARKER], "case_id": MARKER}},
            "<list in place of an id>",
            f"<unrecognized id, {N} characters>",
        ),
    ],
    ids=["headers", "query", "body"],
)
def test_the_ids_a_request_claims(call, metrics, request_, session, case):
    response, lines = call("POST", f"/api/v1/cases/{CASE}/marked/{FILE}", **request_)

    assert response.status_code == 200, response.text
    _holds_no_marker(lines, metrics)
    completed = _line(lines, "Request completed")
    assert completed["claimed_session_id"] == session
    assert completed["claimed_case_id"] == case
    # The id answered is the id on the lines, minted where the caller's is not one.
    sent = response.headers["X-Request-ID"]
    assert sent != MARKER
    assert _line(lines, "serving 3621")["request_id"] == sent


def test_a_duplicate_and_a_refused_body(call, metrics, monkeypatch):
    request = {"headers": {"X-Session-ID": MARKER}, "content": b"duplicate 3621"}
    assert call("POST", MARKED, **request)[0].status_code == 200
    response, lines = call("POST", MARKED, **request)
    assert response.status_code == 409, response.text
    assert (
        f": {SHOWN}, claimed_session=<unrec"
        in _line(lines, "Duplicate request blocked")["event"]
    )
    _holds_no_marker(lines, metrics)

    limit = body_size.RequestBodySizeLimitMiddleware
    monkeypatch.setattr(limit, "_cap_bytes", staticmethod(lambda: 4))
    response, lines = call("POST", MARKED, **request)
    assert response.status_code == 413, response.text
    assert SHOWN in _line(lines, "Request body refused")["event"]
    _holds_no_marker(lines, metrics)


@pytest.mark.parametrize(
    "username", ["admin", "users", "ann_deadbeefcafe", SESSION, CASE]
)
def test_a_username_that_reads_as_our_text_or_as_an_id(call, username):
    response, lines = call("DELETE", f"/api/v1/auth/users/{username}")

    assert response.status_code == 404, response.text
    for start in ("Request started", "Request completed"):
        path = f"/api/v1/auth/users/{{username, {len(username)} characters}}"
        assert _line(lines, start)["path"] == path
    assert f"users/{username}" not in json.dumps(lines, default=str)


@pytest.mark.parametrize(
    "method, end", [("POST", "Request completed"), ("PUT", "Request failed")]
)
def test_our_own_ids_stay_on_the_lines(call, method, end):
    path = f"/api/v1/cases/{CASE}/marked/{FILE}"
    headers = {"X-Session-ID": SESSION, "X-Case-ID": CASE, "X-Request-ID": SESSION}

    response, lines = call(method, path, headers=headers)

    assert response.headers["X-Request-ID"] == SESSION
    for start in ("Request started", end):
        line = _line(lines, start)
        assert line["path"] == path
        assert line["claimed_session_id"] == SESSION
        assert line["claimed_case_id"] == CASE
