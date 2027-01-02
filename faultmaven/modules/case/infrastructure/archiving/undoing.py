"""What undoing a case's archiving reads and writes (#3576), beside ``marking.py``
and like it: in a session bound to the case's enterprise, and in plain SQL."""

import json
from datetime import datetime
from typing import Any, List

from sqlalchemy import String, bindparam, text

from faultmaven.infrastructure.persistence.models import UserAuditLogModel
from faultmaven.models.interfaces_user import AuditCategory, AuditEventType
from faultmaven.modules.case.infrastructure.archiving.marking import CaseArchives
from faultmaven.utils.datetime import parse_utc_timestamp

_CLEAR_THE_MARK = """
    UPDATE cases
    SET archived_at = NULL, archive_undone_at = :now, version = version + 1
    WHERE case_id = :case_id AND version = :version AND archived_at IS NOT NULL
"""
_UNDONE = """
    SELECT case_id, archive_undone_at FROM cases
    WHERE enterprise_id = :enterprise_id AND archive_undone_at IS NOT NULL
    AND archived_at IS NULL AND deleting_since IS NULL ORDER BY case_id
"""


async def undo(
    session: Any,
    enterprise_id: str,
    case_id: str,
    found: CaseArchives,
    archive_ids: List[str],
    why_kept: str,
    actor: str,
    now: datetime,
) -> None:
    """Clear the mark, delete the rows of these archives, and write who did it. The mark
    is first: the database refuses that for a trimmed case, while its row is there."""
    of_it = {"case_id": case_id, "version": found.version, "now": now}
    marks = await session.execute(text(_CLEAR_THE_MARK).bindparams(**of_it))
    query = "DELETE FROM case_archives WHERE case_id = :case_id AND archive_id IN :ids"
    ids = bindparam("ids", archive_ids, String, expanding=True)  # its type, if empty
    rows = await session.execute(text(query).bindparams(ids, case_id=case_id))
    if (marks.rowcount, rows.rowcount) != (1, len(archive_ids)):
        raise RuntimeError("not the rows that were read")
    details = {"archive_ids": archive_ids, "archives_kept": why_kept, "actor": actor}
    details |= {"tool": "fm-undo-case-archiving", "archived_at": str(found.marked)}
    audit = UserAuditLogModel(
        user_id=None,  # nobody is authenticated: ``actor`` is what the host says
        enterprise_id=enterprise_id,
        event_type=AuditEventType.CASE_ARCHIVING_UNDONE.value,
        event_category=AuditCategory.ADMINISTRATION.value,
        resource_type="case",
        resource_id=case_id,
        details=json.dumps(details),
        created_at=now,
    )
    session.add(audit)
    await session.flush()  # so that only the commit is left


async def undone_cases(session: Any, enterprise_id: str, since: datetime) -> List[str]:
    """Those that are not archived, and whose archiving was undone then or later."""
    rows = await session.execute(text(_UNDONE), {"enterprise_id": enterprise_id})
    return [id for id, at in rows if parse_utc_timestamp(str(at)) >= since]
