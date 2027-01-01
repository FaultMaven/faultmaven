"""The driver writes (ADR-020), one spelling for both SQL repositories.

Every statement here is plain SQL that SQLite and PostgreSQL both run, so the
two dialect repositories share it rather than carry two copies of a rule that
must not drift: a change of driver bumps ``cases.version`` (so an in-flight
turn's save fails with a version conflict) and writes its
``case_driver_changed`` audit row in the SAME transaction.

It also holds the read an account deletion asks first: how many cases the
account CREATED, since ``cases.user_id`` refuses the delete while any exist
(#1923), the write of a case's runbook switches, a case's own hard delete: its share rows, its row and its
``case_deleted`` audit row in ONE transaction (#1016), and the versioned write
of the ``progress`` blob alone (#2636).

The functions take primitives, not domain objects, so this infrastructure
module needs nothing from the domain layer.
"""

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional, Set, Tuple

from sqlalchemy import DateTime, bindparam, text

from faultmaven.models.interfaces_user import AuditCategory, AuditEventType

_REASSIGN = text(
    "UPDATE cases SET driver_id = :driver_id, version = version + 1 "
    "WHERE case_id = :case_id AND version = :expected_version"
)

# A case being deleted is left out of a release and of the list one is made
# from: the row takes no write, and must not block what releases it.
_RELEASE = text(
    "UPDATE cases SET driver_id = NULL, version = version + 1 "
    "WHERE case_id = :case_id AND driver_id = :driver_id "
    "AND deleting_since IS NULL"
)

# The case's driver, and a case still open to writes, are asked again in the
# statement. No version bump: a turn in flight ends under what it loaded.
_RUNBOOK_USE = text(
    "UPDATE cases SET use_runbooks = :use_runbooks, "
    "use_builtin_runbooks = :use_builtin_runbooks "
    "WHERE case_id = :case_id AND COALESCE(driver_id, user_id) = :driver_id "
    "AND state NOT IN ('resolved', 'closed') "
    "AND deleting_since IS NULL AND archived_at IS NULL"
)

_VERSION = text("SELECT version FROM cases WHERE case_id = :case_id")


async def update_progress(
    db: Any, *, case_id: str, progress: str, expected_version: int, is_pg: bool
) -> Optional[int]:
    """Compare-and-swap ``cases.progress`` on ``version``, bump it, commit,
    and leave every other column (``updated_at`` included) as it is. The new
    version, or ``None`` and a rollback when the version moved. ``progress``
    is the dialect repository's own serialization of the blob."""
    value = "CAST(:progress AS JSONB)" if is_pg else ":progress"
    result = await db.execute(
        text(
            f"UPDATE cases SET progress = {value}, version = version + 1 "
            "WHERE case_id = :case_id AND version = :expected_version"
        ),
        {
            "case_id": case_id,
            "progress": progress,
            "expected_version": expected_version,
        },
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return None
    await db.commit()
    return expected_version + 1


def scoped_outcome(
    sets: list, params: dict, outcome: Any, expected_version: Any, *, is_pg: bool
) -> str:
    """The metadata write's WHERE, adding to ``sets`` the write of
    ``progress.outcome`` alone when ``outcome`` is given (#2811): the rest of
    the blob is left as stored, the version is not bumped, and the row is
    written only while it is still ``expected_version``."""
    if outcome is None:
        return "case_id = :case_id"
    value = (
        "jsonb_set(progress, '{outcome}', CAST(:outcome AS JSONB))"
        if is_pg
        else "json_set(progress, '$.outcome', json(:outcome))"
    )
    sets.append(f"progress = {value}")
    params.update(outcome=outcome.model_dump_json(), expected_version=expected_version)
    return "case_id = :case_id AND version = :expected_version"


_DRIVEN_BY = text(
    "SELECT case_id, enterprise_id, user_id, driver_id FROM cases "
    "WHERE driver_id = :user_id AND deleting_since IS NULL ORDER BY case_id"
)

_CREATED_BY = text("SELECT count(*) FROM cases WHERE user_id = :user_id")

_MARKED = text(
    "SELECT case_id FROM cases "
    "WHERE enterprise_id = :enterprise_id AND deleting_since IS NOT NULL"
)

_MARK = text(
    "UPDATE cases SET deleting_since = :now "
    "WHERE case_id = :case_id AND deleting_since IS NULL"
).bindparams(bindparam("now", type_=DateTime(timezone=True)))

_DELETE_SHARES = text(
    "DELETE FROM resource_shares WHERE resource_type = 'case' "
    "AND resource_id = :case_id"
)

_DELETE_CASE = text("DELETE FROM cases WHERE case_id = :case_id")

# ``created_at`` takes the column's server default.
_AUDIT = text(
    "INSERT INTO user_audit_log (user_id, enterprise_id, event_type, "
    "event_category, resource_type, resource_id, details, success) VALUES "
    "(:user_id, :enterprise_id, :event_type, :event_category, 'case', "
    ":case_id, :details, :success)"
)


async def _audit(
    db: Any,
    *,
    case_id: str,
    enterprise_id: str,
    actor_user_id: Optional[str],
    details: str,
    event_type: AuditEventType = AuditEventType.CASE_DRIVER_CHANGED,
    # AUTHORIZATION for a driver change: it moves who may write the case.
    event_category: AuditCategory = AuditCategory.AUTHORIZATION,
) -> None:
    await db.execute(
        _AUDIT,
        {
            "user_id": actor_user_id,
            "enterprise_id": enterprise_id,
            "event_type": event_type.value,
            "event_category": event_category.value,
            "case_id": case_id,
            "details": details,
            "success": True,
        },
    )


async def reassign_driver(
    db: Any,
    *,
    case_id: str,
    driver_id: Optional[str],
    expected_version: int,
    enterprise_id: str,
    actor_user_id: Optional[str],
    details: str,
) -> Optional[int]:
    """Compare-and-swap the stored driver on ``version``, bump it, audit it,
    commit. ``None`` (and a rollback) when the version moved."""
    result = await db.execute(
        _REASSIGN,
        {
            "case_id": case_id,
            "driver_id": driver_id,
            "expected_version": expected_version,
        },
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return None
    await _audit(
        db,
        case_id=case_id,
        enterprise_id=enterprise_id,
        actor_user_id=actor_user_id,
        details=details,
    )
    version = (await db.execute(_VERSION, {"case_id": case_id})).scalar()
    await db.commit()
    return version


async def update_runbook_use(
    db: Any,
    *,
    case_id: str,
    driver_id: str,
    use_runbooks: bool,
    use_builtin_runbooks: bool,
) -> bool:
    """Write the case's two runbook switches iff ``driver_id`` drives it and it
    is open; commit. ``False`` (and a rollback) when not."""
    result = await db.execute(
        _RUNBOOK_USE,
        {
            "case_id": case_id,
            "driver_id": driver_id,
            "use_runbooks": use_runbooks,
            "use_builtin_runbooks": use_builtin_runbooks,
        },
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await db.commit()
    return True


async def release_driver(
    db: Any,
    *,
    case_id: str,
    driver_id: str,
    enterprise_id: str,
    actor_user_id: Optional[str],
    details: str,
) -> bool:
    """Clear ``driver_id`` iff ``driver_id`` still drives the case, bump the
    version, audit it, commit. ``False`` (and a rollback) when it no longer
    did."""
    result = await db.execute(_RELEASE, {"case_id": case_id, "driver_id": driver_id})
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await _audit(
        db,
        case_id=case_id,
        enterprise_id=enterprise_id,
        actor_user_id=actor_user_id,
        details=details,
    )
    await db.commit()
    return True


async def delete_case(
    db: Any,
    *,
    case_id: str,
    enterprise_id: str,
    actor_user_id: Optional[str],
    details: Callable[[int], str],
    before_commit: Optional[Callable[[Any], Awaitable[None]]] = None,
) -> bool:
    """Delete the case's share rows and its row, audit it, await
    ``before_commit``, commit. ``False`` (and a rollback) when there was no row,
    so nothing is audited and the step does not run.
    ``details`` is given how many share rows this transaction deleted."""
    shares = await db.execute(_DELETE_SHARES, {"case_id": case_id})
    result = await db.execute(_DELETE_CASE, {"case_id": case_id})
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await _audit(
        db,
        case_id=case_id,
        enterprise_id=enterprise_id,
        actor_user_id=actor_user_id,
        details=details(shares.rowcount or 0),
        event_type=AuditEventType.CASE_DELETED,
        event_category=AuditCategory.DATA_ACCESS,
    )
    if before_commit is not None:
        await before_commit(db)
    await db.commit()
    return True


async def list_cases_driven_by(
    db: Any, user_id: str
) -> List[Tuple[str, str, Optional[str], str]]:
    """``(case_id, enterprise_id, creator_id, driver_id)`` for every case
    ``user_id`` drives by assignment."""
    rows = (await db.execute(_DRIVEN_BY, {"user_id": user_id})).fetchall()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


async def list_marked_case_ids(db: Any, enterprise_id: str) -> Set[str]:
    """The enterprise's cases marked as being deleted."""
    rows = await db.execute(_MARKED, {"enterprise_id": enterprise_id})
    return set(rows.scalars())


async def mark_deleting(db: Any, case_id: str) -> None:
    """Mark the case as being deleted, unless it is; the caller commits."""
    await db.execute(_MARK, {"case_id": case_id, "now": datetime.now(timezone.utc)})


async def count_cases_created_by(db: Any, user_id: str) -> int:
    """How many cases ``user_id`` created (``cases.user_id``), in any state."""
    return int((await db.execute(_CREATED_BY, {"user_id": user_id})).scalar() or 0)
