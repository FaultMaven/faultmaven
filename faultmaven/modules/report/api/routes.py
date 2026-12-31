"""Report Management API Routes (TASK-024)

Purpose: REST API endpoints for report generation, management, and case closure.

This module provides 7 CRITICAL endpoints for the Report Module:
1. POST   /reports/generate           - Generate report with LLM
2. GET    /reports/{report_id}        - Get report by ID
3. PUT    /reports/{report_id}        - Update report
4. DELETE /reports/{report_id}        - Delete report
5. GET    /reports/case/{case_id}     - List reports for case
6. GET    /reports/{report_id}/versions - Get version history
7. POST   /reports/{report_id}/link-case - Link to case closure

Authentication:
- JWT Bearer token: Authorization: Bearer <token>

Authorization:
- Every endpoint resolves the report's parent case through ``authorize_case_access``
  and 404s when it does not resolve: the caller must own the case or have it shared
  to one of their teams. Sharing an enterprise with the owner is not enough.

Design Reference: docs/architecture/document-generation-and-closure-design.md
"""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator, List, Optional

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, Field

from faultmaven.api.exception_handlers import (
    DATABASE_UNAVAILABLE,
    is_quota_exhausted_service_error,
    quota_exhausted_http_exception,
)
from faultmaven.api.middleware.idempotency import (
    declare_replay_case,
    declare_replay_case_from_query,
)
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.api.v1.dependencies import (
    case_lease,
    get_case_repository,
    get_case_service,
    get_report_generation_service,
)
from faultmaven.config.tenant_context import get_current_enterprise_id
from faultmaven.exceptions import (
    CASE_NOT_DRIVER,
    CaseArchivedError,
    CaseMarkedError,
    CaseNotDriverError,
    NotFoundError,
    ServiceException,
    ValidationException,
)
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.models.api_models import (
    CASE_ARCHIVED_RESPONSE,
    CASE_MARKED_POST_RESPONSE,
    CASE_MARKED_RESPONSE,
    leased_write_unavailable_response,
)
from faultmaven.models.interfaces_case import ICaseService

# Cross-module imports via contracts (Principle 2: Vertical Modules with Contracts)
from faultmaven.modules.auth.contracts import UserDTO
from faultmaven.modules.case.contracts import (
    Case,
    CaseClosureRequest,
    CaseClosureResponse,
    CaseReport,
    ICaseRepository,
    ReportGenerationRequest,
    ReportGenerationResponse,
    ReportStatus,
    ReportType,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id
from faultmaven.utils.serialization import to_json_compatible

# Create router
router = APIRouter(prefix="/reports", tags=["reports"])

# Set up logging
logger = logging.getLogger(__name__)


# ============================================================
# API Request/Response Models
# ============================================================


class ReportResponse(BaseModel):
    """API response model for a report."""

    report_id: str
    case_id: str
    report_type: str
    title: str
    content: str
    format: str
    generation_status: str
    generated_at: str
    generation_time_ms: int
    is_current: bool
    version: int
    linked_to_closure: bool
    metadata: Optional[dict] = None

    @classmethod
    def from_domain(cls, report: CaseReport) -> "ReportResponse":
        """Create ReportResponse from domain CaseReport model."""
        return cls(
            report_id=report.report_id,
            case_id=report.case_id,
            report_type=report.report_type.value,
            title=report.title,
            content=report.content,
            format=report.format,
            generation_status=report.generation_status.value,
            generated_at=report.generated_at,
            generation_time_ms=report.generation_time_ms,
            is_current=report.is_current,
            version=report.version,
            linked_to_closure=report.linked_to_closure,
            metadata=report.metadata.model_dump() if report.metadata else None,
        )


class ReportListResponse(BaseModel):
    """API response for list of reports."""

    reports: List[ReportResponse]
    total: int
    case_id: str


class ReportUpdateRequest(BaseModel):
    """Request model for updating a report."""

    title: Optional[str] = Field(None, min_length=10, max_length=200)
    content: Optional[str] = Field(
        None, description="Updated report content in markdown"
    )


class ReportVersionResponse(BaseModel):
    """Version history entry for a report."""

    report_id: str
    version: int
    title: str
    generated_at: str
    is_current: bool
    linked_to_closure: bool


class ReportVersionListResponse(BaseModel):
    """List of report versions."""

    versions: List[ReportVersionResponse]
    total: int


class LinkCaseRequest(BaseModel):
    """Request to link report to case closure."""

    closure_note: Optional[str] = Field(None, max_length=500)


class LinkCaseResponse(BaseModel):
    """Response after linking report to case closure."""

    status: str
    message: str
    report_id: str
    case_id: str
    linked_at: str


# ============================================================
# Helper Functions
# ============================================================


def check_case_repository_available(
    case_repository: Optional[ICaseRepository],
) -> ICaseRepository:
    """Check if case repository is available and raise appropriate error if not."""
    if case_repository is None:
        raise HTTPException(
            status_code=503,
            detail="Case repository unavailable - report service not available",
        )
    return case_repository


def check_case_service_available(case_service: Optional[ICaseService]) -> ICaseService:
    """Check if case service is available."""
    if case_service is None:
        raise HTTPException(status_code=503, detail="Case service unavailable")
    return case_service


def validate_enterprise_access(
    current_user: UserDTO,
    case_enterprise_id: Optional[str] = None,
) -> None:
    """Refuse a case that belongs to an enterprise other than the bound one.

    One comparison, no query. This used to resolve the enterprise through
    the tenant provider (passing it the bound enterprise id) and then compare
    ``enterprise.enterprise_id`` against the case — i.e. it read a whole ``enterprises`` row, per request, per
    report call, in order to compare an id to itself. Nothing of the row was
    used. The binding IS the answer: ``api/middleware/tenant_scope`` sets it from
    the verified ``enterprise_id`` claim (multi) or forces the Standalone
    enterprise (single), and the same value is what the RLS session GUC carries,
    so a case that survived the read is already in it.

    That makes this a defence-in-depth restatement rather than the boundary — the
    boundary is RLS plus the case gate above — and it is kept because a report is
    reachable by ``report_id`` as well as by ``case_id``, and an id-addressed read
    is exactly where a missing predicate hides.

    Args:
        current_user: Authenticated caller (named in the refusal log only)
        case_enterprise_id: Enterprise the case carries, when it names one

    Raises:
        HTTPException: 403 if the case belongs to a different enterprise
    """
    bound_enterprise_id = get_current_enterprise_id()
    if case_enterprise_id and case_enterprise_id != bound_enterprise_id:
        logger.warning(
            "Enterprise access denied",
            extra={
                "user_id": current_user.user_id,
                "requested_enterprise": case_enterprise_id,
                "bound_enterprise": bound_enterprise_id,
            },
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied - resource belongs to a different enterprise",
        )


#: What every report write can answer: the 403 of a reader of the case who does
#: not drive it (ADR-020 D2, #2806), and the 503s.
_CASE_NOT_DRIVER_RESPONSE: dict = {
    **leased_write_unavailable_response(),
    403: {
        "description": (
            f"`x-error-code: {CASE_NOT_DRIVER}`: the caller reads the case but "
            "does not drive it, and this write is the driver's. Nothing was "
            "written. Unlabelled: the case belongs to another enterprise."
        ),
        "headers": {
            "x-error-code": {
                "description": "Which refusal; absent for the enterprise check.",
                "schema": {"type": "string", "enum": [CASE_NOT_DRIVER]},
            }
        },
    },
}


async def authorize_case_access(
    case_id: Optional[str],
    current_user: UserDTO,
    case_service: Optional[ICaseService],
    not_found_detail: str,
    *,
    driver_only: bool = False,
) -> Case:
    """Authorize the caller against the case a report hangs off.

    Deny, don't skip (#1044). ``CaseService.get_case`` returns ``None`` for BOTH
    "no such case" and "you may not see this case" — the owner ∪ shared-to-my-teams
    gate that transitively guards reports, exports, analytics and messages. The
    report routes used to read that ``None`` as "nothing to compare tenants
    against" and fall through to a ``case_id``/``report_id``-only repository read,
    leaving the tenant as the only boundary: two users in one tenant could read,
    edit and delete each other's reports. Both meanings must deny.

    ``driver_only`` narrows the gate to the case's effective DRIVER for the
    MUTATING endpoints. A report hangs off its case, so every reader of the
    case may read its reports — and only the driver may generate, rewrite,
    delete or close-link them: reports are investigation writes (ADR-020 D2).
    Inside one enterprise nothing else separates two callers, so this flag is
    the whole of that boundary on this surface.

    The enterprise check stays second and is now an unconditional comparison
    against the request binding (see :func:`validate_enterprise_access`) rather
    than a provider round-trip that could be absent. ``case_service`` absent is a
    503 — the gate cannot be evaluated, so nothing is served.

    A report whose ``case_id`` does not resolve is therefore unreachable by
    anyone, including its owner. That is correct for every report that exists:
    all of them are built from a ``Case`` (``report_generation_service``), so
    the id is always a real one. It also means the ``'doc-derived'`` sentinel
    that ``CaseReport.case_id``'s field description still advertises is not
    supported — it has no writer, and a report with no owning case has no
    authorization story. Wiring a document-driven path means giving those
    reports an owner, not loosening this. (The field description is left alone
    here because it is published in ``docs/reference/api/openapi.json``, which
    must be regenerated against the pinned toolchain.)

    Args:
        case_id: Case the report belongs to (falsy is treated as unauthorized)
        current_user: Authenticated caller
        case_service: Case service carrying the access gate
        not_found_detail: 404 body — phrase it after the resource the caller named
            (the report, not the case) so the response does not confirm existence
        driver_only: Admit only the case's effective driver (the mutating
            endpoints)

    Returns:
        The authorized case

    Raises:
        HTTPException: 404 if the caller cannot read the case, 403
            ``CASE_NOT_DRIVER`` if ``driver_only`` and they read it but do not
            drive it, 409 ``CASE_DELETE_IN_PROGRESS`` if ``driver_only`` and it
            is being deleted, 409 ``CASE_ARCHIVED`` if it is archived (a report
            is content, so for a read too), 403 if it belongs to another
            enterprise, 503 if the case service is unavailable
    """
    case_service = check_case_service_available(case_service)

    if not case_id:
        raise HTTPException(status_code=404, detail=not_found_detail)
    # ``require_case``, not ``get_case`` (#2806): a reader of the case who does
    # not drive it is refused for that, 403 ``CASE_NOT_DRIVER``, not told the
    # report is not found; and a repository failure is a 5xx, never a 404.
    try:
        case = await case_service.require_case(
            case_id, current_user.user_id, driver_only=driver_only
        )
        if case.archived_at:
            raise CaseArchivedError(case_id)
    except NotFoundError:
        raise HTTPException(status_code=404, detail=not_found_detail)
    except CaseNotDriverError as refused:
        raise HTTPException(
            status_code=403,
            detail=str(refused),
            headers={"x-error-code": CASE_NOT_DRIVER},
        )
    except CaseMarkedError as refused:
        raise HTTPException(
            status_code=409,
            detail=str(refused),
            headers={"x-error-code": refused.error_code},
        )

    validate_enterprise_access(current_user, case.enterprise_id)

    return case


@asynccontextmanager
async def _report_write(
    request: Request, case: Case, user: UserDTO, case_service: Optional[ICaseService]
) -> AsyncIterator[Case]:
    """Hold the authorized ``case``'s lease for a write to its reports, which
    raises no version (#3576), and authorize again under it: the case can have
    been marked or handed off meanwhile."""
    async with case_lease(request, case):
        yield await authorize_case_access(
            case.case_id, user, case_service, "Case not found", driver_only=True
        )


# ============================================================
# Report Endpoints
# ============================================================


@router.post(
    "/generate",
    response_model=ReportGenerationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_CASE_NOT_DRIVER_RESPONSE,
        **CASE_MARKED_POST_RESPONSE,
        **leased_write_unavailable_response(DATABASE_UNAVAILABLE),
    },
    dependencies=[
        Depends(require_authentication),
        Depends(declare_replay_case_from_query),
    ],
    summary="Generate reports for a case",
    description="Generate post-mortem, executive summary, or technical analysis reports using LLM",
)
@trace("api_generate_report")
async def generate_report(
    raw_request: Request,
    request: ReportGenerationRequest,
    case_id: str = Query(..., description="Case ID to generate reports for"),
    current_user: UserDTO = Depends(require_authentication),
    case_service: Optional[ICaseService] = Depends(get_case_service),
    generation_service=Depends(get_report_generation_service),
) -> ReportGenerationResponse:
    """Generate reports for a case.

    Supports terminal summary generation:
    - RESOLUTION_SUMMARY: Auto-generated for resolved cases
    - CLOSURE_SUMMARY: Auto-generated for closed cases

    Args:
        request: Report generation request with report types
        case_id: Case identifier
        current_user: Authenticated user
        case_service: Case service for case validation

    Returns:
        ReportGenerationResponse with generated reports

    Raises:
        401: Authentication required
        404: Case not found
        400: Invalid request or regeneration limit exceeded
        503: Service unavailable
    """
    case_service = check_case_service_available(case_service)

    # No bare organization pre-check here: ``authorize_case_access`` below runs
    # the same resolution with the case's organization to compare against. Doing
    # it twice cost a second provider round-trip per request and put the org
    # answer first, so a caller who cannot see the case at all got 403 where 404
    # is the honest reply.

    logger.info(
        f"Generating reports for case",
        extra={
            "case_id": loggable_id(case_id),
            "user_id": current_user.user_id,
            "report_types": [t.value for t in request.report_types],
        },
    )

    try:
        # ``driver_only``: generation is a WRITE — it mints report rows
        # against the case and moves which one is current — so it is the
        # driver's, like the edit/delete/link-case endpoints below (ADR-020
        # D2). Reading the case opens its reports; it does not authorise
        # rewriting them.
        case = await authorize_case_access(
            case_id,
            current_user,
            case_service,
            f"Case {case_id} not found",
            driver_only=True,
        )

        # Validate generation service is available
        if not generation_service:
            raise HTTPException(
                status_code=503, detail="Report generation service unavailable"
            )

        # Generate reports
        async with _report_write(raw_request, case, current_user, case_service) as case:
            response = await generation_service.generate_reports(
                case=case, report_types=request.report_types
            )

        logger.info(
            f"Reports generated successfully",
            extra={"case_id": case_id, "report_count": len(response.reports)},
        )

        return response

    except HTTPException:
        raise
    except ValidationException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ServiceException as e:
        # Billing/quota exhaustion → 402 (operator must add credits), same
        # contract as the /turns endpoint. Otherwise a generic 500.
        if is_quota_exhausted_service_error(e):
            raise quota_exhausted_http_exception()
        # ``ServiceException`` is a wrapper, not a caller-facing domain error:
        # the case module's guard documents it carrying SQLAlchemy statement
        # and table names, and ``host:port`` on a Redis failure. Every other
        # 500 in this router already answers with a static sentence; this arm
        # was the holdout, and it was also the one arm that never logged, so
        # the failure is recorded here, by class and frames, rather than
        # discarded.
        logger.error(
            f"Error generating reports for case {loggable_id(case_id)}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to generate reports")


@router.get(
    "/{report_id}",
    response_model=ReportResponse,
    responses=CASE_ARCHIVED_RESPONSE,
    summary="Get report by ID",
    description="Retrieve a specific report by its UUID",
)
@trace("api_get_report")
async def get_report(
    report_id: str = Path(..., description="Report UUID"),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> ReportResponse:
    """Get report by ID.

    Args:
        report_id: Report UUID
        current_user: Authenticated user
        case_repository: Case repository for report retrieval (TD-001: migrated from IReportStore)
        case_service: Case service for organization validation

    Returns:
        Report details

    Raises:
        401: Authentication required
        403: Access denied (wrong organization)
        404: Report not found
        503: Service unavailable
    """
    case_repository = check_case_repository_available(case_repository)

    logger.info(
        f"Getting report",
        extra={"report_id": loggable_id(report_id), "user_id": current_user.user_id},
    )

    try:
        report = await case_repository.get_report(report_id)

        if not report:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")

        # Authorize against the parent case (owner ∪ shared), then its organization
        await authorize_case_access(
            report.case_id,
            current_user,
            case_service,
            f"Report {report_id} not found",
        )

        return ReportResponse.from_domain(report)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting report {loggable_id(report_id)}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to retrieve report")


@router.put(
    "/{report_id}",
    response_model=ReportResponse,
    responses={**_CASE_NOT_DRIVER_RESPONSE, **CASE_MARKED_RESPONSE},
    summary="Update report",
    description="Update report title or content",
)
@trace("api_update_report")
async def update_report(
    raw_request: Request,
    report_id: str = Path(..., description="Report UUID"),
    request: ReportUpdateRequest = Body(...),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> ReportResponse:
    """Update existing report.

    Allows updating:
    - Title
    - Content (markdown)

    Note: Updates create new version in history.

    Args:
        report_id: Report UUID
        request: Update request with new values
        current_user: Authenticated user
        case_repository: Case repository for report updates (TD-001: migrated from IReportStore)
        case_service: Case service for organization validation

    Returns:
        Updated report

    Raises:
        401: Authentication required
        403: Access denied (wrong organization)
        404: Report not found
        400: Validation error
    """
    case_repository = check_case_repository_available(case_repository)

    logger.info(
        f"Updating report",
        extra={"report_id": loggable_id(report_id), "user_id": current_user.user_id},
    )

    try:
        # Get existing report
        existing_report = await case_repository.get_report(report_id)
        if not existing_report:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")

        # Authorize against the parent case (its driver), then its organization
        case = await authorize_case_access(
            existing_report.case_id,
            current_user,
            case_service,
            f"Report {report_id} not found",
            # Every reader may read the report; only the case's driver
            # may rewrite, delete or close-link it (ADR-020 D2).
            driver_only=True,
        )

        # Update fields
        updated_title = request.title if request.title else existing_report.title
        updated_content = (
            request.content if request.content else existing_report.content
        )

        # Create updated report (new version)
        # Note: When creating a new version via update, generated_at is set to current time
        # updated_at will be set by repository's update_report method
        now = datetime.now(timezone.utc)
        generated_at_str = to_json_compatible(now)
        updated_report = CaseReport(
            report_id=existing_report.report_id,
            case_id=existing_report.case_id,
            report_type=existing_report.report_type,
            title=updated_title,
            content=updated_content,
            format=existing_report.format,
            generation_status=existing_report.generation_status,
            generated_at=generated_at_str,  # New version generated now
            updated_at=None,  # Will be set by repository.update_report to current time
            generation_time_ms=0,  # Not regenerated (manual edit)
            is_current=True,
            version=existing_report.version + 1,
            linked_to_closure=existing_report.linked_to_closure,
            metadata=existing_report.metadata,
        )

        # Save updated report
        async with _report_write(raw_request, case, current_user, case_service):
            updated_report = await case_repository.update_report(updated_report)

        logger.info(
            f"Report updated",
            extra={"report_id": report_id, "new_version": updated_report.version},
        )

        return ReportResponse.from_domain(updated_report)

    except HTTPException:
        raise
    except ValidationException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(
            f"Error updating report {loggable_id(report_id)}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to update report")


@router.delete(
    "/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**_CASE_NOT_DRIVER_RESPONSE, **CASE_MARKED_RESPONSE},
    summary="Delete report",
    description="Permanently delete a report (runbooks cannot be deleted)",
)
@trace("api_delete_report")
async def delete_report(
    raw_request: Request,
    report_id: str = Path(..., description="Report UUID"),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> None:
    """Delete report.

    Permanently deletes a report. This operation cannot be undone.

    Note: Runbooks CANNOT be deleted via this endpoint as they persist
    independently in the knowledge base for similarity search.

    Args:
        report_id: Report UUID
        current_user: Authenticated user
        case_repository: Case repository for report deletion (TD-001: migrated from IReportStore)
        case_service: Case service for organization validation

    Raises:
        401: Authentication required
        403: Access denied (wrong organization) or attempt to delete runbook
        404: Report not found
    """
    case_repository = check_case_repository_available(case_repository)

    logger.info(
        f"Deleting report",
        extra={"report_id": loggable_id(report_id), "user_id": current_user.user_id},
    )

    try:
        # Get report to validate it exists
        report = await case_repository.get_report(report_id)
        if not report:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")

        # Authorize against the parent case (its driver), then its organization.
        # Ordered ahead of the runbook rule so the 403 below cannot tell an
        # unauthorized caller what type someone else's report is.
        case = await authorize_case_access(
            report.case_id,
            current_user,
            case_service,
            f"Report {report_id} not found",
            # Every reader may read the report; only the case's driver
            # may rewrite, delete or close-link it (ADR-020 D2).
            driver_only=True,
        )

        # Check if runbook - runbooks cannot be deleted
        if report.report_type == ReportType.RUNBOOK:
            raise HTTPException(
                status_code=403,
                detail="Runbooks cannot be deleted - they persist independently in the knowledge base",
            )

        # Actually delete the report
        async with _report_write(raw_request, case, current_user, case_service):
            deleted = await case_repository.delete_report(report_id)
        if not deleted:
            raise HTTPException(status_code=500, detail="Failed to delete report")

        logger.info(
            f"Report deleted successfully",
            extra={"report_id": report_id, "case_id": report.case_id},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error deleting report {loggable_id(report_id)}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to delete report")


@router.get(
    "/case/{case_id}",
    response_model=ReportListResponse,
    responses=CASE_ARCHIVED_RESPONSE,
    summary="List reports for case",
    description="Get all reports associated with a specific case",
)
@trace("api_list_reports_for_case")
async def list_reports_for_case(
    case_id: str = Path(..., description="Case UUID"),
    include_history: bool = Query(
        False, description="Include all versions or only current"
    ),
    report_type: Optional[str] = Query(None, description="Filter by report type"),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> ReportListResponse:
    """List all reports for a case.

    Args:
        case_id: Case UUID
        include_history: If True, include all versions; if False, only current
        report_type: Optional filter by report type (resolution_summary, closure_summary, runbook)
        current_user: Authenticated user
        case_repository: Case repository for report retrieval (TD-001: migrated from IReportStore)
        case_service: Case service for organization validation

    Returns:
        List of reports for the case

    Raises:
        401: Authentication required
        403: Access denied (wrong organization)
        404: Case not found
    """
    case_repository = check_case_repository_available(case_repository)

    # Authorize against the case (owner ∪ shared), then its organization
    await authorize_case_access(
        case_id,
        current_user,
        case_service,
        f"Case {case_id} not found",
    )

    logger.info(
        f"Listing reports for case",
        extra={
            "case_id": case_id,
            "user_id": current_user.user_id,
            "include_history": include_history,
        },
    )

    try:
        # Parse report type filter
        type_filter = None
        if report_type:
            try:
                type_filter = ReportType(report_type)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid report type: {report_type}. Valid types: resolution_summary, closure_summary, runbook",
                )

        # Get reports
        reports = await case_repository.get_reports(
            case_id=case_id, report_type=type_filter, include_history=include_history
        )

        return ReportListResponse(
            reports=[ReportResponse.from_domain(r) for r in reports],
            total=len(reports),
            case_id=case_id,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error listing reports for case {case_id}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to list reports")


@router.get(
    "/{report_id}/versions",
    response_model=ReportVersionListResponse,
    responses=CASE_ARCHIVED_RESPONSE,
    summary="Get report version history",
    description="Retrieve all versions of a report",
)
@trace("api_get_report_versions")
async def get_report_versions(
    report_id: str = Path(..., description="Report UUID"),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> ReportVersionListResponse:
    """Get version history for a report.

    Returns all versions of the report, sorted by version number (descending).

    Args:
        report_id: Report UUID
        current_user: Authenticated user
        case_repository: Case repository for report retrieval (TD-001: migrated from IReportStore)
        case_service: Case service for organization validation

    Returns:
        List of report versions

    Raises:
        401: Authentication required
        403: Access denied (wrong organization)
        404: Report not found
    """
    case_repository = check_case_repository_available(case_repository)

    logger.info(
        f"Getting report versions",
        extra={"report_id": loggable_id(report_id), "user_id": current_user.user_id},
    )

    try:
        # Get current report to find case_id
        report = await case_repository.get_report(report_id)
        if not report:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")

        # Authorize against the parent case (owner ∪ shared), then its organization
        await authorize_case_access(
            report.case_id,
            current_user,
            case_service,
            f"Report {report_id} not found",
        )

        # Get all versions for this report type in this case
        all_reports = await case_repository.get_reports(
            case_id=report.case_id, report_type=report.report_type, include_history=True
        )

        # Build version list
        versions = [
            ReportVersionResponse(
                report_id=r.report_id,
                version=r.version,
                title=r.title,
                generated_at=r.generated_at,
                is_current=r.is_current,
                linked_to_closure=r.linked_to_closure,
            )
            for r in all_reports
        ]

        # Sort by version descending
        versions.sort(key=lambda v: v.version, reverse=True)

        return ReportVersionListResponse(versions=versions, total=len(versions))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting versions for report {loggable_id(report_id)}: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to get report versions")


@router.post(
    "/{report_id}/link-case",
    response_model=LinkCaseResponse,
    responses={**_CASE_NOT_DRIVER_RESPONSE, **CASE_MARKED_POST_RESPONSE},
    summary="Link report to case closure",
    description="Mark case as closed and link final report",
)
@trace("api_link_report_to_case")
async def link_report_to_case_closure(
    raw_request: Request,
    report_id: str = Path(..., description="Report UUID"),
    request: LinkCaseRequest = Body(default=LinkCaseRequest()),
    current_user: UserDTO = Depends(require_authentication),
    case_repository: Optional[ICaseRepository] = Depends(get_case_repository),
    case_service: Optional[ICaseService] = Depends(get_case_service),
) -> LinkCaseResponse:
    """Link report to case closure.

    This endpoint:
    1. Marks the report as linked to closure
    2. Gets all current reports for the case
    3. Links them to the case closure

    Args:
        report_id: Report UUID
        request: Optional closure note
        current_user: Authenticated user
        case_repository: Case repository for report updates (TD-001: migrated from IReportStore)
        case_service: Case service

    Returns:
        Success response with closure details

    Raises:
        401: Authentication required
        403: Access denied (wrong organization)
        404: Report or case not found
        400: Report already linked or case not in valid state
    """
    case_repository = check_case_repository_available(case_repository)
    case_service = check_case_service_available(case_service)

    logger.info(
        f"Linking report to case closure",
        extra={"report_id": loggable_id(report_id), "user_id": current_user.user_id},
    )

    try:
        # Get report
        report = await case_repository.get_report(report_id)
        if not report:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")

        # Authorize against the parent case (its driver), then its organization
        case = await authorize_case_access(
            report.case_id,
            current_user,
            case_service,
            f"Report {report_id} not found",
            # Every reader may read the report; only the case's driver
            # may rewrite, delete or close-link it (ADR-020 D2).
            driver_only=True,
        )
        declare_replay_case(raw_request, report.case_id)

        # Check if already linked
        if report.linked_to_closure:
            raise HTTPException(
                status_code=400, detail="Report already linked to case closure"
            )

        # Get all current reports for the case
        current_reports = await case_repository.get_reports(
            case_id=report.case_id, only_current=True
        )
        report_ids = [r.report_id for r in current_reports]

        # Mark reports as linked by updating each one
        async with _report_write(raw_request, case, current_user, case_service):
            for r in current_reports:
                r.linked_to_closure = True
                await case_repository.update_report(r)

        linked_at = to_json_compatible(datetime.now(timezone.utc))

        logger.info(
            f"Reports linked to case closure",
            extra={"case_id": report.case_id, "report_count": len(report_ids)},
        )

        return LinkCaseResponse(
            status="success",
            message=f"Linked {len(report_ids)} reports to case closure",
            report_id=report_id,
            case_id=report.case_id,
            linked_at=linked_at,
        )

    except HTTPException:
        raise
    except ValidationException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(
            f"Error linking report {loggable_id(report_id)} to closure: {exception_log_name(e)}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500, detail="Failed to link report to case closure"
        )
