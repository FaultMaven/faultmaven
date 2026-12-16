"""Repository for LLM configuration overrides.

Provides async read/write access to the llm_config_overrides table.
Overrides stored here take precedence over environment variables.
"""

import logging
from datetime import datetime, timezone
from typing import Callable, Collection, Optional

from sqlalchemy import delete, select, text

from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.db_compat import dialect_insert
from faultmaven.infrastructure.persistence.models import ConfigOverrideModel

logger = logging.getLogger(__name__)

#: The PostgreSQL advisory lock a checked write holds (``set_overrides``).
_CHECKED_WRITE_LOCK = 3434_0001


async def get_all_overrides() -> dict[str, str]:
    """Read all config overrides as a key-value dict."""
    async with get_db_session() as session:
        result = await session.execute(
            select(ConfigOverrideModel.key, ConfigOverrideModel.value)
        )
        return {row.key: row.value for row in result}


async def get_override(key: str) -> Optional[str]:
    """Read a single config override value."""
    async with get_db_session() as session:
        result = await session.execute(
            select(ConfigOverrideModel.value).where(ConfigOverrideModel.key == key)
        )
        row = result.scalar_one_or_none()
        return row


async def set_override(
    key: str,
    value: str,
    user_id: Optional[str] = None,
    category: str = "llm",
) -> None:
    """Set a config override (upsert — insert or update).

    A write through this path is, by definition, an explicit admin action, so
    ``source`` is recorded as ``'admin'`` (vs ``'env-seed'``).
    """
    async with get_db_session() as session:
        now = datetime.now(timezone.utc)

        # Use SQLite-compatible upsert
        stmt = dialect_insert(session, ConfigOverrideModel).values(
            key=key,
            value=value,
            category=category,
            source="admin",
            updated_at=now,
            updated_by=user_id,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={
                "value": value,
                "category": category,
                "source": "admin",
                "updated_at": now,
                "updated_by": user_id,
            },
        )
        await session.execute(stmt)
        await session.commit()
        logger.info(
            f"Config override set: {key} (category={category}, by {user_id or 'system'})"
        )


async def _serialize_with_checked_writes(session) -> None:
    """Hold the checked writes' lock to the end of this transaction."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CHECKED_WRITE_LOCK}
        )


async def set_overrides(
    overrides: dict[str, str],
    user_id: Optional[str] = None,
    categories: Optional[dict[str, str]] = None,
    check: Optional[Callable[[dict[str, str], dict[str, str]], None]] = None,
    remove: Collection[str] = (),
) -> dict[str, str]:
    """Remove ``remove`` and set ``overrides``, in one transaction. Returns the
    rows stored before it (read only for a checked write; else empty).

    ``check(before, after)`` is given the stored rows and those the write would
    leave stored, and stores and removes nothing by raising. Checked writes are
    serialized, so two that are each fine alone cannot together store what
    neither check saw (#3434): the lock is held to the commit, and the stored
    rows are read under it.

    ``categories`` optionally maps each key to its category (default 'llm').
    All writes here are explicit admin actions, so ``source='admin'``.
    """
    categories = categories or {}
    before: dict[str, str] = {}
    async with get_db_session() as session:
        if check is not None:
            await _serialize_with_checked_writes(session)
            result = await session.execute(
                select(ConfigOverrideModel.key, ConfigOverrideModel.value)
            )
            before = {row.key: row.value for row in result}
            kept = {k: v for k, v in before.items() if k not in remove}
            check(before, {**kept, **overrides})
        if remove:
            await session.execute(
                delete(ConfigOverrideModel).where(ConfigOverrideModel.key.in_(remove))
            )

        now = datetime.now(timezone.utc)

        for key, value in overrides.items():
            category = categories.get(key, "llm")
            stmt = dialect_insert(session, ConfigOverrideModel).values(
                key=key,
                value=value,
                category=category,
                source="admin",
                updated_at=now,
                updated_by=user_id,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={
                    "value": value,
                    "category": category,
                    "source": "admin",
                    "updated_at": now,
                    "updated_by": user_id,
                },
            )
            await session.execute(stmt)

        await session.commit()
        logger.info(
            f"LLM config overrides set: {list(overrides.keys())}, removed: "
            f"{sorted(remove)} (by {user_id or 'system'})"
        )
    return before


async def delete_overrides(keys: list[str]) -> None:
    """Remove config overrides together (each reverts to its env var default),
    unjudged: ``fm-llm-overrides``' way out of a refused store. The API never
    calls it; its resets are judged writes (``set_overrides``' ``remove``).

    Serialized with the checked writes, so none is judged over a row going away.
    """
    async with get_db_session() as session:
        await _serialize_with_checked_writes(session)
        await session.execute(
            delete(ConfigOverrideModel).where(ConfigOverrideModel.key.in_(keys))
        )
        await session.commit()
        logger.info(f"LLM config overrides deleted: {keys}")
