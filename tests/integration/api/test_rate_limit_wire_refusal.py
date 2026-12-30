"""The rate limiter refuses, at the wire, on the app the deployment serves (fm#990).

Every other rate-limit test builds its own ``RateLimitMiddleware`` over a scratch
Starlette app. That proves the class works; it cannot prove the class is
*installed*, reachable, and able to refuse on ``faultmaven.main.app`` — the only
stack a deployment ever runs. Before this module there was no assertion anywhere
in ``tests/integration/`` that the protection layer can produce a 429 at all: the
suite drove the real app thousands of times and would not have noticed the
limiter being removed, bypassed, or permanently failed open. It did not notice
exactly that — see ``test_the_app_under_test_carries_the_protection_stack``.

**Isolation.** The ``global`` bucket is keyed on the *client address* rather than
on a process-wide constant (``rate_limiting.py``, ``_check_global_rate_limit``),
so each test claims an address no other test uses and gets a private window.

**Each test also adopts a FakeRedis of its own.** A FakeRedis connection's
response queue is an ``asyncio.Queue``, bound to the first event loop that awaits
a read on it, and ``TestClient`` runs the app in a *new* loop per context. Until
#2241, ``get_fakeredis_client`` returned one client for the whole process, so
from the second context onward it handed the limiter a connection belonging to
some earlier test's loop.

Whether that was fatal depended on a package that is not in every lockfile. When
``hiredis`` is installed, redis-py selects its parser, and that parser's
``can_read_destructive()`` — called whenever a pooled connection is handed out —
really reads the stream. The read touched the foreign-loop queue and raised
``RuntimeError: ... is bound to a different event loop``. The limiter caught it,
the preset these tests ran under at the time failed open, and every request was
served unlimited: the tests below saw five ``401``\\ s and never a 429. The
pure-Python parser never touches that queue, so nothing happened without hiredis —
and ``hiredis`` is pinned in ``requirements/cloud.txt`` and in neither
``test.txt`` nor ``dev.txt``. That is the whole of why this module passed under
the standalone lockfile and failed under the cloud one (fm#990).

``get_fakeredis_client`` now gives each event loop a client of its own on one
shared server (#2241), and ``tests/unit/infrastructure/test_redis_client.py``
pins that. This module still installs a FakeRedis of its own, because it wants a
store that no other test has written to. Under ``Test Cloud`` the app is still
handed the stand-in rather than the job's real Redis, because
``SKIP_SERVICE_CHECKS`` skips Redis in the composition root. The limiter's window
script meets that server in ``tests/integration/test_real_redis_stores.py``
instead, beside the session, revocation and idempotency stores (#2243).

**Why the assertions are shaped the way they are.** A test that only asserted
"the 4th request was a 429" would also pass against a limiter that refuses
*everything* — including one wedged fail-closed by a broken Redis client. So each
test pins both edges: the requests under the limit are served, the ones over it
are refused. It then reads the middleware's own counters, because a 429 that
arrived alongside a swallowed exception is not the refusal under test.
``metrics["errors"]`` covers the swallow path fm#990 was filed about — it is also
incremented on the fail-*closed* 503 branch, which these tests never reach
because each installs a working stand-in — and ``is_degraded`` reports the
stand-in. Since fm#985 item 15 the app under test runs the *hardened* preset,
which is fail-closed: that branch is now reachable in principle, and a run that
tripped it would show up as a rise in ``metrics["errors"]`` rather than as a
silent pass.
"""

import asyncio
import contextlib
import itertools
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from faultmaven.api.middleware.rate_limiting import RateLimitMiddleware
from faultmaven.api.protection import live_protection_middleware
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.models.protection import RateLimitConfig
from tests.utils import forge_access_token, sign_claims_for

pytestmark = [pytest.mark.integration, pytest.mark.security]

# A route that exists, is not liveness-exempt, and needs no fixture scaffolding.
# It answers 401 unauthenticated, which is the point: rate limiting runs in the
# middleware stack, ahead of the route's auth dependency, so an unauthenticated
# request is metered exactly like an authenticated one.
PROBE_PATH = "/api/v1/cases"

# Distinct client addresses hand each test its own ``global`` window.
_ADDRESS = (f"198.51.100.{n}" for n in itertools.count(1))


def _live_rate_limit_middleware(app) -> RateLimitMiddleware:
    """Return the ``RateLimitMiddleware`` *instance* serving ``app``.

    Through the walker ``shutdown_protection`` uses: reading
    ``app.user_middleware`` would prove only that a class was registered, not
    that the object serving traffic is the one being inspected. The built chain
    does not exist until the app has been started, so every caller here looks it
    up from inside a running ``TestClient``.
    """
    for node in live_protection_middleware(app):
        if isinstance(node, RateLimitMiddleware):
            return node
    raise AssertionError(
        "no RateLimitMiddleware in the built middleware stack of the real app"
    )


@pytest.fixture
def real_app():
    from faultmaven.main import app

    return app


def _offer_a_fakeredis_bound_to_this_loop(app, middleware):
    """Put a fresh FakeRedis on ``app.state`` and make the limiter re-adopt it.

    Returns the client that was there, so the caller can put it back — ``app`` is
    the process-wide one every other test in the session shares.

    The client is constructed here but *connects* on its first command, which
    happens inside the running ``TestClient``'s loop. That is what binds its
    queue to the loop that is about to drive it, and it is the entire point of
    the exercise; see this module's docstring for what the shared singleton does
    instead.

    The swap is offered through ``app.state`` and adopted by the middleware's own
    ``_initialize`` rather than installed onto the limiter by hand. That path is
    what a running deployment uses, and it is also what sets ``is_degraded`` —
    the property two of the tests below assert on. Installing the client
    directly would turn those assertions into statements about this helper.

    Both flags have to be cleared for the adoption to happen at all:
    ``_initialized`` short-circuits ``_initialize`` before it looks at
    ``app.state``, and ``_last_attempt_at`` holds re-entry off for the whole
    back-off window even once ``_initialized`` is false.
    """
    import fakeredis.aioredis as fakeredis_aio

    previous = getattr(app.state, "redis_client", None)
    app.state.redis_client = fakeredis_aio.FakeRedis(decode_responses=True)

    middleware._initialized = False
    middleware._degraded = False
    middleware._last_attempt_at = None
    return previous


@contextlib.contextmanager
def _serving_with_global_limit(app, requests: int, window: int = 60):
    """Run ``app`` with its ``global`` bucket tightened, then put the limits back.

    The limits are replaced on the middleware object the app is actually serving,
    so the request path under test is the production one end to end. That object
    outlives the test, hence the restore.

    Only the ``global`` entry is overridden and the rest of the configuration is
    carried through: ``check_rate_limit`` answers "allowed, limit 0" for a bucket
    it holds no config for, so replacing the whole mapping would silently stop
    metering the buckets this test does not mean to touch.
    """
    with TestClient(app, client=(next(_ADDRESS), 51000)) as client:
        middleware = _live_rate_limit_middleware(app)
        previous_client = _offer_a_fakeredis_bound_to_this_loop(app, middleware)
        limiter = middleware.rate_limiter
        original = dict(limiter._configs)
        tightened = dict(original)
        tightened["global"] = RateLimitConfig(
            enabled=True, requests=requests, window=window
        )
        limiter.configure_limits(tightened)
        try:
            yield client, middleware
        finally:
            limiter.configure_limits(original)
            # Hand the shared app back exactly as it was found, and leave the
            # limiter ready to re-adopt it: everything after this test sees the
            # composition root's client again, not this test's stand-in.
            app.state.redis_client = previous_client
            middleware._initialized = False
            middleware._last_attempt_at = None


def test_the_app_under_test_carries_the_protection_stack(real_app):
    """The app this suite drives must be the protected one.

    This is the guard for the gate fm#990 removed. ``setup_middleware`` used to
    install the protection stack only when ``skip_service_checks`` was false, and
    every CI pytest invocation sets that flag in its workflow ``env`` (as does
    ``scripts/tests.py``). The result was that no CI job ran against the app
    ``main.py`` builds; the suite drove an app whose entire middleware stack was
    ``[CORS, Logging, GZip, TrailingSlash]`` and would not have noticed the
    limiter being deleted.

    Nothing failed while that was true, which is exactly why it needs an
    assertion rather than a comment: an unprotected app serves every request the
    suite makes, just without any of the layers under test here. The tests below
    would fail if the gate came back, but they would fail as a missing middleware
    instance rather than as the configuration mistake it is, so this names the
    condition directly.

    Both installs are asserted, not just the limiter. One call adds them
    (``setup_protection_middleware`` reports ``middleware_added`` as
    ``["deduplication", "rate_limiting"]``), so a change that dropped or re-gated
    deduplication alone would leave every other test in this module passing —
    they only ever exercise the limiter.
    """
    installed = [entry.cls.__name__ for entry in real_app.user_middleware]

    missing = {"RateLimitMiddleware", "DeduplicationMiddleware"} - set(installed)
    assert not missing, (
        f"the app under test is missing {sorted(missing)} — the protection "
        f"install has been re-gated or narrowed: {installed}"
    )


def test_protection_is_installed_even_under_skip_service_checks(monkeypatch):
    """Builds the app in the failure state, rather than reporting the ambient one.

    The assertion above can only fail where ``SKIP_SERVICE_CHECKS`` is set when
    the app is imported. That is true of CI and of ``scripts/tests.py``, but not
    of a bare ``pytest`` run — ``tests/conftest.py`` sets the flag inside a
    function-scoped fixture, long after collection has imported the app. So on a
    developer's machine the guard above would sit silent through exactly the
    regression it exists to catch.

    This one puts the process into that state deliberately and rebuilds the app
    under it, so it discriminates everywhere.
    """
    from faultmaven.config.settings import reset_settings
    from tests.integration._app_rebuild import rebuild_app

    monkeypatch.setenv("SKIP_SERVICE_CHECKS", "true")
    reset_settings()
    try:
        rebuilt = rebuild_app()
        installed = [entry.cls.__name__ for entry in rebuilt.user_middleware]
        assert "RateLimitMiddleware" in installed, (
            "SKIP_SERVICE_CHECKS stripped the protection stack. That flag means "
            "'do not require external services'; the limiter needs none, so it "
            f"must not be gated on it: {installed}"
        )
    finally:
        # ``monkeypatch`` restores the variable; the singleton built from it
        # while it was set has to be dropped explicitly or it outlives the test.
        reset_settings()


def test_the_real_app_refuses_over_the_global_limit_with_429_and_headers(real_app):
    """Under the limit the app serves; over it, it refuses with a usable 429."""
    limit = 3

    with _serving_with_global_limit(real_app, limit) as (client, middleware):
        errors_before = middleware.metrics["errors"]
        blocked_before = middleware.metrics["requests_blocked"]

        responses = [client.get(PROBE_PATH) for _ in range(limit + 2)]

        served, refused = responses[:limit], responses[limit:]
        codes = [r.status_code for r in responses]

        assert all(
            r.status_code != 429 for r in served
        ), f"a request inside the limit was refused: {codes}"
        assert all(r.status_code == 429 for r in refused), codes

        # The refusal has to be actionable, not merely a status code.
        blocked = refused[0]
        assert blocked.headers["X-RateLimit-Limit"] == str(limit)
        assert blocked.headers["X-RateLimit-Remaining"] == "0"
        assert int(blocked.headers["Retry-After"]) > 0
        assert int(blocked.headers["X-RateLimit-Reset"]) > 0

        # The 429 came from the limiter deciding, not from an error it swallowed.
        assert middleware.rate_limiter.is_degraded is False
        assert middleware.metrics["errors"] == errors_before, (
            "the limiter swallowed an exception during the run, so the refusal "
            "above cannot be attributed to the limit"
        )
        assert middleware.metrics["requests_blocked"] == blocked_before + len(
            refused
        ), "the refusals were not counted by the limiter that supposedly made them"


def test_the_limiter_answers_from_redis_rather_than_degrading(real_app):
    """The guard for a limiter that is installed but silently not working.

    A limiter whose Redis client is unusable either degrades to the per-replica
    stand-in or, under ``fail_open_on_redis_error``, swallows the error and
    allows everything. Both are invisible to an ordinary request/response
    assertion — the app keeps answering — so the condition is named here
    directly.
    """
    with _serving_with_global_limit(real_app, 2) as (client, middleware):
        errors_before = middleware.metrics["errors"]

        first = client.get(PROBE_PATH)
        second = client.get(PROBE_PATH)
        third = client.get(PROBE_PATH)

        limiter = middleware.rate_limiter

        assert limiter._redis is not None, "the limiter never obtained a Redis client"
        # Says only what it can: the limiter reached its *configured* client
        # rather than falling back internally. Whether that client is shared
        # across replicas is a deployment question — here it is the per-test
        # in-process FakeRedis this module installs, so this is not a claim
        # about that.
        assert limiter.is_degraded is False, (
            "the limiter fell back to the per-replica stand-in instead of the "
            "client it was configured with"
        )
        assert (
            middleware.metrics["errors"] == errors_before
        ), "the limiter swallowed an exception per request"
        # Positive evidence that the counting is real: the window actually filled.
        assert first.status_code != 429 and second.status_code != 429
        assert third.status_code == 429, (
            "the limiter allowed a request past its configured limit — it is "
            "installed but not counting"
        )


def test_a_bypass_header_does_not_switch_the_real_app_off(real_app):
    """The shipped posture, at the wire: ``X-Dev-Bypass`` buys nothing (fm#985 item 15).

    ``RateLimitMiddleware._should_bypass`` checks header PRESENCE, so an armed
    bypass name is an unauthenticated opt-out of the entire limiter. It used to
    be armed on every standalone deployment: the preset was chosen by
    ``ENVIRONMENT``, which the quickstart leaves unset and which falls to the
    settings default ``development``.

    This asserts it on ``faultmaven.main.app`` — the app a deployment serves,
    built from the ambient configuration — rather than on a scratch app, so it
    also covers the composition root choosing what to pass. The unit-level pair
    in ``tests/unit/api/test_protection_bypass_is_unreachable.py`` carries the
    other column: under an explicit ``PROTECTION_PROFILE=development`` the same
    header does bypass, which is what makes "it did not help" a statement about
    the posture rather than about an inert header name.

    The header names are read from the permissive preset rather than spelled
    here, so a rename cannot leave this probing a name nothing has ever
    honoured.
    """
    from faultmaven.config.protection import get_development_protection_settings

    headers = get_development_protection_settings().protection_bypass_headers
    assert headers, "the permissive preset arms no bypass header; this test is inert"

    limit = 3

    for header in headers:
        with _serving_with_global_limit(real_app, limit) as (client, middleware):
            errors_before = middleware.metrics["errors"]

            responses = [
                client.get(PROBE_PATH, headers={header: "1"}) for _ in range(limit + 2)
            ]
            codes = [r.status_code for r in responses]

            assert all(
                r.status_code != 429 for r in responses[:limit]
            ), f"a request inside the limit was refused with {header}: {codes}"
            assert all(r.status_code == 429 for r in responses[limit:]), (
                f"{header} skipped rate limiting on the app this deployment "
                f"serves: {codes}"
            )
            assert (
                middleware.metrics["errors"] == errors_before
            ), "the limiter swallowed an exception, so the refusal is unattributable"
            assert middleware.rate_limiter.is_degraded is False


# ---------------------------------------------------------------------------
# The per-account limits
# ---------------------------------------------------------------------------

#: The hardened preset's costly allowance, per minute: what the app under test runs.
COSTLY_PER_MINUTE = 10
SLACK_COSTLY_PER_MINUTE = 60


def _token(app, account_id: str) -> str:
    return forge_access_token(
        app.state.auth_service,
        user_id=account_id,
        enterprise_id=STANDALONE_ENTERPRISE_ID,
        email=f"{account_id}@example.com",
        roles=["user"],
    )


def _send_turn(client, token, n, *, scheme="Bearer", session=None, suffix=""):
    """One turn on a case that does not exist: 404 past the limiter, no LLM call."""
    headers = {"Authorization": f"{scheme} {token}"} if token else {}
    if session is not None:
        headers["X-Session-ID"] = session
    return client.post(
        f"/api/v1/cases/case_{uuid.uuid4().hex[:12]}/turns{suffix}",
        data={"query": f"question {n}"},
        headers=headers,
    )


@pytest.fixture
def served(real_app):
    """The real app at its shipped limits, on a Redis of this test's own."""
    with _serving_with_global_limit(real_app, 500) as (client, middleware):
        errors_before = middleware.metrics["errors"]
        yield client
        assert middleware.metrics["errors"] == errors_before
        assert middleware.rate_limiter.is_degraded is False


@pytest.mark.parametrize(
    "session_for",
    [lambda n: "one-session", lambda n: None, lambda n: f"session-{n}"],
    ids=["one-session", "no-session", "several-sessions"],
)
def test_an_accounts_turns_share_one_allowance(real_app, served, session_for):
    token = _token(real_app, f"acct-{uuid.uuid4()}")

    responses = [
        _send_turn(served, token, n, session=session_for(n))
        for n in range(COSTLY_PER_MINUTE + 3)
    ]

    codes = [r.status_code for r in responses]
    assert codes == [404] * COSTLY_PER_MINUTE + [429] * 3
    refused = responses[-1]
    assert refused.headers["X-RateLimit-Policy"] == "per_account_costly"
    assert refused.headers["X-RateLimit-Limit"] == str(COSTLY_PER_MINUTE)
    assert 0 < int(refused.headers["Retry-After"]) <= 60


def test_an_accounts_allowance_spans_its_tokens(real_app, served):
    """A refreshed token is the same account, so it draws on the same allowance."""
    account = f"acct-{uuid.uuid4()}"

    codes = [
        _send_turn(served, _token(real_app, account), n).status_code
        for n in range(COSTLY_PER_MINUTE + 1)
    ]

    assert codes == [404] * COSTLY_PER_MINUTE + [429]


def test_one_account_cannot_use_up_anothers_allowance(real_app, served):
    """Both send from one address, as two people behind an office router do."""
    first, second = (_token(real_app, f"acct-{uuid.uuid4()}") for _ in range(2))

    codes = [
        _send_turn(served, first, n).status_code for n in range(COSTLY_PER_MINUTE + 1)
    ]
    assert codes[-1] == 429

    assert _send_turn(served, second, 0).status_code == 404


def test_spending_the_costly_allowance_leaves_reads_and_other_writes(real_app, served):
    token = _token(real_app, f"acct-{uuid.uuid4()}")
    headers = {"Authorization": f"Bearer {token}"}
    for n in range(COSTLY_PER_MINUTE):
        _send_turn(served, token, n)
    assert _send_turn(served, token, 99).status_code == 429

    search = served.post("/api/v1/cases/search", json={"query": "x"}, headers=headers)
    read = served.get("/api/v1/auth/me", headers=headers)

    assert search.headers["X-RateLimit-Policy"] == "per_account_write"
    assert search.status_code != 429
    assert read.headers["X-RateLimit-Policy"] == "per_account_read"
    assert read.status_code != 429


@pytest.mark.parametrize(
    "variation", [{"scheme": "bearer"}, {"suffix": "/"}, {"suffix": "//"}], ids=str
)
def test_the_spelling_of_a_request_does_not_change_its_limit(
    real_app, served, variation
):
    token = _token(real_app, f"acct-{uuid.uuid4()}")

    codes = [
        _send_turn(served, token, n, **variation).status_code
        for n in range(COSTLY_PER_MINUTE + 1)
    ]

    assert 429 not in codes[:-1]
    assert codes[-1] == 429


def test_a_slack_service_account_has_the_workspaces_allowance(real_app, served):
    auth_service = real_app.state.auth_service
    claims = auth_service.verify_token(_token(real_app, f"svc-{uuid.uuid4()}"))
    token = sign_claims_for(auth_service, {**claims, "service_channel": "slack"})

    responses = [
        _send_turn(served, token, n) for n in range(SLACK_COSTLY_PER_MINUTE + 1)
    ]

    codes = [r.status_code for r in responses]
    assert codes == [404] * SLACK_COSTLY_PER_MINUTE + [429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_costly_slack"


@pytest.fixture
def search(real_app, served):
    """Post a knowledge search to the real route, with the service stubbed."""
    from faultmaven.modules.knowledge.api.routes import get_knowledge_service

    service = MagicMock()
    service.search_documents = AsyncMock(return_value={"results": []})
    queries = itertools.count()

    def _search(token=None):
        return served.post(
            "/api/v1/knowledge/search",
            json={"query": f"disk full {next(queries)}"},
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    real_app.dependency_overrides[get_knowledge_service] = lambda: service
    try:
        yield _search
    finally:
        real_app.dependency_overrides.pop(get_knowledge_service)


def test_anonymous_searches_share_their_addresss_allowance(real_app, search):
    responses = [search() for _ in range(COSTLY_PER_MINUTE + 2)]

    codes = [r.status_code for r in responses]
    assert codes == [200] * COSTLY_PER_MINUTE + [429] * 2
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_address_costly"

    signed_in = search(_token(real_app, f"acct-{uuid.uuid4()}"))
    assert signed_in.status_code == 200
    assert signed_in.headers["X-RateLimit-Policy"] == "per_account_costly"


def test_a_token_that_does_not_verify_names_no_account(real_app, served):
    """Its requests are held to the address limit, and the route refuses them."""
    forged = _token(real_app, f"acct-{uuid.uuid4()}")[:-4] + "AAAA"

    responses = [_send_turn(served, forged, n) for n in range(COSTLY_PER_MINUTE + 1)]

    assert {r.status_code for r in responses} == {401}
    assert {r.headers["X-RateLimit-Policy"] for r in responses} == {"global"}


# ---------------------------------------------------------------------------
# A turn asked about again under its Idempotency-Key
# ---------------------------------------------------------------------------


@pytest.fixture
def keyed_turns(real_app, served):
    """The real app's turn route over one case, with the engine stubbed.

    Yields ``(send, prepare_turn)``: ``send`` posts the same keyed turn, unless
    given headers of its own, and ``prepare_turn`` is what a turn that runs
    reaches.
    """
    from faultmaven.api.v1.dependencies import get_investigation_service
    from faultmaven.modules.case.api.routes.dependencies import (
        _di_get_case_service_dependency,
    )
    from tests.case_builders import investigating_case

    case = investigating_case()
    case_service = MagicMock()
    case_service.get_case = AsyncMock(return_value=case)
    case_service.require_case = AsyncMock(return_value=case)
    case_service.get_turn_receipt = AsyncMock(return_value=None)
    service = MagicMock()
    service.prepare_turn = AsyncMock()
    overrides = {
        _di_get_case_service_dependency: lambda: case_service,
        get_investigation_service: lambda: service,
    }
    headers = {
        "Authorization": f"Bearer {_token(real_app, f'acct-{uuid.uuid4()}')}",
        "Idempotency-Key": f"turn_{uuid.uuid4().hex}",
    }

    def send(**own):
        return served.post(
            f"/api/v1/cases/{case.case_id}/turns",
            data={"query": "why is it slow?"},
            headers={**headers, **own},
        )

    real_app.dependency_overrides.update(overrides)
    try:
        yield send, service.prepare_turn
    finally:
        for dependency in overrides:
            real_app.dependency_overrides.pop(dependency)


def test_asking_again_about_a_running_turn_draws_on_the_write_allowance(
    served, keyed_turns
):
    send, prepare_turn = keyed_turns
    running, finish = threading.Event(), asyncio.Event()

    async def _run(*_args, **_kwargs):
        running.set()
        await finish.wait()
        raise HTTPException(status_code=418)

    prepare_turn.side_effect = _run
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(send)
        try:
            assert running.wait(30)
            asks = [send() for _ in range(COSTLY_PER_MINUTE * 2)]
        finally:
            served.portal.call(finish.set)
        assert first.result(30).status_code == 418

    assert {r.status_code for r in asks} == {409}
    assert {r.headers["x-error-code"] for r in asks} == {"TURN_IN_PROGRESS"}
    assert {r.headers["X-RateLimit-Policy"] for r in asks} == {"per_account_write"}
    assert prepare_turn.await_count == 1


def test_every_run_under_one_key_draws_on_the_costly_allowance(keyed_turns):
    """A turn that commits nothing runs again under its key, at full cost."""
    send, prepare_turn = keyed_turns
    prepare_turn.side_effect = HTTPException(status_code=418)

    responses = [send() for _ in range(COSTLY_PER_MINUTE + 2)]

    codes = [r.status_code for r in responses]
    assert codes == [418] * COSTLY_PER_MINUTE + [429] * 2
    assert prepare_turn.await_count == COSTLY_PER_MINUTE


def test_a_slack_workspace_can_open_a_thread_for_every_turn_it_may_run(
    real_app, served, keyed_turns
):
    """A thread writes its case, sends its turn and may ask about it again."""
    send, prepare_turn = keyed_turns
    prepare_turn.side_effect = HTTPException(status_code=418)
    auth_service = real_app.state.auth_service
    claims = auth_service.verify_token(_token(real_app, f"svc-{uuid.uuid4()}"))
    token = sign_claims_for(auth_service, {**claims, "service_channel": "slack"})
    bearer = {"Authorization": f"Bearer {token}"}

    def open_thread(n):
        written = served.post(
            "/api/v1/cases/search", json={"query": f"thread {n}"}, headers=bearer
        )
        assert written.status_code != 429, f"thread {n} could not write its case"
        return send(**bearer, **{"Idempotency-Key": f"turn_{uuid.uuid4().hex}"})

    responses = [open_thread(n) for n in range(SLACK_COSTLY_PER_MINUTE + 1)]

    codes = [r.status_code for r in responses]
    assert codes == [418] * SLACK_COSTLY_PER_MINUTE + [429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_costly_slack"


def test_a_refusal_from_the_route_is_the_limiters_own(real_app, served, keyed_turns):
    """Same body and headers, whether the turn has a key or not."""
    send, prepare_turn = keyed_turns
    prepare_turn.side_effect = HTTPException(status_code=418)
    unkeyed_token = _token(real_app, f"acct-{uuid.uuid4()}")

    keyed = [send() for _ in range(COSTLY_PER_MINUTE + 1)][-1]
    unkeyed = [
        _send_turn(served, unkeyed_token, n) for n in range(COSTLY_PER_MINUTE + 1)
    ][-1]

    assert keyed.status_code == unkeyed.status_code == 429
    assert keyed.json().keys() == unkeyed.json().keys()
    for name in ("X-RateLimit-Policy", "X-RateLimit-Limit"):
        assert keyed.headers[name] == unkeyed.headers[name]
    assert keyed.headers["X-RateLimit-Policy"] == "per_account_costly"
    assert 0 < int(keyed.headers["Retry-After"]) <= 60
