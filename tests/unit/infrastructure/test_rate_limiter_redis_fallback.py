"""The rate limiter degrades loudly rather than switching itself off.

``RedisRateLimiter.initialize`` runs lazily on the first request — long after
the boot gate that raises ``RedisUnavailableError`` could have failed the boot.
Letting that refusal propagate here leaves ``_redis`` None and
``check_rate_limit`` failing open: no rate limiting at all, which is strictly
worse than the per-replica limiting an in-process FakeRedis gives. So the
limiter catches that one error, logs it at ERROR and keeps limiting.

The refusal is produced by the REAL factory (a cloud settings object plus a
``redis`` module that cannot construct a client), not by a stubbed raise, so
this pins the actual wiring between the two.
"""

import logging
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis import TcpFakeServer
from starlette.requests import Request
from starlette.responses import PlainTextResponse

import faultmaven.infrastructure.redis_client as rc
from faultmaven.api.middleware.rate_limiting import RateLimitMiddleware
from faultmaven.config.protection import get_development_protection_settings
from faultmaven.config.settings import (
    DatabaseSettings,
    DeploymentMode,
    FaultMavenSettings,
)
from faultmaven.infrastructure.protection.rate_limiter import (
    CHECK_FAILURE_DEMOTION_THRESHOLD,
    RateLimitSpec,
    RedisRateLimiter,
)
from faultmaven.infrastructure.redis_client import is_fakeredis
from faultmaven.models.protection import LimitType, RateLimitConfig

pytestmark = pytest.mark.unit

_REDIS_URL = "redis://:s3cr3t@redis.internal:6379/0"


class _UnconstructableRedisModule:
    """Stand-in for ``redis.asyncio`` on a host that cannot reach Redis."""

    def Redis(self, **kwargs):  # noqa: N802 - mirrors the redis API
        raise ConnectionError("connection refused")

    def from_url(self, url, **kwargs):
        raise ConnectionError("connection refused")


@pytest.fixture(autouse=True)
def _reset_fakeredis_singleton():
    rc.reset_fakeredis_client()
    yield
    rc.reset_fakeredis_client()


@pytest.fixture
def cloud_without_redis(monkeypatch):
    settings = FaultMavenSettings(_env_file=None)
    settings.deployment_mode = DeploymentMode.CLOUD
    settings.database = DatabaseSettings(_env_file=None, redis_url=_REDIS_URL)
    monkeypatch.setattr("faultmaven.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(rc, "redis", _UnconstructableRedisModule())
    monkeypatch.setattr(rc, "REDIS_AVAILABLE", True)
    return settings


async def test_cloud_redis_refusal_leaves_the_limiter_limiting(
    cloud_without_redis, caplog
):
    limiter = RedisRateLimiter(redis_url=_REDIS_URL)

    with caplog.at_level(logging.ERROR):
        await limiter.initialize()  # must not raise on the request path

    assert limiter._redis is not None, "fail-open: rate limiting would be OFF"
    assert is_fakeredis(limiter._redis)

    messages = [r.getMessage() for r in caplog.records]
    assert any("FakeRedis" in m for m in messages), messages
    # Loud, but never at the cost of the credential.
    assert not any("s3cr3t" in m for m in messages), messages


@pytest.fixture
async def dying_redis(monkeypatch):
    """Standalone, on a server that answered at startup: its URL, the shared
    client, and what makes it go away."""
    server = TcpFakeServer(("127.0.0.1", 0))
    # The library closes each connection in a thread no test waits for.
    server.daemon_threads, server.block_on_close = True, False
    Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    settings = FaultMavenSettings(_env_file=None)
    settings.database = DatabaseSettings(
        _env_file=None, redis_url=f"redis://127.0.0.1:{server.server_address[1]}/0"
    )
    monkeypatch.setattr("faultmaven.config.settings.get_settings", lambda: settings)
    shared = await rc.get_async_redis_client()
    assert not is_fakeredis(shared)

    async def die():
        server.shutdown()
        server.server_close()
        await shared.connection_pool.disconnect()

    yield settings.database.redis_url, shared, die
    await shared.aclose()


async def test_a_redis_that_dies_after_the_start_leaves_the_limiter_limiting(
    dying_redis,
):
    redis_url, shared, die = dying_redis
    spec = RateLimitSpec(key="ip", limit_type=LimitType.GLOBAL)
    limiter = RedisRateLimiter(redis_url=redis_url)
    limiter.configure_limits({"global": RateLimitConfig(requests=1, window=60)})
    await limiter.initialize(client=shared)

    await die()
    for _ in range(CHECK_FAILURE_DEMOTION_THRESHOLD):
        await limiter.check_rate_limits([spec])
    assert limiter.demotion_generation == 1
    await limiter.initialize(client=shared, verify_client=True)

    assert is_fakeredis(limiter._redis) and limiter.is_degraded
    verdicts = [await limiter.check_rate_limits([spec]) for _ in range(2)]
    assert [verdict.allowed for [verdict] in verdicts] == [True, False]


async def test_a_redis_that_dies_after_the_start_is_a_503_when_failing_closed(
    dying_redis, monkeypatch
):
    """Standalone with ``PROTECTION_RATE_LIMIT_FAIL_OPEN=false``: the limiter does
    not adopt the stand-in (``client-protection.md``)."""
    redis_url, shared, die = dying_redis
    monkeypatch.setenv("PROTECTION_RATE_LIMIT_FAIL_OPEN", "false")
    settings = get_development_protection_settings()
    assert settings.fail_open_on_redis_error is False
    middleware = RateLimitMiddleware(app=None, settings=settings, redis_url=redis_url)
    app = SimpleNamespace(state=SimpleNamespace(redis_client=shared))

    async def answer():
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/cases",
            "query_string": b"",
            "headers": [],
            "client": ("10.0.0.1", 1),
            "app": app,
        }
        served = AsyncMock(return_value=PlainTextResponse("served"))
        return (await middleware.dispatch(Request(scope), served)).status_code

    assert await middleware._initialize(Request({"type": "http", "app": app}))
    assert middleware.rate_limiter._redis is shared

    await die()
    # The first are the failed checks that declare the client dead; the rest meet
    # the ladder re-entered.
    answers = [await answer() for _ in range(CHECK_FAILURE_DEMOTION_THRESHOLD + 2)]

    assert middleware.rate_limiter.demotion_generation == 1
    assert not is_fakeredis(middleware.rate_limiter._redis)
    assert answers == [503] * len(answers)
