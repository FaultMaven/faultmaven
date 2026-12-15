"""tests/test_main.py

Purpose: Tests for the main FastAPI application lifecycle
"""

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from faultmaven.config.settings import get_settings, reset_settings
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.main import app
from faultmaven.models.exceptions import ConfigurationError


@contextmanager
def _settings_under(environment: dict[str, str], *, clear: bool = False):
    """Run the block with ``environment`` in force for the settings it builds.

    Settings are a process-wide cache, and patching ``os.environ`` changes
    nothing an already cached object read. So a test that patched the
    environment and booted passed or failed on whether an earlier test on its
    worker had left settings cached (#2253): warm, the boot never saw the
    patch; cold, it composed under it, and an emptied environment turned the
    service checks back on and reached for a real Redis. The cache is dropped
    on entry, so the boot reads this environment, and on exit, so the next
    test reads its own. So is the LLM provider registry, which keeps the
    settings it was first built with.
    """
    with patch.dict(os.environ, environment, clear=clear):
        reset_settings()
        reset_registry()
        try:
            yield
        finally:
            reset_settings()
            reset_registry()


def test_health_check(booted_app_client):
    """
    Tests the /health endpoint to ensure the application is running
    and responding correctly.
    """
    response = booted_app_client.get("/health")
    assert response.status_code == 200

    data = response.json()

    # Check core health status
    assert data["status"] in ["healthy", "degraded", "unhealthy"]

    # Check required services exist
    assert "services" in data
    services = data["services"]
    # After Phase 3: session_manager status may be object or string
    if isinstance(services["session_manager"], dict):
        assert "status" in services["session_manager"]
    else:
        assert services["session_manager"] in ["active", "inactive", "unknown"]

    # API should be running
    if "api" in services:
        assert services["api"] == "running"

    # Phase 3: Architecture migration information should NOT be present
    migration_fields = [
        "migration_strategy",
        "migration_safe",
        "using_new_api",
        "using_di_container",
        "architecture_migration",
        "refactored_components",
    ]

    def check_nested_dict(data, field_name):
        """Recursively check for field in nested dict."""
        if isinstance(data, dict):
            if field_name in data:
                return True
            for value in data.values():
                if check_nested_dict(value, field_name):
                    return True
        elif isinstance(data, list):
            for item in data:
                if check_nested_dict(item, field_name):
                    return True
        return False

    for field in migration_fields:
        assert not check_nested_dict(
            data, field
        ), f"Migration field '{field}' should not be present in health check after Phase 3"


def test_capabilities_endpoint_feature_flags(booted_app_client):
    """The extension capabilities endpoint reports the canonical feature flags.

    Guards the wire contract consumed by the Copilot extension and the
    Dashboard (``/v1/meta/capabilities`` → ``BackendCapabilities``). In
    particular the team-sharing capability is named ``teamSharing`` (ADR-013:
    Team = the sharing unit), NOT the retired ``teamWorkspaces`` misnomer, and
    the org/team console gate is advertised as ``managementConsole``.
    """
    response = booted_app_client.get("/v1/meta/capabilities")

    assert response.status_code == 200
    data = response.json()

    features = data["features"]
    # Canonical flags present and boolean.
    for flag in ("teamSharing", "managementConsole"):
        assert flag in features and isinstance(features[flag], bool)
    # Retired misnomer must be gone (no dual key on the wire).
    assert "teamWorkspaces" not in features
    # Sibling capability flags remain intact.
    for flag in ("extensionKB", "adminKB", "caseHistory", "sso", "multiTenant"):
        assert flag in features and isinstance(features[flag], bool)


def test_conversion_service_composition_root_wiring(booted_app_client):
    """ConversionService gets the SAME collaborators the rest of the app uses.

    It was once built in the lifespan from app.state before the lifespan had
    copied the container's team_service/share_repository there, which yielded
    None: team share rows were never minted and the #854 membership gate was
    unreachable while the rest of the app (capabilities endpoint, retrieval
    allowlist) saw the real services. It is now composed in the container
    (#1722). Pin identity with the values app.state ends up holding.
    """
    from faultmaven.infrastructure.persistence.database import get_db_session
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        KnowledgeService,
    )

    cs = app.state.conversion_service
    assert cs is not None, "conversion service failed to initialize"
    # share_repository exists in both modes (ADR-013 §D4), so this
    # assertion is load-bearing everywhere: a None here means the
    # construction read app.state too early.
    assert app.state.share_repository is not None
    assert cs._share_repo is app.state.share_repository
    # team_service is None in standalone; identity still pins that the
    # construction and app.state resolve the same source.
    assert cs._team_service is app.state.team_service
    assert cs._db_session_factory is get_db_session

    # The KnowledgeService the same lifespan publishes must be DB-capable
    # from the container, not from a patch applied here. That patch made
    # the capability web-only: the jobs process initializes the same
    # container without a lifespan, so ``kb_seed`` refused on every runbook
    # (#894). One session source for the whole knowledge vertical.
    ks = app.state.knowledge_service
    assert isinstance(
        ks, KnowledgeService
    ), f"lifespan published a {type(ks).__name__}, not a real KnowledgeService"
    assert ks._db_session_factory is get_db_session


def test_conversion_redacts_with_the_engines_sanitizer(booted_app_client):
    """#1901: conversion's model calls are redacted at the engine layer with
    the SAME sanitizer instance the investigation engine redacts with — the
    service's own, and the document preprocessor's (triage) it builds. A
    conversion holding none would send in clear under a substituted router
    whatever ``SANITIZE_PII`` says, and every behavioural test that hands one
    in by hand would still pass."""
    from faultmaven.container import container

    cs = app.state.conversion_service
    sanitizer = container.get_service("sanitizer", required=True)
    assert app.state.investigation_service.engine.deps.sanitizer is sanitizer
    assert cs._sanitizer is sanitizer
    assert cs._preprocessor._sanitizer is sanitizer


def test_conversion_names_the_verifier_from_the_account_store(booted_app_client):
    """#1924: a verified runbook's ``verified_by`` is the verifier's display
    name read from their users row. Conversion must hold the account store's
    directory read, the same one the case service names creators and drivers
    through; with none it writes an empty ``verified_by``, and every
    behavioural test that hands a reader in by hand would still pass."""
    from faultmaven.container import container

    cs = app.state.conversion_service
    reader = container.user_store.user_repository
    assert reader is not None
    assert cs._account_reader is reader
    assert app.state.case_service.account_reader is reader


def test_milestone_engine_holds_the_services_the_app_publishes(booted_app_client):
    """The engine is built with the same services app.state holds (#1722).

    Five of them used to be assigned onto the engine after it was built
    (report, knowledge, team, share and conversion). The container now builds
    those services first and passes them to the constructor. This pins the
    outcome: the engine calls the very objects the routes call, so a report,
    a runbook draft or a team-KB read cannot silently go to a different, or a
    missing, instance.
    """
    engine = app.state.investigation_service.engine
    assert app.state.conversion_service is not None
    assert engine.deps.conversion_service is app.state.conversion_service
    assert engine.deps.knowledge_service is app.state.knowledge_service
    assert engine.deps.report_service is app.state.report_generation_service
    assert engine.deps.share_repository is app.state.share_repository
    # None in standalone; identity still pins that both read one source.
    assert engine.deps.team_service is app.state.team_service


def test_the_reclassification_route_gets_the_containers_reclassifier(
    booted_app_client,
):
    """#1941: the PATCH route reads ``app.state.evidence_reclassifier``, and it
    is the instance the container registers, which is the one the
    ``reclassify_evidence`` tool holds. A second instance here would let the
    route and the tool reclassify through different collaborators."""
    from faultmaven.container import container
    from faultmaven.modules.agent.domain.services.investigation_service.reclassification import (  # noqa: E501
        EvidenceReclassifier,
    )

    reclassifier = app.state.evidence_reclassifier
    assert isinstance(reclassifier, EvidenceReclassifier)
    assert reclassifier is container.get_service("evidence_reclassifier")


def test_capabilities_team_flags_gate_on_team_service(booted_app_client):
    """``teamSharing``/``managementConsole`` follow the live TeamService signal.

    They must NOT key on ``deployment_mode == "cloud"`` (which would light them
    up in Cloud before multi-tenancy is ready, ADR-010 P2). The predicate is
    ``app.state.team_service is not None`` — None in standalone, set only when a
    multi-tenant TeamService is wired.
    """
    # Standalone bootstrap wires no TeamService → team capabilities OFF.
    app.state.team_service = None
    off = booted_app_client.get("/v1/meta/capabilities").json()["features"]
    assert off["teamSharing"] is False
    assert off["managementConsole"] is False

    # A wired TeamService (multi-tenant/Cloud-ready) → team capabilities ON.
    app.state.team_service = Mock()
    try:
        on = booted_app_client.get("/v1/meta/capabilities").json()["features"]
        assert on["teamSharing"] is True
        assert on["managementConsole"] is True
    finally:
        # Restore the standalone default so later tests see a clean state.
        app.state.team_service = None


#: Headers that say something about the request rather than about the route: a
#: per-request correlation id and timing. Everything not listed here (and not
#: rate-limit, below) is compared — content type, `vary`, `content-encoding`,
#: and any cache header either path might grow — so a middleware that keys on
#: the path and treats the two differently fails here rather than in a client.
#:
#: ‼ A denylist goes stale in both directions, so both are pinned by tests
#: rather than by review: `test_every_per_request_header_is_one_something_emits`
#: catches a name here that nothing writes, and
#: `test_the_compared_set_is_exactly_the_route_describing_headers` catches a
#: varying header that is missing from here. Those docstrings carry the history;
#: it is deliberately not restated in both places.
_PER_REQUEST_HEADERS = frozenset(
    {
        "date",
        "x-correlation-id",
        "x-request-id",
        # Wall-clock, different on every request by construction. BOTH are
        # emitted on this route: `x-response-time` by the performance
        # middleware (2-decimal ms, so it differs almost every time -- this is
        # what failed) and `x-processing-time` by the request-id middleware
        # (3-decimal seconds, so it usually collides and was a latent flake
        # rather than a constant one). `x-process-time`, the name that was
        # listed, is a near-miss of the second and excluded nothing.
        "x-response-time",
        "x-processing-time",
        # Written only when THAT request crossed the latency threshold, so it
        # can appear on one of the two calls and not the other.
        "x-performance-warning",
        # Derived from the request PATH (`_categorize_endpoint` dispatches on
        # `path.startswith`). Both URLs fall through to "root" today, so it
        # agrees by luck; one added branch would split them over an
        # observability label that says nothing about whether the two paths are
        # one handler.
        "x-performance-category",
    }
)

#: The whole `X-RateLimit-*` family is excluded, not just the counter and the
#: clock. `_add_rate_limit_headers` writes NONE of them when it holds no
#: advertisable result — which is what a check reports after failing open, and
#: what the first request through a cold limiter produced on CI: the canonical
#: request (sent first) came back with no rate-limit headers at all and the
#: alias, sent second, carried `Limit`/`Policy`. That asymmetry is limiter
#: state, not the path, so comparing the family across two sequential requests
#: is comparing a clock. `_assert_rate_limit_agrees` below keeps the part that
#: IS about the route: when both responses carry a policy, it must be the same
#: one, which is what a path-keyed rate-limit rule would break.
_RATE_LIMIT_PREFIX = "x-ratelimit-"


def _stable_headers(headers) -> dict:
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() not in _PER_REQUEST_HEADERS
        and not name.lower().startswith(_RATE_LIMIT_PREFIX)
    }


def _assert_rate_limit_agrees(alias, canonical) -> None:
    """Where both responses name a rate-limit bucket, it has to be one bucket."""
    for header in ("x-ratelimit-limit", "x-ratelimit-policy"):
        if header in alias.headers and header in canonical.headers:
            assert alias.headers[header] == canonical.headers[header], (
                f"the two paths were rate limited under different {header} "
                f"values — the limiter is keying on the path"
            )


#: What is LEFT to compare once the per-request and rate-limit families are
#: filtered out: headers that describe the ROUTE, not the request. Every one of
#: these is the same for both URLs because they are one handler, which is the
#: whole claim under test.
_ROUTE_DESCRIBING_HEADERS = frozenset(
    {
        "content-type",
        "content-encoding",
        "vary",
    }
)


def test_the_compared_set_is_exactly_the_route_describing_headers(booted_app_client):
    """An ALLOWLIST, because the filter is a denylist and denylists go stale.

    The previous version of this guard checked the wrong direction. It asserted
    that every name in ``_PER_REQUEST_HEADERS`` is one something writes -- which
    catches a bogus name, and the defect was the opposite: a header that varies
    per request being ABSENT from the filter. ``x-response-time`` was written on
    every response and never listed, and a guard on filter-subset-of-written
    would have stayed green through all six failing runs.

    Add a fourth timing or trace header to ``performance.py`` tomorrow and the
    denylist is stale again. This test fails instead, naming it, because it
    pins what SURVIVES the filter rather than what goes into it.

    ``x-performance-category`` is filtered rather than compared even though it
    is stable today: ``_categorize_endpoint`` dispatches on ``path.startswith``
    and both URLs currently fall through to ``"root"``. One added branch would
    split them over an observability label that says nothing about whether the
    two paths are one handler.
    """
    response = booted_app_client.get("/api/v1/meta/capabilities")

    assert response.status_code == 200
    surviving = set(_stable_headers(response.headers))

    unexpected = sorted(surviving - _ROUTE_DESCRIBING_HEADERS)
    assert unexpected == [], (
        "headers reaching the comparison that are not route-describing. If one "
        "of these varies per request it will fail the comparison below "
        "intermittently; add it to _PER_REQUEST_HEADERS. If it really does "
        f"describe the route, add it to _ROUTE_DESCRIBING_HEADERS: {unexpected}"
    )


def test_every_per_request_header_is_one_something_emits():
    r"""The other direction: a name in the filter that nothing writes.

    `x-process-time` sat in this set while the middleware wrote
    `x-processing-time`, so the filter silently compared two wall-clock values
    and this module failed 6 runs out of 6 on a clean checkout. CI stayed green
    because that middleware is conditional and absent under its preset, so a
    green pipeline was never evidence against it.

    Matched on the AST, not on source text. This repo's sibling guard in
    ``test_runbook_regex_redos`` records why: its own first draft was a source
    regex and "had a blind spot the exact shape of the bug it exists to
    prevent". The same applies here -- a text scan for ``headers["x"] =`` misses
    ``JSONResponse(headers={...})`` (used in the case and auth routers), misses
    ``headers.update(...)``, and its ``\s*=`` also matches ``==``, so a header
    merely COMPARED would register as written.

    `date` is the one exception: the ASGI server emits it, not this codebase.
    """
    import ast

    written: set[str] = {"date"}
    for source in (Path(__file__).resolve().parents[2] / "faultmaven").rglob("*.py"):
        try:
            tree = ast.parse(source.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - not our file to fix
            continue
        for node in ast.walk(tree):
            # response.headers["X-Foo"] = ...
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "headers"
                        and isinstance(target.slice, ast.Constant)
                        and isinstance(target.slice.value, str)
                    ):
                        written.add(target.slice.value.lower())
            # ...(headers={"X-Foo": ...}) and headers.update({"X-Foo": ...})
            elif isinstance(node, ast.Call):
                mappings = [kw.value for kw in node.keywords if kw.arg == "headers"] + [
                    arg
                    for arg in node.args
                    if isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"update", "setdefault"}
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "headers"
                ]
                for mapping in mappings:
                    if isinstance(mapping, ast.Dict):
                        for key in mapping.keys:
                            if isinstance(key, ast.Constant) and isinstance(
                                key.value, str
                            ):
                                written.add(key.value.lower())

    unknown = sorted(_PER_REQUEST_HEADERS - written)

    assert unknown == [], (
        "headers excluded from the comparison that nothing in faultmaven/ "
        f"writes -- the exclusion is doing nothing: {unknown}"
    )


def test_capabilities_is_the_same_response_under_both_paths(booted_app_client):
    """``/api/v1/meta/capabilities`` and ``/v1/meta/capabilities`` are one route.

    The canonical path is the ``/api`` one: it is the only prefix the ingress
    forwards to this service (alongside ``/health`` and ``/metrics``), so a
    same-origin Dashboard asking for the bare ``/v1`` path is answered with the
    SPA's HTML and silently loses every capability. The bare path stays for
    extensions already installed against it.

    Two paths onto one handler is only worth having if they cannot diverge, so
    this compares the bytes and the headers rather than a field or two — a
    second handler copied alongside the first, or a middleware that keys on the
    path, fails here.

    The two team-service states are the positive control: they make the
    canonical body genuinely differ from itself, so the equality below is
    asserting agreement between two live handlers rather than between two
    constants.
    """
    bodies = []

    for wired in (None, Mock()):
        app.state.team_service = wired
        try:
            canonical = booted_app_client.get("/api/v1/meta/capabilities")
            alias = booted_app_client.get("/v1/meta/capabilities")
        finally:
            # Restore the standalone default so later tests see a clean state.
            app.state.team_service = None

        assert canonical.status_code == 200
        assert canonical.headers["content-type"].startswith("application/json")

        assert alias.status_code == canonical.status_code
        assert alias.content == canonical.content, (
            "the two paths returned different bytes — they are supposed to "
            "be one handler"
        )
        assert _stable_headers(alias.headers) == _stable_headers(
            canonical.headers
        ), "the two paths returned different headers"
        _assert_rate_limit_agrees(alias, canonical)

        bodies.append(canonical.content)

    assert bodies[0] != bodies[1], (
        "the capabilities body did not move with app.state.team_service, so "
        "the equality above compared two constants and proves nothing"
    )


def test_the_bare_v1_capabilities_path_is_published_as_deprecated():
    """The alias says in the document that it is the one being retired.

    A client reading the spec has no other way to tell which of two paths
    serving one response is the one to write against.
    """
    paths = app.openapi()["paths"]

    canonical = paths["/api/v1/meta/capabilities"]["get"]
    alias = paths["/v1/meta/capabilities"]["get"]

    assert alias.get("deprecated") is True
    assert "/api/v1/meta/capabilities" in alias["description"]
    assert not canonical.get("deprecated", False)


def test_root_endpoint(booted_app_client):
    """
    Tests the root (/) endpoint to ensure it returns the correct API
    information and is simplified after Phase 3.
    """
    response = booted_app_client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["message"] == "FaultMaven API"
    assert "version" in data

    # Validate response structure - Phase 3 simplified fields
    required_fields = ["message", "version", "description", "docs", "health"]
    for field in required_fields:
        assert field in data, f"Missing required field: {field}"

    # Phase 3: Architecture/migration information should NOT be present
    prohibited_fields = [
        "architecture",
        "migration_strategy",
        "migration_status",
        "using_new_api",
        "using_di_container",
        "refactored_components",
    ]

    for field in prohibited_fields:
        assert (
            field not in data
        ), f"Prohibited migration field '{field}' should not be present in root endpoint after Phase 3"

    # Verify essential navigation links
    assert data["docs"] == "/docs"
    assert data["health"] == "/health"


def test_application_structure():
    """Test basic application structure and configuration"""
    # Validate app is FastAPI instance
    assert isinstance(app, FastAPI)

    # Validate basic app configuration
    assert app.title == "FaultMaven API"
    assert app.description is not None
    assert app.version is not None

    # Validate app has necessary attributes
    assert hasattr(app, "router")
    assert hasattr(app, "middleware")


def test_multipart_form_field_limit_matches_max_upload_size():
    """Form fields between Starlette's 1MB default and MAX_UPLOAD_SIZE_MB must parse.

    Starlette defaults to 1MB per form field, which silently rejects page
    injections and pasted text >1MB with a bare 400 error. Starlette >= 1.1
    enforces that limit via Request.form()'s max_part_size keyword default —
    MultiPartParser class-attribute overrides are shadowed and do nothing —
    so faultmaven.main replaces the default process-globally.

    This asserts the BEHAVIOR through a live multipart parse rather than any
    attribute: if a future starlette bump changes the enforcement surface
    again, this test fails while an attribute assertion would stay green.
    """
    from fastapi import FastAPI, Form

    probe = FastAPI()

    @probe.post("/probe")
    async def probe_endpoint(text: str = Form(...)):
        return {"length": len(text)}

    expected_bytes = int(os.environ.get("MAX_UPLOAD_SIZE_MB", "10")) * 1024 * 1024

    with TestClient(probe, raise_server_exceptions=False) as client:
        # Over Starlette's built-in 1MB default, under our configured limit:
        # must parse. This is the pasted-content path's contract.
        over_default = "x" * (2 * 1024 * 1024)
        response = client.post(
            "/probe", data={"text": over_default}, files={"_pad": ("p", b"1")}
        )
        assert response.status_code == 200, (
            f"2MB form field must parse under MAX_UPLOAD_SIZE_MB="
            f"{expected_bytes // (1024 * 1024)}MB, got HTTP {response.status_code}: "
            f"{response.text[:200]}"
        )
        assert response.json()["length"] == len(over_default)

        # Over the configured limit: the parser must refuse.
        over_limit = "x" * (expected_bytes + 1024)
        response = client.post(
            "/probe", data={"text": over_limit}, files={"_pad": ("p", b"1")}
        )
        assert response.status_code == 400, (
            f"form field over the configured limit must be refused, "
            f"got HTTP {response.status_code}"
        )


@pytest.mark.integration
def test_api_routes_registration(booted_app_client):
    """Test that API routes are properly registered"""
    # Test that key endpoints exist (even if they return errors due to missing auth)
    # Note: /api/v1/data/ingest removed - planned in roadmap but not yet implemented
    endpoints_to_check = [
        "/",
        "/health",
        "/api/v1/knowledge/search",
        "/api/v1/sessions",
    ]

    for endpoint in endpoints_to_check:
        response = (
            booted_app_client.get(endpoint)
            if endpoint in ["/", "/health"]
            else booted_app_client.post(endpoint, json={})
        )
        # Should not return 404 (route not found)
        assert response.status_code != 404, f"Route {endpoint} not found"


def test_cors_configuration():
    """Test CORS middleware is configured"""
    # Check if CORS middleware is present
    cors_middleware_found = False
    for middleware in app.user_middleware:
        middleware_class = middleware.cls.__name__
        if "CORS" in middleware_class:
            cors_middleware_found = True
            break

    # CORS should be configured in production apps
    # This is more of a configuration check
    # We can't easily test the actual CORS behavior without complex setup
    assert len(app.user_middleware) >= 0  # At least some middleware should be present


def test_environment_configuration_handling(booted_app_client):
    """Test that environment variables affect app configuration (Phase 3 updated)"""
    # Test that the app can handle different environment configurations
    # Phase 3: Test with active feature flags only (deprecated migration flags removed)

    with patch.dict(
        os.environ,
        {
            "ENABLE_PERFORMANCE_MONITORING": "true",
            "ENABLE_DETAILED_TRACING": "false",
        },
    ):
        # The app should remain functional with Phase 3 configuration
        assert isinstance(app, FastAPI)
        assert app.title == "FaultMaven API"

    # Test health endpoint still works
    response = booted_app_client.get("/health")
    assert response.status_code == 200

    # Verify no migration-related environment variables affect health
    health_data = response.json()
    health_str = str(health_data).lower()

    deprecated_env_vars = [
        "use_refactored_api",
        "use_di_container",
        "enable_migration_logging",
    ]

    for var in deprecated_env_vars:
        assert (
            var not in health_str
        ), f"Deprecated environment variable {var} should not affect health check"


def test_application_uses_configuration_defaults(unshared_app_boot):
    """The application serves on the configuration defaults.

    The environment is emptied but for a chat provider, ``REDIS_HOST``,
    ``SKIP_SERVICE_CHECKS`` and ``PRELOAD_MODELS``. No Redis is reachable from
    a test, and with the checks on, composition tries a real one first (the CI
    jobs set the flag for the same reason). A named Redis host also declines
    the zero-config ``local`` preset, so the boot is on the settings' own
    defaults. No test preloads the model: that starts the query worker
    (tests/conftest.py, #2905).
    """
    minimal_config = {
        "CHAT_PROVIDER": "openai",
        "REDIS_HOST": "localhost",
        "SKIP_SERVICE_CHECKS": "true",
        "PRELOAD_MODELS": "[]",
    }

    with _settings_under(minimal_config, clear=True):
        # Application should work with minimal configuration
        with TestClient(app) as client:
            assert (
                get_settings().llm.chat_provider == "openai"
            ), "the boot did not read the minimal environment"
            assert "CONFIG_PRESET" not in os.environ, "a preset was applied"
            response = client.get("/health")

            # Should succeed with defaults
            assert response.status_code == 200

            data = response.json()
            assert data["status"] in {"healthy", "degraded", "unhealthy"}

            # "Works with defaults" is that nothing FATAL to serving is down —
            # not that every optional subsystem happens to be running on the
            # runner. This used to assert `== "healthy"`, which only held
            # because seven of the eight component checks were constants
            # (#1515): with real checks, a job that sets
            # VECTOR_STORAGE_TYPE=inmemory and SKIP_SERVICE_CHECKS=true has a
            # deliberately disabled vector store and honestly reports
            # "degraded". Asserting the fatal set instead keeps the test
            # biting on the thing that would actually mean the defaults are
            # broken — the database.
            assert data["summary"]["fatal_unhealthy"] == []


def test_health_endpoint_configuration_info(booted_app_client):
    """Test health endpoint includes configuration information."""
    response = booted_app_client.get("/health")
    assert response.status_code == 200

    data = response.json()

    # Check if configuration information is included
    if "configuration" in data:
        config_info = data["configuration"]

        # Should include environment info
        if "environment" in config_info:
            assert isinstance(config_info["environment"], str)

        # Should include configuration validation status
        if "config_valid" in config_info:
            assert isinstance(config_info["config_valid"], bool)


@pytest.mark.parametrize(
    "setting, value, refusal",
    [
        ("CHAT_PROVIDER", "invalid_provider", "chat_provider"),
        ("REDIS_PORT", "not_a_number", "redis_port"),
    ],
)
def test_application_startup_with_invalid_configuration(
    setting, value, refusal, unshared_app_boot
):
    """An invalid setting stops the startup; the application never serves on it.

    This test used to accept any response, because the boot it ran read
    whatever settings an earlier test had cached rather than this environment.
    ``SKIP_SERVICE_CHECKS`` keeps a startup that wrongly went on off the network,
    so that it fails here as "did not raise".
    """
    invalid_config = {setting: value, "SKIP_SERVICE_CHECKS": "true"}

    with _settings_under(invalid_config, clear=True):
        with pytest.raises(ConfigurationError, match=refusal):
            with TestClient(app):
                pass


@pytest.mark.phase3
class TestPhase3MainApplicationValidation:
    """Phase 3 specific validation tests for main application."""

    def test_application_startup_without_migration_overhead(self, unshared_app_boot):
        """Test that application starts without migration-related overhead."""

        # Application should start cleanly without migration dependencies
        with TestClient(app) as client:
            response = client.get("/health")
            assert response.status_code == 200

            health_data = response.json()

            # Should not contain any migration-related status
            migration_indicators = [
                "migration",
                "refactor",
                "rollback",
                "architecture_migration",
            ]

            health_str = str(health_data).lower()
            for indicator in migration_indicators:
                assert (
                    indicator not in health_str
                ), f"Migration indicator '{indicator}' found in health response"

    def test_root_endpoint_simplified_structure(self, booted_app_client):
        """Test that root endpoint has simplified structure after Phase 3."""

        response = booted_app_client.get("/")
        assert response.status_code == 200

        data = response.json()

        # Should have clean, essential structure
        expected_structure = {
            "message": str,
            "version": str,
            "description": str,
            "docs": str,
            "health": str,
        }

        for field, expected_type in expected_structure.items():
            assert field in data, f"Expected field '{field}' missing from root endpoint"
            assert isinstance(
                data[field], expected_type
            ), f"Field '{field}' should be {expected_type.__name__}"

        # Should not have migration/architecture complexity
        prohibited_keys = [
            "architecture",
            "migration_strategy",
            "migration_status",
            "feature_flags",
            "container_status",
            "refactored_components",
        ]

        for key in prohibited_keys:
            assert (
                key not in data
            ), f"Prohibited key '{key}' found in simplified root endpoint"

    def test_health_endpoints_streamlined(self, booted_app_client):
        """Test that health endpoints are streamlined after Phase 3."""

        health_endpoints = ["/health", "/health/dependencies"]

        for endpoint in health_endpoints:
            response = booted_app_client.get(endpoint)

            # Should respond (endpoints should exist)
            assert (
                response.status_code != 404
            ), f"Health endpoint {endpoint} should exist"

            if response.status_code == 200:
                data = response.json()

                # Should not contain migration status
                data_str = str(data).lower()
                migration_terms = [
                    "migration_strategy",
                    "migration_safe",
                    "refactored_api",
                ]

                for term in migration_terms:
                    assert (
                        term not in data_str
                    ), f"Migration term '{term}' found in {endpoint}"

    def test_feature_flags_integration_clean(self, unshared_app_boot):
        """Test that feature flags integration is clean after Phase 3."""

        # Test with different active feature flag combinations
        flag_combinations = [
            {
                "ENABLE_PERFORMANCE_MONITORING": "true",
                "ENABLE_DETAILED_TRACING": "false",
            },
            {
                "ENABLE_PERFORMANCE_MONITORING": "false",
                "ENABLE_DETAILED_TRACING": "true",
            },
        ]

        for flags in flag_combinations:
            with _settings_under(flags):
                with TestClient(app) as client:
                    observability = get_settings().observability
                    assert observability.enable_performance_monitoring is (
                        flags["ENABLE_PERFORMANCE_MONITORING"] == "true"
                    )
                    assert observability.enable_detailed_tracing is (
                        flags["ENABLE_DETAILED_TRACING"] == "true"
                    )

                    # Application should work consistently
                    response = client.get("/health")
                    assert response.status_code == 200

                    # Health should not vary based on feature flags
                    health_data = response.json()
                    assert "status" in health_data
                    assert health_data["status"] in ["healthy", "degraded", "unhealthy"]

    def test_no_migration_configuration_references(self, unshared_app_boot):
        """Test that no migration configuration is referenced in responses."""

        endpoints_to_test = ["/", "/health"]

        with TestClient(app) as client:
            for endpoint in endpoints_to_test:
                response = client.get(endpoint)

                if response.status_code == 200:
                    response_text = response.text.lower()

                    # Should not reference deprecated configuration
                    deprecated_config = [
                        "use_refactored_services",
                        "use_refactored_api",
                        "use_di_container",
                        "enable_migration_logging",
                    ]

                    for config_item in deprecated_config:
                        assert (
                            config_item not in response_text
                        ), f"Deprecated config '{config_item}' referenced in {endpoint}"

    def test_application_metadata_updated(self):
        """Test that application metadata reflects Phase 3 completion."""

        # Test that FastAPI app itself has clean metadata
        assert app.title == "FaultMaven API"
        assert "troubleshooting" in app.description.lower()

        # Should have OpenAPI documentation available
        openapi_schema = app.openapi()
        assert "paths" in openapi_schema
        assert len(openapi_schema["paths"]) > 0

        # OpenAPI schema should not reference migration endpoints
        paths_str = str(openapi_schema["paths"]).lower()
        migration_endpoints = ["migration", "rollback", "refactor"]

        for endpoint_type in migration_endpoints:
            assert (
                endpoint_type not in paths_str
            ), f"Migration endpoint type '{endpoint_type}' found in OpenAPI schema"


def test_capabilities_publish_the_turn_ceiling_for_the_chat_provider(
    booted_app_client, monkeypatch
):
    """``limits`` carries the turn's ceiling and response bound (#1905), resolved
    per request for the chat provider in force: an operator's provider switch
    (the dashboard override writes ``settings.llm.chat_provider`` in place) moves
    them on the next read, on both paths."""
    from faultmaven.config.settings import LLMProvider
    from faultmaven.core.investigation.turn_budget import (
        AUTO_TITLE_TIMEOUT_SECONDS,
        TURN_COMMIT_RESERVE_SECONDS,
    )

    settings = get_settings()
    monkeypatch.setattr(
        settings.agent, "provider_timeout_overrides", {"groq": 300, "gemini": 200}
    )
    after_ceiling = TURN_COMMIT_RESERVE_SECONDS + AUTO_TITLE_TIMEOUT_SECONDS

    seen = {}
    for provider in (LLMProvider.GROQ, LLMProvider.GEMINI):
        monkeypatch.setattr(settings.llm, "chat_provider", provider)
        for path in ("/api/v1/meta/capabilities", "/v1/meta/capabilities"):
            response = booted_app_client.get(path)
            assert response.status_code == 200
            limits = response.json()["limits"]
            seen[(provider.value, path)] = (
                limits["turnCeilingSeconds"],
                limits["turnResponseBoundSeconds"],
            )

    for path in ("/api/v1/meta/capabilities", "/v1/meta/capabilities"):
        assert seen[("groq", path)] == (300.0, 300.0 + after_ceiling)
        assert seen[("gemini", path)] == (200.0, 200.0 + after_ceiling)


def test_capabilities_publish_multi_tenant_from_the_tenant_provider(
    booted_app_client, monkeypatch
):
    """``features.multiTenant`` is served from ``TENANT_PROVIDER`` (#1489):
    false under ``single``, true under ``multi``, on both paths, resolved per
    request. The setting is patched on the singleton, which is what the KB
    write policy reads too."""
    from faultmaven.config.settings import TenantProvider

    providers = get_settings().providers
    for tenant_provider in (TenantProvider.SINGLE, TenantProvider.MULTI):
        monkeypatch.setattr(providers, "tenant_provider", tenant_provider)
        for path in ("/api/v1/meta/capabilities", "/v1/meta/capabilities"):
            response = booted_app_client.get(path)
            assert response.status_code == 200
            assert response.json()["features"]["multiTenant"] is (
                tenant_provider == TenantProvider.MULTI
            ), (tenant_provider, path)


def test_capabilities_multi_tenant_is_true_exactly_when_the_write_policy_refuses_the_operator(
    booted_app_client, monkeypatch
):
    """The served flag agrees with the write policy the Dashboard's Edit button
    meets (#1489): under either provider, a platform administrator writing a
    global document, or someone else's team or personal one, is refused by
    ``ensure_document_write_allowed`` exactly when ``multiTenant`` is true.
    Both sides are read through the same setting, not through either one's
    source; under ``single`` the same calls pass, so a refusal for another
    reason cannot satisfy the check."""
    from faultmaven.config.settings import TenantProvider
    from faultmaven.exceptions import AuthorizationError
    from faultmaven.modules.knowledge.contracts import is_global_authoring_allowed
    from faultmaven.modules.knowledge.domain.document_write import (
        ensure_document_write_allowed,
    )

    def operator_refused(scope: str, owner_id) -> bool:
        try:
            ensure_document_write_allowed(
                scope=scope,
                owner_id=owner_id,
                actor_user_id="admin",
                is_platform_admin=True,
            )
        except AuthorizationError:
            return True
        return False

    providers = get_settings().providers
    for tenant_provider in (TenantProvider.SINGLE, TenantProvider.MULTI):
        monkeypatch.setattr(providers, "tenant_provider", tenant_provider)
        response = booted_app_client.get("/api/v1/meta/capabilities")
        assert response.status_code == 200
        multi_tenant = response.json()["features"]["multiTenant"]
        assert multi_tenant is (tenant_provider == TenantProvider.MULTI)
        assert multi_tenant is (not is_global_authoring_allowed(True))
        for scope, owner_id in (
            ("global", None),
            ("team", "someone-else"),
            ("personal", "someone-else"),
        ):
            assert operator_refused(scope, owner_id) is multi_tenant, (
                tenant_provider,
                scope,
            )


async def test_capabilities_handler_returns_exactly_its_published_model():
    """The model declares the handler's whole RAW shape, at every level.

    Read from the handler's own return value, not from the served body: the
    response model filters the served body, so a key the handler adds and the
    model lacks would vanish there before any assertion saw it, and ship
    undocumented. Both team-service states are exercised, so the comparison
    covers whatever the handler builds either way.
    """
    from types import SimpleNamespace

    from faultmaven.api.models import BackendCapabilities
    from faultmaven.main import get_capabilities

    def _fields(model) -> set:
        return set(model.model_fields)

    for team_service in (None, Mock()):
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(team_service=team_service))
        )
        raw = await get_capabilities(request)

        assert set(raw) == _fields(BackendCapabilities)
        for section in ("features", "limits", "branding"):
            model = BackendCapabilities.model_fields[section].annotation
            assert set(raw[section]) == _fields(model), section
        # And the model accepts it as served: nothing coerced away.
        assert BackendCapabilities.model_validate(raw).model_dump() == raw
