"""What a turn sent under an ``Idempotency-Key`` is charged by the rate limiter.

The limiter counts it as an ordinary write and the turn route settles the costly
charge if the turn runs (``infrastructure/protection/deferred_charge``). Driven
through ``test_turn_receipt_1888``'s world, the real route, services and receipts,
with ``RateLimitMiddleware`` in front.
"""

import pytest

from faultmaven.api.middleware.rate_limiting import RateLimitMiddleware
from faultmaven.config.idempotency_key import IDEMPOTENCY_REPLAYED_HEADER
from faultmaven.config.protection import get_production_protection_settings
from faultmaven.models.protection import LimitType, RateLimitConfig
from tests.unit.modules.case.test_turn_receipt_1888 import (  # noqa: F401
    KEY,
    OWNER,
    QUERY,
    TURNS,
    _investigating_case,
    world,
)
from tests.utils import TokenIsAccountAuthService

pytestmark = pytest.mark.unit


@pytest.fixture
async def limited(world):  # noqa: F811
    """``world`` behind the limiter. Call it to set limits and get ``post``."""
    await world.seed(_investigating_case())

    def _limit(*, slack=(), fail_open=True, omit=(), **requests):
        settings = get_production_protection_settings()
        settings.fail_open_on_redis_error = fail_open
        for name, limit in requests.items():
            settings.rate_limits[name] = RateLimitConfig(
                enabled=True,
                requests=limit,
                window=3600 if name.endswith("_hourly") else 60,
            )
        for name in omit:
            del settings.rate_limits[name]
        world.app.state.auth_service = TokenIsAccountAuthService(slack=slack)
        world.app.add_middleware(RateLimitMiddleware, settings=settings)

        async def post(key=KEY):
            headers = {"Authorization": f"Bearer {OWNER}"}
            if key:
                headers["Idempotency-Key"] = key
            return await world.client.post(TURNS, data=QUERY, headers=headers)

        return post

    return _limit


async def _counts(world):  # noqa: F811
    """Requests counted against the account, per minute, by bucket."""
    counts = {}
    async for key in world.redis.scan_iter(f"*:{OWNER}"):
        for limit_type in LimitType:
            if f":{limit_type.value}:" in key and "hourly" not in key:
                counts[limit_type.value] = await world.redis.zcard(key)
    return counts


async def test_a_turn_is_charged_as_costly_once_however_often_it_is_asked(
    world, limited  # noqa: F811
):
    post = limited(per_account_costly=1)

    responses = [await post() for _ in range(5)]

    assert [r.status_code for r in responses] == [200] * 5
    assert [IDEMPOTENCY_REPLAYED_HEADER in r.headers for r in responses] == (
        [False] + [True] * 4
    )
    assert await _counts(world) == {"per_account_costly": 1, "per_account_write": 5}
    # The next turn is another run, and the allowance is spent.
    refused = await post(key="opt_msg_1759900000000_2")
    assert refused.status_code == 429
    assert refused.headers["X-RateLimit-Policy"] == "per_account_costly"
    assert world.generate.await_count == 1


async def test_the_turn_advertises_the_limit_it_was_charged_to(limited):
    response = await limited(per_account_costly=3)()

    assert response.headers["X-RateLimit-Policy"] == "per_account_costly"
    assert response.headers["X-RateLimit-Remaining"] == "2"


async def test_asking_again_is_itself_limited(limited):
    post = limited(per_account_write=3)

    responses = [await post() for _ in range(4)]

    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert responses[-1].headers["X-RateLimit-Policy"] == "per_account_write"


async def test_a_refused_turn_runs_nothing_and_can_be_sent_again(
    world, limited  # noqa: F811
):
    """The refusal gives the turn's claim up: the next ask is not "in progress"."""
    post = limited(per_account_costly=1)
    assert (await post(key="opt_msg_1759900000000_9")).status_code == 200

    assert [(await post()).status_code for _ in range(2)] == [429, 429]

    assert world.generate.await_count == 1
    await world.redis.delete(
        *[k async for k in world.redis.scan_iter("*per_account_costly*")]
    )
    assert (await post()).status_code == 200


@pytest.mark.parametrize("key", [None, "short"], ids=["no-key", "invalid-key"])
async def test_a_turn_without_a_valid_key_is_charged_before_the_route(
    world, limited, key  # noqa: F811
):
    await limited()(key=key)

    assert await _counts(world) == {"per_account_costly": 1}


async def test_a_slack_workspaces_turn_draws_on_its_own_costly_allowance(
    world, limited  # noqa: F811
):
    await limited(slack=(OWNER,))()

    assert await _counts(world) == {
        "per_account_costly_slack": 1,
        "per_account_write": 1,
    }


async def test_with_no_write_pair_a_turn_is_charged_once(world, limited):  # noqa: F811
    post = limited(omit=("per_account_write", "per_account_write_hourly"))

    assert (await post()).status_code == 200

    assert await _counts(world) == {"per_account_costly": 1}


@pytest.mark.parametrize("fail_open, status", [(True, 200), (False, 503)])
async def test_a_failed_check_at_the_route_follows_the_deployments_policy(
    world, limited, monkeypatch, fail_open, status  # noqa: F811
):
    real = RateLimitMiddleware._enforce

    async def _enforce(self, specs):
        if specs[0].limit_type is LimitType.PER_ACCOUNT_COSTLY:
            raise ConnectionError("redis went away")
        return await real(self, specs)

    monkeypatch.setattr(RateLimitMiddleware, "_enforce", _enforce)

    response = await limited(fail_open=fail_open)()

    assert response.status_code == status
    assert world.generate.await_count == (1 if status == 200 else 0)
    if status == 503:
        assert response.json()["error"] == "service_unavailable"
