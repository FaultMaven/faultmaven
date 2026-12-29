"""An enterprise's erasing mark is seen by a move of an account, or waits for it (#3569).

Both writers of ``users.enterprise_id``, and the acceptance of an invitation,
against an UPDATE of the enterprise's row by a second connection. The order is
made by the locks: nothing here sleeps, and only PostgreSQL has them.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from faultmaven.exceptions import ConflictError
from faultmaven.infrastructure.persistence import account_anchor
from faultmaven.infrastructure.persistence.models import EnterpriseModel
from faultmaven.infrastructure.persistence.team_repository import (
    PostgreSQLTeamRepository,
)
from faultmaven.infrastructure.persistence.user_repository import (
    PostgreSQLUserRepository,
)
from faultmaven.models.interfaces_user import AcceptOutcome

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
        reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
    ),
]

MARK = "UPDATE enterprises SET deleting_since = NOW() WHERE enterprise_id = :e"
ANCHOR = "SELECT enterprise_id FROM users WHERE user_id = :u"
SEED = (
    "INSERT INTO enterprises (enterprise_id, name, slug) "
    "VALUES (:a, 'A', :a), (:b, 'B', :b)",
    "INSERT INTO users (user_id, enterprise_id, username, email, display_name, "
    "sso_provider, sso_provider_id) "
    "VALUES (:u, :a, :u, :m, 'Sam Stone', 'workos', :u)",
    # Retired with ``fresh_tenant``, the one anchor the binding's mover moves.
    "UPDATE enterprises SET deleted_at = NOW() WHERE enterprise_id = :a",
    "INSERT INTO sso_personal_enterprises (subject, provider, provider_org_id, "
    "enterprise_id, membership_confirmed, retired_at, retirement_state) "
    "VALUES (:u, 'workos', :u, :a, true, NOW(), 'fresh_tenant')",
    "INSERT INTO teams (team_id, enterprise_id, name) VALUES (:t, :b, 'T')",
    "INSERT INTO team_invitations (invitation_id, enterprise_id, team_id, email, "
    "invited_by, status, created_at, expires_at) "
    "VALUES (:t, :b, :t, :m, :u, 'pending', NOW(), "
    "NOW() + INTERVAL '1 day')",
)


@pytest.fixture
async def world(monkeypatch):
    """An account on enterprise ``a``, and enterprise ``b`` with a team."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    @asynccontextmanager
    async def _session():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(account_anchor, "get_db_session", _session)
    ids = {k: str(uuid.uuid4()) for k in "abut"}
    ids["m"] = f"{ids['u']}@example.com"

    async def sql(statement, **params):
        async with engine.begin() as conn:
            return await conn.execute(text(statement), params)

    async with engine.begin() as conn:
        for statement in SEED:
            wanted = {k: v for k, v in ids.items() if f":{k}" in statement}
            await conn.execute(text(statement), wanted)
    try:
        yield SimpleNamespace(engine=engine, sessions=sessions, sql=sql, **ids)
    finally:
        # Everything seeded goes with its enterprise (ON DELETE CASCADE).
        await sql("DELETE FROM users WHERE user_id = :u", u=ids["u"])
        for e in (ids["a"], ids["b"]):
            await sql("DELETE FROM enterprises WHERE enterprise_id = :e", e=e)
        await engine.dispose()


async def _save(world, before_commit=None) -> bool:
    """The account repository's writer, as every caller but the binding's uses it."""
    async with world.sessions() as session:
        users = PostgreSQLUserRepository(session)
        user = await users.get(world.u)
        user.enterprise_id = world.b
        commit = session.commit

        async def _commit():
            if before_commit:
                await before_commit()
            await commit()

        session.commit = _commit
        try:
            await users.save(user)
        except ConflictError as refused:
            assert refused.conflict_reason == "enterprise_being_erased"
            return False
        return True


async def _with_binding(world, before_commit=None) -> bool:
    async with world.sessions() as session:
        # As ``get_or_create_enterprise`` leaves it: loaded, and referred to.
        held = await session.get(EnterpriseModel, world.b)
        moved = await account_anchor.move_anchor_with_binding(
            session,
            provider="workos",
            provider_user_id=world.u,
            to_enterprise_id=held.enterprise_id,
        )
        if not moved:
            return False
        await session.flush()
        if before_commit:
            await before_commit()
        await session.commit()
        return True


async def _blocked(world, task) -> None:
    """Until a statement of this database waits for a lock on ``enterprises``.
    ``task`` is the one that has to: finishing means it did not wait."""
    waiting = (
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND wait_event_type = 'Lock' AND cardinality(pg_blocking_pids(pid)) > 0 "
        "AND query ILIKE '%enterprises%'"
    )
    while not (await world.sql(waiting)).scalar_one():
        assert not task.done(), "it did not wait for the other transaction's lock"


@pytest.mark.parametrize("marked", ["a", "b"], ids=["it-leaves", "it-enters"])
@pytest.mark.parametrize("move", [_save, _with_binding])
async def test_a_mark_attempted_during_a_move_lands_after_its_commit(
    world, move, marked
):
    marking = None

    async def _mark():
        async with world.engine.begin() as conn:
            await conn.execute(text(MARK), {"e": getattr(world, marked)})
            # What its transaction sees once it has the row.
            return (await conn.execute(text(ANCHOR), {"u": world.u})).scalar_one()

    async def _attempt():
        nonlocal marking
        marking = asyncio.create_task(_mark())
        await _blocked(world, marking)

    assert await move(world, before_commit=_attempt)
    assert await marking == world.b


@pytest.mark.parametrize("marked", ["a", "b"], ids=["it-leaves", "it-enters"])
@pytest.mark.parametrize("move", [_save, _with_binding])
async def test_a_move_waits_for_a_mark_under_way_and_then_refuses(world, move, marked):
    async with world.engine.begin() as conn:
        await conn.execute(text(MARK), {"e": getattr(world, marked)})
        moving = asyncio.create_task(move(world))
        await _blocked(world, moving)

    assert await moving is False
    assert (await world.sql(ANCHOR, u=world.u)).scalar_one() == world.a


@pytest.mark.parametrize("marked", ["a", "b"], ids=["it-leaves", "it-enters"])
async def test_a_mark_set_after_the_movers_own_check_stops_its_write(world, marked):
    """``move_account_anchor`` reads both anchors before it calls the writer."""
    live = "UPDATE enterprises SET deleted_at = NULL WHERE enterprise_id = :e"
    await world.sql(live, e=world.a)

    class _Users:
        async def update(self, user):
            await world.sql(MARK, e=getattr(world, marked))
            async with world.sessions() as session:
                return await PostgreSQLUserRepository(session).update(user)

    async with world.sessions() as session:
        user = await PostgreSQLUserRepository(session).get(world.u)
    moved = await account_anchor.move_account_anchor(
        _Users(),
        user,
        to_enterprise_id=world.b,
        destination_is_personal=False,
        own_live_personal=True,
    )

    assert (moved, user.enterprise_id) == (False, world.a)
    assert (await world.sql(ANCHOR, u=world.u)).scalar_one() == world.a


async def test_an_accept_waits_for_a_fence_under_way_and_then_refuses(world):
    await world.sql(
        "UPDATE users SET enterprise_id = :b WHERE user_id = :u", b=world.b, u=world.u
    )

    async def _accept():
        async with world.sessions() as session:
            return await PostgreSQLTeamRepository(session).accept_invitation(
                world.b, world.t, world.u, "member", datetime.now(UTC)
            )

    async with world.engine.begin() as conn:
        fence = "UPDATE enterprises SET deleted_at = NOW() WHERE enterprise_id = :e"
        await conn.execute(text(fence), {"e": world.b})
        accepting = asyncio.create_task(_accept())
        await _blocked(world, accepting)

    assert await accepting == (AcceptOutcome.ABSENT, None)
    joined = "SELECT count(*) FROM team_members WHERE team_id = :t"
    assert (await world.sql(joined, t=world.t)).scalar_one() == 0
