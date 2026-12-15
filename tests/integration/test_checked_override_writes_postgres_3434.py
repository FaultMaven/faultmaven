"""Two overlapping dashboard saves cannot store what neither was checked for
(#3434), on a real PostgreSQL: the serialization is an advisory lock, which
SQLite has no counterpart of.

Run locally::

    docker run -d -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:16
    export DATABASE_URL=postgresql+asyncpg://postgres:pw@localhost:5432/postgres
    export SKIP_SERVICE_CHECKS=true
    alembic upgrade head
    pytest tests/integration/test_checked_override_writes_postgres_3434.py -v
"""

import asyncio
import os

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.persistence import llm_config_repository as repository

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
        reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
    ),
]

_A, _B = "test_3434_a", "test_3434_b"


class _Refused(Exception):
    pass


def _not_both(stored: dict[str, str]) -> None:
    if _A in stored and _B in stored:
        raise _Refused


async def test_the_second_of_two_overlapping_saves_sees_the_first(monkeypatch):
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    commit = AsyncSession.commit

    async def slow_commit(session):
        # Long enough that, unserialized, both have read before either commits.
        await asyncio.sleep(0.5)
        await commit(session)

    try:
        await repository.delete_overrides([_A, _B])
        monkeypatch.setattr(AsyncSession, "commit", slow_commit)
        results = await asyncio.gather(
            repository.set_overrides({_A: "1"}, check=_not_both),
            repository.set_overrides({_B: "1"}, check=_not_both),
            return_exceptions=True,
        )
        stored = {_A, _B} & set(await repository.get_all_overrides())

        assert sorted(type(r).__name__ for r in results) == ["NoneType", "_Refused"]
        assert len(stored) == 1
    finally:
        await repository.delete_overrides([_A, _B])
        await database.close_database()
