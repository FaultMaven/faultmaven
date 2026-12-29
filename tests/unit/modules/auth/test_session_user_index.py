"""The per-user session index, on FakeRedis: the per-user limit applies (#2297).

``RedisSessionStore.list_sessions()`` was a stub returning ``[]``, so
``AuthSessionService``'s ``max_sessions_per_user`` counted nothing and limited
nothing. The store now keeps one set per user, ``sessions:user:<user_id>``,
written in the same script as the session and pruned on read of every member
whose session key is gone.

Each test asserts a live session in the listing as its positive control, so
none of them holds for a store that lists nothing. The same behaviours run
against a real Redis in ``tests/integration/test_real_redis_stores.py``.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import fakeredis
import fakeredis.aioredis as fakeredis_aio
import pytest

from faultmaven.models.common import SessionContext
from faultmaven.modules.auth.domain.services.auth_session_service import (
    AuthSessionService,
)
from faultmaven.modules.auth.infrastructure.stores.redis_session_store import (
    RedisSessionStore,
)

pytestmark = [pytest.mark.unit, pytest.mark.session]

LIMIT = 3


@pytest.fixture
async def redis():
    client = fakeredis_aio.FakeRedis(
        server=fakeredis.FakeServer(), decode_responses=True
    )
    yield client
    await client.aclose()


#: The session TTL the fixtures' store is built with: the setting's default.
TTL_SECONDS = 1800


@pytest.fixture
def store(redis):
    return RedisSessionStore(redis, session_ttl_seconds=TTL_SECONDS)


@pytest.fixture
def service(store):
    return AuthSessionService(session_store=store, max_sessions_per_user=LIMIT)


async def _ids(service, user_id):
    return [s.session_id for s in await service.list_sessions(user_id)]


def _index_key(user_id):
    """The documented key of a user's index (the store's ``user_index_prefix``)."""
    return f"sessions:user:{user_id}"


async def _indexed(redis, user_id):
    return await redis.smembers(_index_key(user_id))


async def test_one_session_over_the_limit_evicts_the_oldest(service, redis):
    created = []
    for _ in range(LIMIT + 1):
        session, resumed = await service.create_session("user-a")
        assert resumed is False
        created.append(session.session_id)

    assert await _ids(service, "user-a") == created[1:]
    assert await service.get_session(created[0]) is None
    assert await _indexed(redis, "user-a") == set(created[1:])


async def test_a_user_already_over_the_limit_converges_on_the_next_create(
    service, store
):
    """Over the limit already, as concurrent creates, a lowered limit or older
    sessions joining the index on a later write leave a user: one create
    brings them back to the limit, not to one fewer than they had."""
    now = datetime.now(timezone.utc)
    seeded = [f"seeded-{i}" for i in range(LIMIT + 2)]
    for age, session_id in zip(range(len(seeded), 0, -1), seeded):
        moment = now - timedelta(minutes=age)
        await store.save(
            SessionContext(
                session_id=session_id,
                user_id="user-a",
                created_at=moment,
                last_activity=moment,
            )
        )

    newest, _ = await service.create_session("user-a")

    assert await _ids(service, "user-a") == [*seeded[-(LIMIT - 1) :], newest.session_id]


async def test_an_unreadable_session_record_is_skipped_not_fatal(service, redis):
    good, _ = await service.create_session("user-a")
    for session_id, created_at in (("bad-null", None), ("bad-number", 12345)):
        record = {
            "session_id": session_id,
            "user_id": "user-a",
            "created_at": created_at,
            "last_activity": created_at,
        }
        await redis.set(f"session:{session_id}", json.dumps(record), ex=60)
        await redis.sadd(_index_key("user-a"), session_id)

    assert await _ids(service, "user-a") == [good.session_id]

    again, _ = await service.create_session("user-a")
    assert await _ids(service, "user-a") == [good.session_id, again.session_id]


async def test_the_listing_holds_only_that_users_live_sessions(service):
    a1, _ = await service.create_session("user-a")
    b1, _ = await service.create_session("user-b")
    a2, _ = await service.create_session("user-a")

    assert await _ids(service, "user-a") == [a1.session_id, a2.session_id]
    assert await _ids(service, "user-b") == [b1.session_id]
    assert await _ids(service, "user-c") == []


async def test_one_users_limit_leaves_another_users_sessions(service, redis):
    other, _ = await service.create_session("user-b")
    for _ in range(LIMIT + 1):
        await service.create_session("user-a")

    assert len(await _ids(service, "user-a")) == LIMIT
    assert await _ids(service, "user-b") == [other.session_id]
    assert await _indexed(redis, "user-b") == {other.session_id}


async def test_a_deleted_session_leaves_the_index(service, redis):
    gone, _ = await service.create_session("user-a")
    kept, _ = await service.create_session("user-a")

    assert await service.delete_session(gone.session_id) is True

    assert await _ids(service, "user-a") == [kept.session_id]
    assert await _indexed(redis, "user-a") == {kept.session_id}


async def test_an_expired_session_leaves_the_index(service, redis, store):
    lapsed, _ = await service.create_session("user-a")
    kept, _ = await service.create_session("user-a")

    # The session key's own TTL lapses; Redis tells the index nothing.
    await redis.pexpire(f"{store.prefix}{lapsed.session_id}", 1)
    await asyncio.sleep(0.05)

    assert await _ids(service, "user-a") == [kept.session_id]
    # The read pruned it, so the next count starts from the live set.
    assert await _indexed(redis, "user-a") == {kept.session_id}


async def test_the_index_ttl_follows_its_longest_lived_member(service, redis, store):
    first, _ = await service.create_session("user-a")
    index_key = _index_key("user-a")
    # The index first: both expire at one instant, so the later read is lower.
    index_ttl = await redis.pttl(index_key)
    session_ttl = await redis.pttl(f"{store.prefix}{first.session_id}")

    assert 0 < session_ttl <= index_ttl <= TTL_SECONDS * 1000

    # A shorter-lived session does not shorten the index under a longer one.
    shorter = AuthSessionService(
        session_store=RedisSessionStore(redis, session_ttl_seconds=60),
        max_sessions_per_user=LIMIT,
    )
    await shorter.create_session("user-a")
    assert await redis.ttl(index_key) > 60


async def test_the_index_lapses_with_its_last_session(redis):
    service = AuthSessionService(
        session_store=RedisSessionStore(redis, session_ttl_seconds=1),
        max_sessions_per_user=LIMIT,
    )
    session, _ = await service.create_session("user-a")
    index_key = _index_key("user-a")

    assert await redis.exists(index_key) == 1
    assert await _ids(service, "user-a") == [session.session_id]

    await asyncio.sleep(1.1)

    assert await redis.exists(index_key) == 0
    assert await _ids(service, "user-a") == []


def test_the_limit_is_set_by_its_session_variable_and_is_at_least_one(monkeypatch):
    """``SESSION_MAX_SESSIONS_PER_USER`` names the limit, like the other session
    settings, and below one is refused: at 0 every create would fail."""
    from pydantic import ValidationError

    from faultmaven.config.settings import SessionSettings

    monkeypatch.setenv("SESSION_MAX_SESSIONS_PER_USER", "4")
    assert SessionSettings().max_sessions_per_user == 4

    monkeypatch.setenv("SESSION_MAX_SESSIONS_PER_USER", "0")
    with pytest.raises(ValidationError, match="max_sessions_per_user|SESSION_MAX"):
        SessionSettings()


async def _every_key(redis):
    return {key: await redis.type(key) for key in await redis.keys("*")}


@pytest.mark.parametrize("decoded", [True, False], ids=["str", "bytes"])
async def test_erasing_a_user_leaves_nothing_of_it_and_all_of_its_neighbours(decoded):
    """#3569: what ``list_sessions`` skips goes too, a record it cannot read and
    one written before the index existed. The neighbours' ids share a prefix."""
    server = fakeredis.FakeServer()
    redis = fakeredis_aio.FakeRedis(server=server, decode_responses=True)
    store = RedisSessionStore(
        fakeredis_aio.FakeRedis(server=server, decode_responses=decoded),
        session_ttl_seconds=TTL_SECONDS,
    )
    service = AuthSessionService(session_store=store, max_sessions_per_user=LIMIT)

    async def everything_of(user_id):
        session, _ = await service.create_session(user_id, client_id="laptop")
        await store.set(f"session:{session.session_id}:current_case_id", "case_a")
        await store.increment_counter(f"case_seq:{user_id}:261229", ttl=60)
        return session.session_id

    for neighbour in ("user-aa", "user-*", "user"):
        await everything_of(neighbour)
    theirs, _ = await service.create_session("user-b")
    # A stale entry: the index names it, the record says whose it is.
    before = await _every_key(redis)
    await redis.sadd(_index_key("user-a"), theirs.session_id)
    await everything_of("user-a")
    await redis.set("session:unreadable", "{", ex=60)
    await redis.sadd(_index_key("user-a"), "unreadable", "lapsed")
    old = {"session_id": "old", "user_id": "user-a", "created_at": None}
    await redis.set("session:old", json.dumps(old), ex=60)
    added = len(await _every_key(redis)) - len(before)

    assert await store.erase_user("user-a") == added == 7
    assert await _every_key(redis) == before
    assert await store.erase_user("user-a") == 0
    with pytest.raises(ValueError):
        await store.erase_user("")
