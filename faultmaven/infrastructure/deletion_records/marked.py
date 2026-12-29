"""How many deletes were marked and are not finished, in every enterprise."""

import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

from sqlalchemy import func, select, text

from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import (
    CaseModel,
    EnterpriseModel,
    KnowledgeItemModel,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: Revision 028's function: the API's role sees one enterprise at a time.
_FUNCTION = "to_regprocedure('public.deletion_marks_older_than(interval)')"
_REFUSAL = text(
    f"SELECT CASE WHEN {_FUNCTION} IS NULL THEN 'function_missing' WHEN NOT "
    f"has_function_privilege({_FUNCTION}, 'EXECUTE') THEN 'not_granted' END"
)
_COUNT = text("SELECT * FROM public.deletion_marks_older_than(CAST(:age AS interval))")


class Marked(NamedTuple):
    """Both counts, or neither and why (``DeletionRecordsStatus``)."""

    cases: Optional[int] = None
    documents: Optional[int] = None
    unavailable: Optional[str] = None


async def count_marked(hours: int) -> Marked:
    """The cases and documents marked for more than ``hours``. Never raises."""
    age = timedelta(hours=hours)
    try:
        async with get_db_session() as session:
            if session.get_bind().dialect.name == "postgresql":
                if refusal := await session.scalar(_REFUSAL):
                    return Marked(unavailable=refusal)
                return Marked(*(await session.execute(_COUNT, {"age": age})).one())
            before, counts = datetime.now(timezone.utc) - age, []
            for model in (CaseModel, KnowledgeItemModel):
                marked = select(func.count()).where(model.deleting_since < before)
                counts.append(await session.scalar(marked))
            return Marked(*counts)
    except Exception as e:
        logger.error("Marked deletes were not counted: %s", exception_log_name(e))
        return Marked(unavailable="query_failed")


async def count_marked_enterprises(hours: int) -> Optional[int]:
    """The enterprises marked for more than ``hours``: no row security hides one.
    ``None``: not counted. Never raises."""
    before = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        async with get_db_session() as session:
            marked = select(func.count()).where(EnterpriseModel.deleting_since < before)
            return await session.scalar(marked)
    except Exception as e:
        logger.error("Marked enterprises were not counted: %s", exception_log_name(e))
        return None
