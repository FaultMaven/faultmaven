"""Which runbooks a case's investigation may search, changed by its driver."""

from typing import Optional

from fastapi import APIRouter, Depends, Path

from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.exceptions import (
    CASE_TERMINAL,
    CASE_VERSION_CONFLICT,
    DUPLICATE_REQUEST,
)
from faultmaven.models.api_models import (
    CASE_MARKED_CODES,
    CaseRunbookUse,
    conflict_response,
)
from faultmaven.models.interfaces_case import ICaseService
from faultmaven.modules.auth.contracts import UserDTO
from faultmaven.modules.case.api.routes.dependencies import (
    CASE_NOT_DRIVER_RESPONSE,
    CASE_NOT_FOUND_RESPONSE,
    _di_get_case_service_dependency,
    check_case_service_available,
)

router = APIRouter(prefix="/cases", tags=["cases"])


@router.put(
    "/{case_id}/runbook-use",
    response_model=CaseRunbookUse,
    summary="Set Case Runbook Use",
    description=(
        "Which runbooks the case's investigation may search, from its next turn "
        "on: a turn already running ends under the earlier values. Both values "
        "are sent. Only the case's driver may change them, and only while the "
        "case is open. A question the user asks about the knowledge base itself "
        "is answered from every runbook they can read, whatever is set here. "
        "`GET /cases/{case_id}` shows the values. Going back to values sent "
        f"moments ago answers 409 `{DUPLICATE_REQUEST}` and changes nothing: send "
        "them again after `Retry-After`."
    ),
    responses={
        **CASE_NOT_DRIVER_RESPONSE,
        **CASE_NOT_FOUND_RESPONSE,
        **conflict_response(
            CASE_TERMINAL,
            CASE_VERSION_CONFLICT,
            *CASE_MARKED_CODES,
            lead="Conflict; nothing was changed. ",
        ),
    },
    dependencies=[Depends(require_authentication)],
)
async def set_case_runbook_use(
    request: CaseRunbookUse,
    case_id: str = Path(..., description="Case ID"),
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> CaseRunbookUse:
    """Set the case's two runbook switches; answers what is now stored."""
    await check_case_service_available(case_service).set_runbook_use(
        case_id, current_user.user_id, **request.model_dump()
    )
    return request
