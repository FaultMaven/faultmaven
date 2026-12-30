"""Each kind of request has its own allowance, per account (fm#994).

Normal SPA navigation — loading case details, file lists, conversation history —
once shared one small quota with the POST turns that consume LLM compute, so
browsing refused the next turn.

An account has independent pairs of buckets, a per-minute and an hourly one:

- cheap reads → ``per_account_read`` + ``per_account_read_hourly``
- ordinary writes → ``per_account_write`` + ``per_account_write_hourly``
- costly work → ``per_account_costly`` + ``per_account_costly_hourly``, or the
  ``per_account_costly_slack`` pair for a Slack workspace's service account

Two properties are load-bearing:

1. **The pairing.** Exempting reads from only the per-minute bucket would leave
   them counted in a shared *hourly* one, so a read burst would still exhaust the
   account — for up to an hour, and for its POST turns too. The tests below check
   the hourly bucket and the read-then-write sequence, not just the per-minute one.

2. **Cost, not verb.** ``GET .../report-recommendations`` embeds a query and runs
   a similarity search per call, so it is charged as costly work.

The read buckets are a limit, not an exemption: reads are bounded by their own
pair, and by ``global`` on top.
"""

import itertools
import logging
from types import SimpleNamespace

import fakeredis.aioredis as fakeredis_aio
import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from faultmaven.api.middleware.rate_limiting import RateLimitMiddleware
from faultmaven.config.protection import get_development_protection_settings
from faultmaven.models.protection import RateLimitConfig
from tests.utils import TokenIsAccountAuthService

pytestmark = [pytest.mark.unit, pytest.mark.security]

_IP_COUNTER = itertools.count(1)

# A cheap read, a costly write and an ordinary one that the UI actually issues.
CHEAP_READ_PATH = "/api/v1/cases/case-123/ui"
WRITE_PATH = "/api/v1/cases/case-123/turns"
ORDINARY_WRITE_PATH = "/api/v1/cases/case-123"

SLACK_ACCOUNT = "acct-slack"

# Reads that cost what costly work costs: each embeds a query and searches the
# vector store. Kept in sync with the middleware's own classification by
# ``test_rate_limit_read_cost_classification.py``.
#
# ``/knowledge/documents/{id}/snippet`` was here until #1288. It never embedded
# anything — it reads one row and picks a line window by word overlap — so it is
# now metered as the cheap read it is.
SEARCH_PATH = "/api/v1/knowledge/search"
EXPENSIVE_READ_PATHS = ("/api/v1/cases/case-123/report-recommendations",)


@pytest.fixture(autouse=True)
def _isolated_fakeredis():
    from faultmaven.infrastructure.redis_client import reset_fakeredis_client

    reset_fakeredis_client()
    yield
    reset_fakeredis_client()


def _unique_client():
    """A fresh client IP per test — the global limit is keyed on it."""
    return (f"10.4.0.{next(_IP_COUNTER)}", 1234)


def _settings(
    *,
    global_requests=1000,
    costly_requests=1000,
    costly_hourly_requests=1000,
    slack_requests=1000,
    slack_write_requests=1000,
    address_costly_requests=1000,
    write_requests=1000,
    write_hourly_requests=1000,
    read_requests=1000,
    read_hourly_requests=1000,
    omit_read_limits=False,
    omit_read_hourly_only=False,
):
    """Build settings with independently controllable buckets.

    Defaults are deliberately roomy so that each test tightens exactly the one
    bucket it is making a claim about, and a failure names that bucket.
    """
    settings = get_development_protection_settings()
    limits = {
        "global": RateLimitConfig(enabled=True, requests=global_requests, window=60),
        "per_account_costly": RateLimitConfig(
            enabled=True, requests=costly_requests, window=60
        ),
        "per_account_costly_hourly": RateLimitConfig(
            enabled=True, requests=costly_hourly_requests, window=3600
        ),
        "per_account_costly_slack": RateLimitConfig(
            enabled=True, requests=slack_requests, window=60
        ),
        "per_account_costly_slack_hourly": RateLimitConfig(
            enabled=True, requests=1000, window=3600
        ),
        "per_account_write_slack": RateLimitConfig(
            enabled=True, requests=slack_write_requests, window=60
        ),
        "per_account_write_slack_hourly": RateLimitConfig(
            enabled=True, requests=1000, window=3600
        ),
        "per_address_costly": RateLimitConfig(
            enabled=True, requests=address_costly_requests, window=60
        ),
        "per_address_costly_hourly": RateLimitConfig(
            enabled=True, requests=1000, window=3600
        ),
        "per_account_write": RateLimitConfig(
            enabled=True, requests=write_requests, window=60
        ),
        "per_account_write_hourly": RateLimitConfig(
            enabled=True, requests=write_hourly_requests, window=3600
        ),
        "per_account_read": RateLimitConfig(
            enabled=True, requests=read_requests, window=60
        ),
        "per_account_read_hourly": RateLimitConfig(
            enabled=True, requests=read_hourly_requests, window=3600
        ),
    }
    if omit_read_limits:
        del limits["per_account_read"]
        del limits["per_account_read_hourly"]
    elif omit_read_hourly_only:
        del limits["per_account_read_hourly"]
    settings.rate_limits = limits
    return settings


def _app(redis_client):
    auth_service = TokenIsAccountAuthService(slack={SLACK_ACCOUNT})
    return SimpleNamespace(
        state=SimpleNamespace(redis_client=redis_client, auth_service=auth_service)
    )


def _request(
    app, client, *, method="GET", path=CHEAP_READ_PATH, account="acct-1", headers=()
):
    """Build a Starlette Request with the given method, path and account."""
    hdrs = [(b"host", b"testserver")]
    if account:
        hdrs.append((b"authorization", f"Bearer {account}".encode()))
    hdrs.extend((name.lower().encode(), value.encode()) for name, value in headers)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdrs,
        "app": app,
        "client": client,
    }
    return Request(scope)


async def _ok_response(request):
    return PlainTextResponse("ok")


def _middleware(settings, redis):
    mw = RateLimitMiddleware(_ok_response, settings)
    return mw, _app(redis), _unique_client()


# ---------------------------------------------------------------------------
# The split: cheap reads do not touch the write buckets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cheap_reads_do_not_consume_the_write_per_minute_bucket():
    mw, app, client = _middleware(
        _settings(costly_requests=2), fakeredis_aio.FakeRedis()
    )

    for i in range(10):
        resp = await mw.dispatch(_request(app, client), _ok_response)
        assert resp.status_code == 200, f"read #{i + 1} charged to per_account_costly"


@pytest.mark.asyncio
async def test_cheap_reads_do_not_consume_the_write_hourly_bucket():
    """The regression the first fix left behind.

    Exempting reads from the per-minute bucket alone still charged them to the
    shared hourly one, so a read burst locked the account out for up to an hour.
    """
    mw, app, client = _middleware(
        _settings(costly_hourly_requests=2), fakeredis_aio.FakeRedis()
    )

    for i in range(10):
        resp = await mw.dispatch(_request(app, client), _ok_response)
        assert (
            resp.status_code == 200
        ), f"read #{i + 1} charged to per_account_costly_hourly"


@pytest.mark.asyncio
async def test_a_read_burst_does_not_refuse_the_next_write():
    """The property the user reported, stated end to end.

    Both write buckets are set to exactly one request, so if a read charged
    either of them the POST that follows would be refused.
    """
    mw, app, client = _middleware(
        _settings(costly_requests=1, costly_hourly_requests=1),
        fakeredis_aio.FakeRedis(),
    )

    for _ in range(50):
        resp = await mw.dispatch(_request(app, client), _ok_response)
        assert resp.status_code == 200

    resp = await mw.dispatch(
        _request(app, client, method="POST", path=WRITE_PATH), _ok_response
    )
    assert resp.status_code == 200, "a read burst consumed the turn quota"


# ---------------------------------------------------------------------------
# The split is a limit, not an exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cheap_reads_are_bounded_by_the_read_per_minute_bucket():
    mw, app, client = _middleware(_settings(read_requests=3), fakeredis_aio.FakeRedis())

    for _ in range(3):
        assert (
            await mw.dispatch(_request(app, client), _ok_response)
        ).status_code == 200

    resp = await mw.dispatch(_request(app, client), _ok_response)
    assert resp.status_code == 429, "reads are not bounded by per_account_read"
    assert resp.headers["X-RateLimit-Limit"] == "3"
    assert (
        int(resp.headers["Retry-After"]) <= 60
    ), "a per-minute read refusal must not hand back an hour-long wait"


@pytest.mark.asyncio
async def test_cheap_reads_are_bounded_by_the_read_hourly_bucket():
    mw, app, client = _middleware(
        _settings(read_hourly_requests=3), fakeredis_aio.FakeRedis()
    )

    for _ in range(3):
        assert (
            await mw.dispatch(_request(app, client), _ok_response)
        ).status_code == 200

    resp = await mw.dispatch(_request(app, client), _ok_response)
    assert resp.status_code == 429, "reads are not bounded by per_account_read_hourly"
    assert resp.headers["X-RateLimit-Limit"] == "3"


@pytest.mark.asyncio
async def test_cheap_reads_are_bounded_by_the_global_limit():
    mw, app, client = _middleware(
        _settings(global_requests=3), fakeredis_aio.FakeRedis()
    )

    for _ in range(3):
        assert (
            await mw.dispatch(_request(app, client), _ok_response)
        ).status_code == 200

    resp = await mw.dispatch(_request(app, client), _ok_response)
    assert resp.status_code == 429, "reads escaped the global limit"


@pytest.mark.asyncio
async def test_exhausting_the_read_bucket_leaves_writes_alone():
    """The converse of the burst test: refusing reads must not refuse turns."""
    mw, app, client = _middleware(_settings(read_requests=2), fakeredis_aio.FakeRedis())

    for _ in range(2):
        await mw.dispatch(_request(app, client), _ok_response)
    assert (await mw.dispatch(_request(app, client), _ok_response)).status_code == 429

    resp = await mw.dispatch(
        _request(app, client, method="POST", path=WRITE_PATH), _ok_response
    )
    assert resp.status_code == 200, "a read lockout spilled onto writes"


# ---------------------------------------------------------------------------
# Writes: costly work on the strict buckets, the rest on their own
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_costly_writes_consume_the_costly_per_minute_bucket():
    mw, app, client = _middleware(
        _settings(costly_requests=2), fakeredis_aio.FakeRedis()
    )

    for i in range(2):
        resp = await mw.dispatch(
            _request(app, client, method="POST", path=WRITE_PATH), _ok_response
        )
        assert resp.status_code == 200, f"POST #{i + 1} should succeed"

    resp = await mw.dispatch(
        _request(app, client, method="POST", path=WRITE_PATH), _ok_response
    )
    assert resp.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_other_write_verbs_consume_the_write_bucket(method):
    mw, app, client = _middleware(
        _settings(write_requests=1), fakeredis_aio.FakeRedis()
    )
    account = f"acct-{method}"

    resp = await mw.dispatch(
        _request(app, client, method=method, path=ORDINARY_WRITE_PATH, account=account),
        _ok_response,
    )
    assert resp.status_code == 200, f"first {method} should succeed"

    resp = await mw.dispatch(
        _request(app, client, method=method, path=ORDINARY_WRITE_PATH, account=account),
        _ok_response,
    )
    assert resp.status_code == 429, f"second {method} should be refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
async def test_head_and_options_are_cheap_reads(method):
    mw, app, client = _middleware(
        _settings(costly_requests=1), fakeredis_aio.FakeRedis()
    )

    for _ in range(5):
        resp = await mw.dispatch(_request(app, client, method=method), _ok_response)
        assert resp.status_code == 200, f"{method} charged to per_account_costly"


# ---------------------------------------------------------------------------
# Cost, not verb: embedding-backed GETs stay on the strict buckets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", EXPENSIVE_READ_PATHS)
async def test_expensive_reads_consume_the_write_bucket(path):
    """These GETs run a query embedding and a vector search per call.

    Metering them as cheap reads would raise their ceiling from the
    strict bucket to the roomiest limit in the system.
    """
    mw, app, client = _middleware(
        _settings(costly_requests=2), fakeredis_aio.FakeRedis()
    )

    for _ in range(2):
        resp = await mw.dispatch(_request(app, client, path=path), _ok_response)
        assert resp.status_code == 200

    resp = await mw.dispatch(_request(app, client, path=path), _ok_response)
    assert resp.status_code == 429, f"{path} was metered as a cheap read"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", EXPENSIVE_READ_PATHS)
async def test_expensive_reads_do_not_consume_the_read_bucket(path):
    """A request is charged to one pair of buckets, not to both."""
    mw, app, client = _middleware(_settings(read_requests=1), fakeredis_aio.FakeRedis())

    for _ in range(5):
        resp = await mw.dispatch(_request(app, client, path=path), _ok_response)
        assert resp.status_code == 200, f"{path} was also charged to per_account_read"


@pytest.mark.asyncio
async def test_sibling_paths_of_an_expensive_read_stay_cheap():
    """The patterns are anchored, so neither classification leaks by prefix."""
    mw, app, client = _middleware(
        _settings(costly_requests=1), fakeredis_aio.FakeRedis()
    )

    neighbours = (
        "/api/v1/cases/case-123/report-recommendations/history",
        "/api/v1/cases/case-123/reports",
        "/api/v1/knowledge/documents/doc-9",
    )
    for path in neighbours:
        for _ in range(3):
            resp = await mw.dispatch(_request(app, client, path=path), _ok_response)
            assert resp.status_code == 200, f"{path} was misread as expensive"


# ---------------------------------------------------------------------------
# A missing read bucket narrows; it never widens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_absent_read_buckets_fall_back_to_the_write_buckets():
    """``check_rate_limit`` allows anything it holds no config for.

    So routing reads to an unconfigured bucket would not meter them at all. A
    settings object written before the split must lose the roomier quota, not
    gain an unlimited one.
    """
    mw, app, client = _middleware(
        _settings(write_requests=2, omit_read_limits=True), fakeredis_aio.FakeRedis()
    )

    for _ in range(2):
        assert (
            await mw.dispatch(_request(app, client), _ok_response)
        ).status_code == 200

    resp = await mw.dispatch(_request(app, client), _ok_response)
    assert (
        resp.status_code == 429
    ), "reads went unmetered with no read bucket configured"


@pytest.mark.asyncio
async def test_a_half_configured_read_split_is_refused(caplog):
    """The per-minute read bucket without its hourly partner is the worst shape.

    It would cap a read flood at "whatever ``global`` allows" for a whole hour,
    so the split is refused outright rather than half-applied.
    """
    with caplog.at_level(logging.ERROR):
        mw, app, client = _middleware(
            _settings(write_hourly_requests=2, omit_read_hourly_only=True),
            fakeredis_aio.FakeRedis(),
        )

    assert any(
        "a partial configuration for per_account_read" in record.getMessage()
        for record in caplog.records
    ), "a half-configured split was applied silently"

    for _ in range(2):
        assert (
            await mw.dispatch(_request(app, client), _ok_response)
        ).status_code == 200

    resp = await mw.dispatch(_request(app, client), _ok_response)
    assert resp.status_code == 429, "reads escaped both hourly buckets"


@pytest.mark.parametrize("missing", ["per_account_write", "per_account_costly_slack"])
@pytest.mark.asyncio
async def test_an_absent_pair_falls_back_to_the_costly_buckets(missing):
    settings = _settings(costly_requests=2)
    del settings.rate_limits[missing]
    del settings.rate_limits[f"{missing}_hourly"]
    mw, app, client = _middleware(settings, fakeredis_aio.FakeRedis())

    slack = missing == "per_account_costly_slack"
    request = {
        "method": "POST" if slack else "PUT",
        "path": WRITE_PATH if slack else ORDINARY_WRITE_PATH,
        "account": SLACK_ACCOUNT if slack else "acct-1",
    }
    statuses = [
        (await mw.dispatch(_request(app, client, **request), _ok_response)).status_code
        for _ in range(3)
    ]
    assert statuses == [200, 200, 429]


@pytest.mark.asyncio
async def test_an_absent_slack_write_pair_falls_back_to_the_ordinary_one():
    settings = _settings(write_requests=2, costly_requests=1)
    del settings.rate_limits["per_account_write_slack"]
    del settings.rate_limits["per_account_write_slack_hourly"]
    mw, app, client = _middleware(settings, fakeredis_aio.FakeRedis())

    request = {"method": "PUT", "path": ORDINARY_WRITE_PATH, "account": SLACK_ACCOUNT}
    responses = [
        await mw.dispatch(_request(app, client, **request), _ok_response)
        for _ in range(3)
    ]
    assert [r.status_code for r in responses] == [200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_write"


@pytest.mark.asyncio
async def test_an_absent_address_pair_falls_back_to_the_costly_limits():
    settings = _settings(costly_requests=2)
    del settings.rate_limits["per_address_costly"]
    del settings.rate_limits["per_address_costly_hourly"]
    mw, app, client = _middleware(settings, fakeredis_aio.FakeRedis())

    request = {"method": "POST", "path": SEARCH_PATH, "account": None}
    statuses = [
        (await mw.dispatch(_request(app, client, **request), _ok_response)).status_code
        for _ in range(3)
    ]
    assert statuses == [200, 200, 429]


# ---------------------------------------------------------------------------
# Costly work and ordinary writes are separate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first, then",
    [
        (("POST", WRITE_PATH), ("PUT", ORDINARY_WRITE_PATH)),
        (("PUT", ORDINARY_WRITE_PATH), ("POST", WRITE_PATH)),
    ],
    ids=["costly-then-write", "write-then-costly"],
)
async def test_exhausting_one_kind_of_write_leaves_the_other_alone(first, then):
    mw, app, client = _middleware(
        _settings(costly_requests=1, write_requests=1), fakeredis_aio.FakeRedis()
    )

    async def send(method, path):
        request = _request(app, client, method=method, path=path)
        return (await mw.dispatch(request, _ok_response)).status_code

    assert [await send(*first), await send(*first)] == [200, 429]
    assert await send(*then) == 200


# ---------------------------------------------------------------------------
# Whose allowance it is
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_account_has_its_own_allowance():
    mw, app, client = _middleware(
        _settings(costly_requests=1), fakeredis_aio.FakeRedis()
    )

    async def send(account):
        request = _request(app, client, method="POST", path=WRITE_PATH, account=account)
        return (await mw.dispatch(request, _ok_response)).status_code

    assert [await send("acct-a"), await send("acct-a")] == [200, 429]
    assert await send("acct-b") == 200


@pytest.mark.asyncio
async def test_a_slack_service_account_has_its_own_costly_allowance():
    mw, app, client = _middleware(
        _settings(costly_requests=1, slack_requests=3), fakeredis_aio.FakeRedis()
    )

    responses = [
        await mw.dispatch(
            _request(
                app, client, method="POST", path=WRITE_PATH, account=SLACK_ACCOUNT
            ),
            _ok_response,
        )
        for _ in range(4)
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_costly_slack"


@pytest.mark.asyncio
async def test_a_slack_service_account_has_its_own_write_allowance():
    mw, app, client = _middleware(
        _settings(write_requests=1, slack_write_requests=3), fakeredis_aio.FakeRedis()
    )

    async def send(account):
        request = _request(
            app, client, method="PUT", path=ORDINARY_WRITE_PATH, account=account
        )
        return await mw.dispatch(request, _ok_response)

    responses = [await send(SLACK_ACCOUNT) for _ in range(4)]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_write_slack"
    assert [(await send("acct-1")).status_code for _ in range(2)] == [200, 429]


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [None, "invalid-token"])
@pytest.mark.parametrize("path", [SEARCH_PATH, SEARCH_PATH + "/"])
async def test_a_search_naming_no_account_is_charged_to_the_address(account, path):
    mw, app, client = _middleware(
        _settings(address_costly_requests=2), fakeredis_aio.FakeRedis()
    )

    async def search(account, client=client):
        request = _request(app, client, method="POST", path=path, account=account)
        return await mw.dispatch(request, _ok_response)

    responses = [await search(account) for _ in range(3)]
    assert [r.status_code for r in responses] == [200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_address_costly"
    # Another address, and an account on this one, have allowances of their own.
    assert (await search(account, _unique_client())).status_code == 200
    assert (await search("acct-1")).status_code == 200


@pytest.mark.asyncio
async def test_a_signed_in_search_does_not_draw_on_the_address():
    mw, app, client = _middleware(
        _settings(address_costly_requests=1), fakeredis_aio.FakeRedis()
    )

    async def search(account):
        request = _request(
            app, client, method="POST", path=SEARCH_PATH, account=account
        )
        return (await mw.dispatch(request, _ok_response)).status_code

    assert [await search("acct-1") for _ in range(3)] == [200] * 3
    assert [await search(None) for _ in range(2)] == [200, 429]


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [None, "invalid-token"])
async def test_a_request_naming_no_account_is_held_to_the_global_limit(account):
    """On a route that answers it 401: the client has to see that 401."""
    mw, app, client = _middleware(
        _settings(global_requests=3, costly_requests=1, address_costly_requests=1),
        fakeredis_aio.FakeRedis(),
    )

    responses = [
        await mw.dispatch(
            _request(app, client, method="POST", path=WRITE_PATH, account=account),
            _ok_response,
        )
        for _ in range(4)
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "global"


@pytest.mark.parametrize(
    "header, token",
    [
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("BEARER   abc ", "abc"),
        ("Basic abc", None),
        ("Bearer", None),
        ("Bearer  ", None),
        ("", None),
        (None, None),
    ],
)
def test_the_token_is_read_as_the_routes_read_it(header, token):
    from faultmaven.api.middleware.rate_limiting import _bearer_token

    assert _bearer_token(header) == token


# ---------------------------------------------------------------------------
# The shipped presets
# ---------------------------------------------------------------------------

_PAIRS = (
    "per_account_costly",
    "per_account_costly_slack",
    "per_account_write",
    "per_account_write_slack",
    "per_account_read",
    "per_address_costly",
)


@pytest.mark.parametrize(
    "loader",
    [
        "get_development_protection_settings",
        "get_production_protection_settings",
        "ProtectionSettings",
    ],
)
def test_every_preset_configures_every_pair(loader):
    """A preset that omits a pair charges its requests to a tighter one."""
    import faultmaven.config.protection as protection_config

    limits = getattr(protection_config, loader)().rate_limits

    for name in _PAIRS:
        assert limits[name].window == 60, f"{loader}: {name}"
        assert limits[f"{name}_hourly"].window == 3600, f"{loader}: {name}"
    for roomier in _PAIRS[1:-1]:
        for suffix in ("", "_hourly"):
            assert (
                limits[roomier + suffix].requests
                > limits["per_account_costly" + suffix].requests
            ), f"{loader} gives {roomier}{suffix} no more room than costly work"
    for suffix in ("", "_hourly"):
        # Two writes open a thread and run its turn, and asking again is a third.
        assert (
            limits["per_account_write_slack" + suffix].requests
            >= 3 * limits["per_account_costly_slack" + suffix].requests
        ), f"{loader}: a Slack workspace runs out of writes before costly work"


def test_the_hardened_presets_starting_limits():
    from faultmaven.config.protection import get_production_protection_settings

    limits = get_production_protection_settings().rate_limits
    assert {
        name: (limits[name].requests, limits[f"{name}_hourly"].requests)
        for name in _PAIRS
    } == {
        "per_account_costly": (10, 60),
        "per_account_costly_slack": (60, 600),
        "per_account_write": (60, 600),
        "per_account_write_slack": (300, 3000),
        "per_account_read": (120, 1200),
        "per_address_costly": (10, 60),
    }
