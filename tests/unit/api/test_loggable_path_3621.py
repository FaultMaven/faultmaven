"""How a log line names a path and an id (#3621)."""

import re
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from faultmaven.api import route_enumeration
from faultmaven.api.loggable_path import loggable_path, route_template
from faultmaven.api.route_enumeration import iter_served_routes
from faultmaven.infrastructure.health.component_monitor import component_monitor
from faultmaven.main import app as main_app
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.utils.loggable_key import loggable_id, loggable_ref
from faultmaven.utils.runbook_id import authored_item_id

pytestmark = [pytest.mark.unit, pytest.mark.security]

CASE = "case_0a1b2c3d4e5f"
UUID = "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11"


def _scope(app, path, method="GET", **more):
    return {"type": "http", "app": app, "method": method, "path": path, **more}


def _operations(app):
    return [
        (served.path, method)
        for served in iter_served_routes(app)
        for method in served.methods
    ]


async def test_every_served_route_reads_as_the_route_that_serves_it(monkeypatch):
    routed = []

    async def handle(self, scope, receive, send):
        routed.append(scope["route"].path)

    monkeypatch.setattr(APIRoute, "handle", handle)
    operations = _operations(main_app)
    assert len(operations) > 100
    for template, method in operations:
        path = re.sub(r"{\w+}", CASE, template)
        scope = _scope(main_app, path, method, headers=[], query_string=b"")
        before = route_template(scope)
        await main_app.router(scope, None, None)
        assert before == routed.pop(), (method, path)
        assert loggable_path(scope) == re.sub(
            r"{(\w+)}",
            lambda p: CASE if p[1].endswith("_id") else f"{{{p[1]}, 17 characters}}",
            before,
        )


@pytest.mark.parametrize(
    "method, path, shown",
    [
        ("POST", "/api/v1/cases/search", "/api/v1/cases/search"),
        ("GET", "/api/v1/cases/search", "/api/v1/cases/{case_id, 6 characters}"),
        ("POST", "/api/v1/cases/search//", "/api/v1/cases/search"),
        ("GET", f"/api/v1/cases/{CASE}\n", "/api/v1/cases/{case_id, 18 characters}"),
        ("GET", "/docs", "/docs"),
        ("GET", "/api/v1", "/api/v1"),
        ("GET", "/api/v1/ann/x", "/api/v1/<unmatched, 2 segments, 5 characters>"),
        (
            "DELETE",
            "/api/v1/auth/users/admin/users",
            "/api/v1/auth/users/<unmatched, 2 segments, 11 characters>",
        ),
        ("GET", "ann", "<unmatched, 1 segments, 3 characters>"),
    ],
)
def test_a_path(method, path, shown):
    assert loggable_path(_scope(main_app, path, method)) == shown


def test_the_root_path_is_not_part_of_the_route():
    path = f"/prefix/api/v1/cases/{CASE}"
    shown = f"/api/v1/cases/{CASE}"
    assert loggable_path(_scope(main_app, path, root_path="/prefix")) == shown
    # As a mount leaves the scope once it has served the request.
    mounted = _scope(main_app, path, root_path=path, app_root_path="/prefix")
    assert loggable_path(mounted) == shown


def test_the_answer_follows_the_request_and_the_apps_routes():
    app = FastAPI()
    scope = _scope(app, "/items/ann")
    assert loggable_path(scope) == "/<unmatched, 2 segments, 9 characters>"
    app.add_api_route("/items/{name}", lambda: None, methods=["GET"])
    app.add_api_route("/items/ann", lambda: None, methods=["PUT"])
    fresh = _scope(app, "/items/ann")
    assert loggable_path(fresh) == "/items/{name, 3 characters}"
    fresh["method"] = "PUT"
    assert loggable_path(fresh) == "/items/ann"
    fresh["path"] = "/items/bob"
    assert loggable_path(fresh) == "/items/{name, 3 characters}"


def test_naming_a_path_does_not_need_the_routes_dependencies(monkeypatch):
    """A log line may not fail a request where ``iter_served_routes`` refuses."""
    served = APIRoute("/items/{name}", lambda name: None)
    context = SimpleNamespace(
        route=served, path=served.path, methods=served.methods, include_in_schema=True
    )
    monkeypatch.setattr(
        route_enumeration, "iter_route_contexts", lambda routes: [context]
    )
    app = FastAPI()
    with pytest.raises(RuntimeError):
        _operations(app)
    assert loggable_path(_scope(app, "/items/ann")) == "/items/{name, 3 characters}"


def test_an_id_keeps_its_text_only_in_a_shape_we_mint():
    minted = Case.model_fields["case_id"].default_factory()
    for ours in (minted, authored_item_id(), UUID):
        assert loggable_id(ours) == ours
    for text in ("ann", "ann_deadbeefcafe", UUID.upper(), f"{CASE}0", f"{CASE}\n"):
        assert loggable_id(text) == f"<unrecognized id, {len(text)} characters>"
    assert loggable_id({"ann": 1}) == "<dict in place of an id>"
    # A reference accepts what it did: an evidence or a file id, and no other.
    assert loggable_ref("ev_0a1b2c3d4e5f") == "ev_0a1b2c3d4e5f"
    for text in (CASE, UUID, "ev_0a1b2c3d4e5f6a7b"):
        assert loggable_ref(text) == (
            f"<unrecognized reference, {len(text)} characters>"
        )


async def test_an_unregistered_components_name_is_not_logged(caplog):
    await component_monitor.check_component_health("ann.marker")
    assert "a name of 10 characters" in caplog.text
    assert "ann.marker" not in caplog.text
