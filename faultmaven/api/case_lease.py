"""A request's hold on its case's lease, and the one place that decides what a
request refused it is told.

A turn, a title call and each write that changes a case's content without raising
its version (#3576) hold it, so neither a delete nor archiving runs beside them.
"""

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import HTTPException, Request, status

from faultmaven.exceptions import CASE_ARCHIVE_IN_PROGRESS, CaseBeingDeletedError
from faultmaven.infrastructure.concurrency.inflight import (
    ARCHIVE_RETRY_AFTER_SECONDS,
    CaseArchiveInProgress,
    CaseDeleteInProgress,
    CaseHold,
    hold_case,
)
from faultmaven.modules.case.contracts import Case


async def take_case_lease(request: Request, case: Case) -> CaseHold:
    """The case's lease, held; ``release`` it in a ``finally``. Take it after the
    checks of the caller's access and of the case's marks, and check the marks
    again on a load made under it: the case can have been marked in between.

    Raises 409 ``CASE_DELETE_IN_PROGRESS`` while a delete of the case runs, and
    503 ``CASE_ARCHIVE_IN_PROGRESS`` while archiving holds it."""
    redis = getattr(request.app.state, "redis_client", None)
    try:
        return await hold_case(redis, (case.enterprise_id, case.case_id))
    except CaseDeleteInProgress:
        refused = CaseBeingDeletedError()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(refused),
            headers={"x-error-code": refused.error_code},
        ) from None
    except CaseArchiveInProgress:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This case is being archived. Nothing was saved; try again shortly.",
            headers={
                "x-error-code": CASE_ARCHIVE_IN_PROGRESS,
                "Retry-After": str(ARCHIVE_RETRY_AFTER_SECONDS),
            },
        ) from None


@asynccontextmanager
async def case_lease(request: Request, case: Case) -> AsyncIterator[None]:
    """``take_case_lease`` for the block, let go when it ends or fails."""
    hold = await take_case_lease(request, case)
    try:
        yield
    finally:
        await hold.release()
