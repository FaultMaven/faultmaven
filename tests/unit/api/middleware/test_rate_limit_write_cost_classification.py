"""Every write route has a recorded cost, and the rate limiter charges it so.

An account's costly work — an LLM call, an embedding, the runbook check — has a
tighter allowance than its other writes. The middleware lists the costly routes
in ``COSTLY_ROUTES``, and a route that is not listed is metered as an ordinary
write. So a new route that spends LLM compute would get the roomier allowance by
saying nothing.

This module is where it has to say something. ``WRITE_ROUTE_COSTS`` holds every
write route on every mounted router, and a route missing from it fails the test
until someone records what it costs. It is an inventory rather than a
reachability probe, as the read half uses, because writes reach the LLM through
services held on ``app.state`` that no import or dependency name gives away.
"""

import importlib

import pytest

from faultmaven.api.middleware.rate_limiting import (
    COSTLY_ROUTES,
    READ_ONLY_METHODS,
    RequestCost,
    request_cost,
)
from tests.unit.api.middleware.test_rate_limit_read_cost_classification import (
    MOUNTS,
    _concrete,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

COSTLY = RequestCost.COSTLY
WRITE = RequestCost.WRITE

WRITE_ROUTE_COSTS = {
    ("POST", "/api/v1/admin/grants"): WRITE,
    ("POST", "/api/v1/admin/grants/{grant_id}/revoke"): WRITE,
    ("PUT", "/api/v1/admin/llm/config"): WRITE,
    ("POST", "/api/v1/admin/llm/config/test"): COSTLY,
    ("POST", "/api/v1/admin/users/{user_id}/activate"): WRITE,
    ("POST", "/api/v1/admin/users/{user_id}/deactivate"): WRITE,
    ("POST", "/api/v1/admin/users/{user_id}/roles"): WRITE,
    ("DELETE", "/api/v1/admin/users/{user_id}/roles/{role}"): WRITE,
    ("POST", "/api/v1/auth/dev-login"): WRITE,
    ("POST", "/api/v1/auth/dev-register"): WRITE,
    ("POST", "/api/v1/auth/login"): WRITE,
    ("POST", "/api/v1/auth/logout"): WRITE,
    ("POST", "/api/v1/auth/oauth/authorize"): WRITE,
    ("POST", "/api/v1/auth/oauth/revoke"): WRITE,
    ("POST", "/api/v1/auth/oauth/token"): WRITE,
    ("POST", "/api/v1/auth/refresh"): WRITE,
    ("POST", "/api/v1/auth/register"): WRITE,
    ("POST", "/api/v1/auth/sso/exchange"): WRITE,
    ("POST", "/api/v1/auth/users/{user_id}/revoke-tokens"): WRITE,
    ("DELETE", "/api/v1/auth/users/{username}"): WRITE,
    ("PUT", "/api/v1/auth/me/preferences"): WRITE,
    ("POST", "/api/v1/cases"): WRITE,
    ("POST", "/api/v1/cases/search"): WRITE,
    ("POST", "/api/v1/cases/sessions/{session_id}/resume/{case_id}"): WRITE,
    ("DELETE", "/api/v1/cases/{case_id}"): WRITE,
    ("PUT", "/api/v1/cases/{case_id}"): WRITE,
    ("POST", "/api/v1/cases/{case_id}/close"): WRITE,
    ("PUT", "/api/v1/cases/{case_id}/driver"): WRITE,
    ("PUT", "/api/v1/cases/{case_id}/runbook-use"): WRITE,
    ("PATCH", "/api/v1/cases/{case_id}/evidence/{evidence_id}/classification"): WRITE,
    ("POST", "/api/v1/cases/{case_id}/reports"): WRITE,
    ("POST", "/api/v1/cases/{case_id}/team-shares"): WRITE,
    ("DELETE", "/api/v1/cases/{case_id}/team-shares/{team_id}"): WRITE,
    ("POST", "/api/v1/cases/{case_id}/title"): COSTLY,
    ("POST", "/api/v1/cases/{case_id}/turns"): COSTLY,
    ("DELETE", "/api/v1/invitations/{invitation_id}"): WRITE,
    ("POST", "/api/v1/invitations/{invitation_id}/accept"): WRITE,
    (
        "DELETE",
        "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}",
    ): WRITE,
    ("PUT", "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}"): COSTLY,
    (
        "POST",
        "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}/verify",
    ): COSTLY,
    ("POST", "/api/v1/knowledge/convert"): COSTLY,
    ("POST", "/api/v1/knowledge/documents"): COSTLY,
    ("POST", "/api/v1/knowledge/documents/bulk-delete"): WRITE,
    ("POST", "/api/v1/knowledge/documents/bulk-update"): WRITE,
    ("POST", "/api/v1/knowledge/documents/search"): WRITE,
    ("DELETE", "/api/v1/knowledge/documents/{document_id}"): WRITE,
    ("PUT", "/api/v1/knowledge/documents/{document_id}"): COSTLY,
    ("POST", "/api/v1/knowledge/drafts/verify-batch"): COSTLY,
    ("POST", "/api/v1/knowledge/runbooks/create"): COSTLY,
    ("POST", "/api/v1/knowledge/scan"): COSTLY,
    ("POST", "/api/v1/knowledge/search"): COSTLY,
    ("POST", "/api/v1/reports/generate"): WRITE,
    ("DELETE", "/api/v1/reports/{report_id}"): WRITE,
    ("PUT", "/api/v1/reports/{report_id}"): WRITE,
    ("POST", "/api/v1/reports/{report_id}/link-case"): WRITE,
    ("POST", "/api/v1/sessions"): WRITE,
    ("POST", "/api/v1/sessions/search"): WRITE,
    ("DELETE", "/api/v1/sessions/{session_id}"): WRITE,
    ("PUT", "/api/v1/sessions/{session_id}"): WRITE,
    ("POST", "/api/v1/sessions/{session_id}/archive"): WRITE,
    ("POST", "/api/v1/sessions/{session_id}/heartbeat"): WRITE,
    ("POST", "/api/v1/teams"): WRITE,
    ("POST", "/api/v1/teams/{team_id}/invitations"): WRITE,
    ("DELETE", "/api/v1/teams/{team_id}/invitations/{invitation_id}"): WRITE,
    ("DELETE", "/api/v1/teams/{team_id}/members/me"): WRITE,
}


def _write_routes():
    return {
        (method, prefix + route.path)
        for prefix, module_name in MOUNTS
        for route in importlib.import_module(module_name).router.routes
        for method in (getattr(route, "methods", None) or set()) - READ_ONLY_METHODS
    }


def test_every_write_route_has_a_recorded_cost():
    live = _write_routes()

    unrecorded = live - set(WRITE_ROUTE_COSTS)
    assert not unrecorded, (
        "these write routes have no recorded cost. If one calls an LLM, embeds "
        "text or runs the runbook check, add it to COSTLY_ROUTES in the "
        f"middleware and record it COSTLY here; otherwise WRITE: {sorted(unrecorded)}"
    )
    departed = set(WRITE_ROUTE_COSTS) - live
    assert not departed, f"no router serves these any more: {sorted(departed)}"


@pytest.mark.parametrize("route", sorted(WRITE_ROUTE_COSTS), ids=" ".join)
@pytest.mark.parametrize("ending", ["", "/", "//"])
def test_the_middleware_charges_the_recorded_cost(route, ending):
    """With a trailing slash too: the app drops it and serves the same route."""
    method, path = route
    assert request_cost(method, _concrete(path) + ending) is WRITE_ROUTE_COSTS[route]


@pytest.mark.parametrize("method, pattern", COSTLY_ROUTES, ids=str)
def test_every_costly_write_is_a_live_route(method, pattern):
    """A pattern that matches nothing meters its route as an ordinary write."""
    if method in READ_ONLY_METHODS:
        pytest.skip("reads are covered by the read half")
    assert any(
        method == live_method and pattern.match(_concrete(path))
        for live_method, path in _write_routes()
    ), f"{method} {pattern.pattern} matches no registered route"


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/cases/x/turns/extra",
        "/prefix/api/v1/cases/x/turns",
        "/api/v1/cases/x/y/turns",
        "/api/v1/knowledge/documents/bulk-update",
    ],
)
def test_a_neighbouring_path_is_an_ordinary_write(path):
    assert request_cost("POST", path) is RequestCost.WRITE
