"""Case CRUD, listing, health, UI, title and analytics routes (fm#1707).

The core per-case resource surface: create/list/get/update/delete, the
UI-shaped read (``get_case_ui``), server-side auto-title generation
(``generate_case_title``), case search and case analytics, plus the case
service health probe. Split out of ``case/api/routes.py`` as its own
sub-router (A6); ``dependencies.py`` holds the DI accessors and guards every
handler here uses.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse

from faultmaven.api.exception_handlers import (
    DATABASE_UNAVAILABLE,
    REVOCATION_STATE_UNKNOWN,
)
from faultmaven.api.middleware.idempotency import declare_replay_case
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.api.v1.dependencies import case_lease, take_case_lease
from faultmaven.config.settings import get_settings
from faultmaven.exceptions import (
    CASE_NOT_FOUND,
    CASE_RECORD_NOT_FOUND,
    CASE_RECORD_UNAVAILABLE,
    CASE_TERMINAL,
    CASE_VERSION_CONFLICT,
    DUPLICATE_REQUEST,
    AuthorizationError,
    CaseNotDriverError,
    CaseRecordError,
    CommitOutcomeUnknown,
    ConflictError,
    FaultMavenException,
    NotFoundError,
    RawModelContentRefused,
    ServiceException,
    SessionException,
    SessionStoreException,
    ValidationException,
)
from faultmaven.infrastructure.concurrency.inflight import (
    CASE_DELETE_UNAVAILABLE,
    CASE_WORK_IN_PROGRESS,
    DELETE_UNAVAILABLE_RETRY_AFTER_SECONDS,
    CaseDeleteUnavailable,
    CaseWorkInProgress,
)
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.models.api import ErrorDetail, ErrorResponse, TitleResponse
from faultmaven.models.api_models import (
    CASE_ARCHIVED_RESPONSE,
    CASE_MARKED_CODES,
    KEYED_CODES,
    CaseAccess,
    CaseCreateRequest,
    CaseDetail,
    CaseListFilter,
    CaseListResponse,
    CaseRecord,
    CaseSearchRequest,
    CaseSummary,
    CaseUpdateRequest,
    bound_to_utc,
    conflict_response,
    leased_write_unavailable_response,
)
from faultmaven.models.case_ui import CaseUIResponse
from faultmaven.models.interfaces_case import ICaseService
from faultmaven.modules.auth.contracts import ISessionService, UserDTO
from faultmaven.modules.case.api.routes.dependencies import (
    CASE_NOT_DRIVER_RESPONSE,
    CASE_NOT_FOUND_RESPONSE,
    _di_get_case_service_dependency,
    _di_get_creator_service_channel,
    _di_get_session_service_dependency,
    _is_default_case_title,
    case_not_driver_http,
    case_not_found_http,
    check_case_service_available,
    require_case_not_terminal,
    resolve_case,
)
from faultmaven.modules.case.api.title_generation import (
    MAX_TITLE_WORDS_DEFAULT,
    _generate_and_persist_title,
    _TitleDisclosureGateUnavailable,
)
from faultmaven.modules.case.domain.models.archiving import archive_notice
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id
from faultmaven.utils.serialization import to_json_compatible

router = APIRouter(prefix="/cases", tags=["cases"])


logger = logging.getLogger(__name__)


#: ``x-error-code`` of the delete's 500 when the COMMIT that marks the case as
#: being deleted was not answered (#3566).
CASE_DELETE_OUTCOME_UNKNOWN = "CASE_DELETE_OUTCOME_UNKNOWN"


@router.delete(
    "/{case_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {
            "description": "Case deleted successfully",
            "headers": {
                "X-Correlation-ID": {
                    "description": "Request correlation ID",
                    "schema": {"type": "string"},
                }
            },
        },
        202: {
            "description": (
                "The case is marked as being deleted, and this request could not "
                "confirm that the delete ended: the case is gone already, or the "
                "server finishes the delete later. No body. The case is in no "
                "list and takes no write."
            )
        },
        403: {"description": "The caller can read the case but did not create it."},
        409: {
            "description": (
                f"`{CASE_WORK_IN_PROGRESS}`: a turn on the case, or work one "
                "started, or a title generation or a write to its title, "
                "description or reports is still running, or another delete or "
                "the archiving of it is. Nothing was cleared; retry after "
                f"`Retry-After` seconds. `{DUPLICATE_REQUEST}`: this session sent "
                "the same request moments ago, and this one did nothing; the "
                "first may already have gone through."
            ),
            "headers": {
                "x-error-code": {
                    "schema": {
                        "type": "string",
                        "enum": [CASE_WORK_IN_PROGRESS, DUPLICATE_REQUEST],
                    }
                },
                "Retry-After": {
                    "description": (
                        f"Seconds. On `{CASE_WORK_IN_PROGRESS}`, until the "
                        "work's current lease lapses unless renewed: the work "
                        "may run longer, and a retry may be refused again."
                    ),
                    "schema": {"type": "integer"},
                },
            },
        },
        500: {
            "description": (
                f"`{CASE_DELETE_OUTCOME_UNKNOWN}`: the database did not answer "
                "when the case was being marked as being deleted, so whether it "
                "will be deleted is not known. Its stores are cleared. Deleting "
                "it again is safe. No `Retry-After` is sent. Without an "
                "`x-error-code`, `DELETE_CASE_ERROR` in the body: the delete "
                "failed, and the case stays unless an earlier delete marked it."
            ),
            "headers": {
                "x-error-code": {
                    "schema": {"type": "string", "enum": [CASE_DELETE_OUTCOME_UNKNOWN]}
                }
            },
        },
        503: {
            "description": (
                f"`{CASE_DELETE_UNAVAILABLE}`: whether work on the case is in "
                "flight could not be read, or the record that a delete starts "
                "with could not be stored. Nothing was cleared; retry after "
                "`Retry-After` seconds."
            ),
            "headers": {
                "x-error-code": {
                    "schema": {"type": "string", "enum": [CASE_DELETE_UNAVAILABLE]}
                },
                "Retry-After": {"schema": {"type": "integer"}},
            },
        },
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_delete_case")
async def delete_case(
    case_id: str,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
):
    """
    Permanently delete a case and all associated data. A delete that fails before
    the case is marked as being deleted keeps it; after that, the server finishes a
    delete that fails.

    Every store that holds the case's data is cleared before the case itself:
    its LLM traces, its evidence search index, its uploaded files, its PII
    redaction registry, the sessions pointing at it, the answers cached for
    replay of keyed requests (`Idempotency-Key`) that acted on it, its team
    shares and its runbook conversion jobs and drafts (a published runbook is
    kept).
    An audit record names what was cleared and who deleted it, or no one when the
    server finished the delete later.

    The stores are cleared, then the case is marked as being deleted, then the
    stores are cleared again and the case goes. If a store cannot be cleared
    before the mark, the request answers 500
    `DELETE_CASE_ERROR` and the case stays, so the delete can be retried. A
    failed delete can leave a case that reads normally while some of its
    files and its evidence search are already gone, until a retry completes
    the delete. The case's LLM traces clear first, where a trace backend is
    configured: when that backend is unreachable at the start, the request
    answers this 500 and the rest of the case is untouched.

    The mark is never taken off. Once it is set, this request, or a retry that
    can read the case, answers 202 Accepted with no body when it cannot confirm
    that the delete ended: the case is gone already, or the server finishes the
    delete later (#3566). While the case is there it takes no write (409
    `CASE_DELETE_IN_PROGRESS`), no list or search shows it, and
    `GET /cases/{case_id}` reads `deleting: true`.
    If the database does not answer when the case is being marked, the request
    answers 500 `CASE_DELETE_OUTCOME_UNKNOWN`: whether the case will be deleted
    is not known, and deleting it again is safe.

    The operation is idempotent - a request naming a case that is gone, or one
    the caller cannot see, returns 204 No Content.

    Only the case's CREATOR may delete it: delete is governance (ADR-020 D2).
    Any other reader — the driver included — is refused with 403.

    While a turn on the case, or work one started (its upload links, evidence
    indexing, a runbook draft), a title generation, a report being generated or
    another write to its title, description or reports, or its archiving, is
    still running, on any server, the delete answers 409 `CASE_WORK_IN_PROGRESS`
    with `Retry-After` and clears nothing. Any of them but the archiving, sent
    while the delete runs, is refused with 409 `CASE_DELETE_IN_PROGRESS`, and
    `GET /cases/{case_id}` reads `deleting: true` while the delete's tombstone
    stands: until it is removed or lapses, or the case is gone (404) (#2510).
    If whether work is in flight cannot be read (#2096), or the record that a
    delete starts with cannot be stored (#3566), the delete answers 503
    `CASE_DELETE_UNAVAILABLE` with `Retry-After` and clears nothing. Before it
    answers this 409 or this 503 it reads the case again: if the case is gone it
    answers 204 instead, and if it is marked, 202.

    Returns 204 No Content when the delete ended or the case was gone.
    """
    case_service = check_case_service_available(case_service)

    try:
        # DELETE stays idempotent for a case the caller cannot see: the service
        # raises NotFoundError there (answered 204 below), indistinguishable
        # from "already gone", the refusal shape every other read here uses.
        #
        # ``not_creator`` is exactly one situation — a case the caller CAN
        # see (a team share) but does not OWN. That is not an absence and must
        # not be reported as one: the caller demonstrably knows the case exists,
        # so 404 would be a lie they can detect, and 204 would be a lie about
        # what happened. The route used to discard this answer and send 204
        # to both, which said "deleted" about a row that is still there.
        outcome = await case_service.hard_delete_case(case_id, current_user.user_id)
        if outcome == "not_creator":
            logger.warning(
                f"Refused delete of case {case_id}: caller is not the owner",
            )
            error_response = ErrorResponse(
                schema_version="3.1.0",
                error=ErrorDetail(
                    code="FORBIDDEN",
                    message="Only the owner of a case may delete it.",
                ),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=error_response.model_dump(),
            )

        if outcome == "will_finish":
            return Response(status_code=status.HTTP_202_ACCEPTED)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except HTTPException:
        raise
    except CommitOutcomeUnknown as unknown:
        logger.error(
            f"Delete of case {case_id}: outcome unknown: {exception_log_name(unknown)}",
            exc_info=unknown,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=ErrorResponse(
                schema_version="3.1.0",
                error=ErrorDetail(
                    code=CASE_DELETE_OUTCOME_UNKNOWN,
                    message=(
                        "Whether the case will be deleted is not known. It is "
                        "safe to delete it again."
                    ),
                ),
            ).model_dump(),
            headers={"x-error-code": CASE_DELETE_OUTCOME_UNKNOWN},
        ) from unknown
    except CaseWorkInProgress as busy:
        logger.info(f"Refused delete of case {case_id}: work on it is in flight")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=ErrorResponse(
                schema_version="3.1.0",
                error=ErrorDetail(
                    code=CASE_WORK_IN_PROGRESS,
                    message=(
                        "Work on this case is still running. Nothing was "
                        "deleted; try again shortly."
                    ),
                ),
            ).model_dump(),
            headers={
                "x-error-code": CASE_WORK_IN_PROGRESS,
                "Retry-After": str(busy.retry_after),
            },
        )
    except CaseDeleteUnavailable as unavailable:
        # The cause is a store client's error or the record's: logged by class
        # and frames only, as its text can carry the client's output (#2587);
        # never sent.
        cause = unavailable.__cause__
        logger.error(
            f"Refused delete of case {case_id}: "
            f"{exception_log_name(cause) if cause is not None else 'no cause'}",
            exc_info=unavailable,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ErrorResponse(
                schema_version="3.1.0",
                error=ErrorDetail(
                    code=CASE_DELETE_UNAVAILABLE,
                    message="The case could not be deleted just now; try again.",
                ),
            ).model_dump(),
            headers={
                "x-error-code": CASE_DELETE_UNAVAILABLE,
                "Retry-After": str(DELETE_UNAVAILABLE_RETRY_AFTER_SECONDS),
            },
        )
    except AuthorizationError as e:
        # Authorization errors should not be treated as idempotent success
        logger.warning(
            f"Authorization error in delete_case: {exception_log_name(e)}",
        )
        error_response = ErrorResponse(
            schema_version="3.1.0", error=ErrorDetail(code="FORBIDDEN", message=str(e))
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_response.model_dump(),
        )
    except NotFoundError:
        # NotFoundError is treated as success for idempotent DELETE
        # REST principle: DELETE is idempotent, resource deletion succeeds whether or not resource exists
        logger.info(
            f"Case not found in delete_case, treating as idempotent success: {loggable_id(case_id)}",
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception as e:
        # By class and frames only: a store's or repository's error
        # interpolates its client's text (#2587).
        logger.error(
            f"Unexpected error in delete_case {loggable_id(case_id)}: {exception_log_name(e)}",
            exc_info=e,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="DELETE_CASE_ERROR", message="Failed to delete case"
            ),
        )
        raise HTTPException(
            status_code=500,
            detail=error_response.model_dump(),
        )


@router.post(
    "",
    response_model=CaseSummary,
    status_code=status.HTTP_201_CREATED,
    responses=conflict_response(
        *KEYED_CODES, lead="Conflict; no case was created by this request. "
    ),
    dependencies=[Depends(require_authentication)],
)
@trace("api_create_case")
async def create_case(
    request: CaseCreateRequest,
    response: Response,
    raw_request: Request,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    session_service: ISessionService = Depends(_di_get_session_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
    creator_service_channel: Optional[str] = Depends(_di_get_creator_service_channel),
) -> CaseSummary:
    """
    Create a new troubleshooting case (v2.0 milestone-based)

    Creates a new case with milestone-based investigation tracking.
    Initial status is INQUIRY (problem definition phase).

    Returns CaseSummary with basic case info and milestone progress.

    A retry under the same ``Idempotency-Key`` is answered with the first
    request's 201, ``X-Idempotency-Replayed: true``, and creates nothing; one
    overlapping the first waits for that answer. 409
    ``IDEMPOTENCY_REQUEST_IN_PROGRESS`` + ``Retry-After`` when the first has
    not answered within the wait: wait, then reload, since the case may
    already exist (#2655). Another body under the key: 409 ``IDEMPOTENCY_KEY_REUSE``.
    """
    case_service = check_case_service_available(case_service)

    try:
        # The session named in the BODY is an ARGUMENT, not a licence over
        # somebody else's (#1390, #1393, #1398).
        #
        # Without this, naming SOMEONE ELSE'S session id retargets their
        # `session:{id}:current_case_id` pointer at a case of the caller's
        # choosing: a write to another user's session state, which nothing
        # licenses (no production path picks a case by the pointer, a turn names its
        # case, #3131; the write is refused for what it is).
        # That is the identical defect fixed one route over on
        # `POST /cases/sessions/{id}/resume/{case_id}`, reached through a
        # different parameter — the session id arrives in the request body
        # here rather than in the path, which changes nothing about what it
        # buys. The route required a bearer all along and still asked only
        # whether the session EXISTED; existence is not ownership.
        #
        # ORDERING. The pointer write is inside `CaseService.create_case`, and
        # inside it BEFORE `repository.save`, so it lands ahead of every
        # failure path this route has — exactly as the pre-fix 404 on the
        # resume route never prevented the retarget there. The gate therefore
        # has to be resolved HERE, before the service is called at all, and
        # cannot be folded into a later check. Unlike the resume route this one
        # names a single resource — the case does not exist yet — so there is
        # no second gate to order against and no ambiguity about which refusal
        # a cross-tenant probe is exercising.
        if request.session_id:
            # `get_session` RAISES rather than returning None when it cannot
            # answer — `ServiceException("Session store not configured")` is
            # the shipped case. Treating it as a nullable return let that reach
            # this handler's own `except ServiceException` arm and answer 500
            # "Failed to create case" on a request the server simply could not
            # evaluate. An unevaluable gate is a 503: the gate cannot be
            # evaluated, so nothing is served.
            try:
                session = await session_service.get_session(
                    request.session_id, validate=True
                )
            except (ServiceException, SessionException) as exc:
                # BOTH families. `ServiceException("Session store not
                # configured")` is the unconfigured case; a store that IS
                # configured and unreachable raises `SessionStoreException`,
                # which descends from `SessionException` and NOT from
                # `ServiceException`. Catching one made two spellings of "the
                # gate could not be evaluated" answer 503 and 500 respectively
                # — and here the second spelling escaped the handler entirely:
                # nothing below catches it, and no exception handler answered
                # `SessionException` then.
                logger.warning(
                    f"Cannot evaluate session ownership for {loggable_id(request.session_id)}: {exception_log_name(exc)}",
                    exc_info=exc,
                )
                # A store that could not answer may answer a retry; an
                # unconfigured one will not (#2985).
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Session service unavailable",
                    headers=(
                        {"Retry-After": "5"}
                        if isinstance(exc, SessionStoreException)
                        else None
                    ),
                )

            if session is None or session.user_id != current_user.user_id:
                # ONE answer for "no such session" and "not yours", for the
                # reason the resume route gives: naming another user's session
                # must not be distinguishable from naming one that does not
                # exist. The answer is this route's EXISTING 401
                # `SESSION_EXPIRED` rather than the resume route's 404,
                # because the first half of that pair is already published
                # here and the two have to stay indistinguishable. Its
                # remediation fits both: the session id the caller is holding
                # is no good to them and a fresh one will work, which is what
                # "refresh the page to continue" already tells them to get.
                #
                # The LOG distinguishes them, because an operator needs to see
                # an attempt and the log is not published to the caller.
                logger.warning(
                    "Refusing case creation on session %s for %s: %s",
                    loggable_id(request.session_id),
                    current_user.user_id,
                    (
                        "invalid or expired session"
                        if session is None
                        else "session belongs to another user"
                    ),
                )
                error_response = ErrorResponse(
                    schema_version="3.1.0",
                    error=ErrorDetail(
                        code="SESSION_EXPIRED",
                        message="Your session has expired. Please refresh the page to continue.",
                    ),
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=error_response.model_dump(),
                )

        # Create case using new model. Origin is derived from the creating
        # account's SERVICE CHANNEL (ADR-017 D6): a service account serving
        # Slack → 'slack', otherwise 'copilot'. Server-derived, not
        # client-provided (not spoofable).
        source = "slack" if creator_service_channel == "slack" else "copilot"
        case_entity = await case_service.create_case(
            title=request.title,  # Pass None to trigger auto-generation in service
            description=request.description,
            owner_id=current_user.user_id,
            session_id=request.session_id,
            initial_message=request.initial_message,  # Restored from old implementation
            source=source,
        )

        # Set Location header
        response.headers["Location"] = f"/api/v1/cases/{case_entity.case_id}"
        declare_replay_case(raw_request, case_entity.case_id)

        # Return summary (v2.0 API model), with the creator's name (ADR-020
        # D5): the creator drives a new case.
        summary = CaseSummary.from_case(case_entity)
        await case_service.fill_display_names([summary])
        return summary

    except ValidationException as e:
        logger.error(
            f"Validation error in create_case: {exception_log_name(e)}",
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(code="VALIDATION_ERROR", message=str(e)),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_response.model_dump(),
        )
    except ServiceException as e:
        logger.error(
            f"Service error in create_case: {exception_log_name(e)}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="CASE_SERVICE_ERROR", message="Failed to create case"
            ),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error_response.model_dump(),
        )


@router.get(
    "", response_model=CaseListResponse, dependencies=[Depends(require_authentication)]
)
@trace("api_list_cases")
async def list_cases(
    response: Response,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
    state: Optional[CaseState] = Query(None, description="Filter by state"),
    source: Optional[Literal["copilot", "slack", "api"]] = Query(
        None, description="Filter by case source"
    ),
    team_id: Optional[str] = Query(
        None,
        description=(
            "Filter to cases shared with this Team (ADR-013 §D4). Only Teams the "
            "caller belongs to yield results; ignored in standalone (no teams)."
        ),
    ),
    created_after: Optional[datetime] = Query(
        None,
        description=(
            "Only cases created at or after this instant — INCLUSIVE. ISO-8601 "
            "with an offset; a value without one is read as UTC."
        ),
    ),
    created_before: Optional[datetime] = Query(
        None,
        description=(
            "Only cases created strictly before this instant — EXCLUSIVE. "
            "ISO-8601 with an offset; a value without one is read as UTC. To "
            "select a calendar day, pass that day's first instant as "
            "created_after and the FOLLOWING day's first instant here."
        ),
    ),
    limit: int = Query(50, ge=1, le=100, description="Items per page"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
    # Changed default to True - new cases should be visible immediately
    include_empty: bool = Query(
        True, description="Include cases with current_turn == 0 (newly created)"
    ),
    access: CaseAccess = Query(
        CaseAccess.READ,
        description=(
            "`read` (default): every case the caller can read — created by them "
            "or shared with one of their teams. `write`: only the cases the "
            "caller can write, those whose effective `driver_id` is the caller "
            "(ADR-020 D8). Applied in the same query as every other filter, so "
            "`total_count` describes the same set as the page."
        ),
    ),
):
    """
    List user's cases with pagination (v2.0 milestone-based)

    Returns CaseListResponse with:
    - List of CaseSummary objects (with milestone progress)
    - Total count for pagination
    - has_more flag

    Default Filtering Behavior:
    - INCLUDES empty cases (current_turn == 0) - newly created cases are visible
    - INCLUDES closed/resolved cases (the client categorizes by state)
    - Use include_empty=false to hide cases with no conversation yet
    - Use the `state` filter to further refine results

    Creation-date bounds:
    - The window is HALF-OPEN, `[created_after, created_before)`, and lives in
      the same WHERE clause as every other filter, so `total_count` describes
      the same set as the page.
    - Half-open because an inclusive upper bound is not expressible by a client
      whose clock stops at milliseconds — which is every browser — while
      `created_at` keeps microseconds. A day bounded at 23:59:59.999 silently
      drops a case created at 23:59:59.9997.
    - They are INSTANTS, not calendar days. To select one day, send that day's
      first instant and the FOLLOWING day's first instant, both resolved in the
      CLIENT's timezone: only the client knows which day the user meant.
    - Send an offset. A bare naive value is read as UTC, and any offset is
      normalized to UTC before it reaches the query, so two spellings of one
      instant always answer alike.
    """
    case_service = check_case_service_available(case_service)

    # Prevent browser/extension caching to ensure title updates are visible immediately
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

    # An inverted window is refused, not served as an empty list. It is
    # unsatisfiable by construction, so `created_after > created_before` comes
    # back as "you have no cases in that range" when the truth is "you swapped
    # the ends" — the same silence this endpoint's date bounds exist to end.
    # Checked here rather than left to CaseListFilter's own validator because a
    # ValidationError raised inside the try below lands in the generic handler
    # and would be served as a 500.
    if (
        created_after is not None
        and created_before is not None
        and bound_to_utc(created_after) > bound_to_utc(created_before)
    ):
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="VALIDATION_ERROR",
                message=(
                    "created_after must not be later than created_before "
                    "(the window is [created_after, created_before))"
                ),
            ),
        )
        raise HTTPException(
            # The non-deprecated spelling, as operator_grants.py already uses.
            # Same status code; `HTTP_422_UNPROCESSABLE_ENTITY` warns on access.
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=error_response.model_dump(),
        )

    try:
        # Build filter with restored filtering parameters
        # The principal is NOT passed here. ``list_user_cases`` takes it as its
        # own argument, and it is the only one either of them reads; a second
        # copy on the filter was a settable field that changed no answer.
        filters = CaseListFilter(
            state=state,
            source=source,
            team_id=team_id,
            created_after=created_after,
            created_before=created_before,
            limit=limit,
            offset=offset,
            include_empty=include_empty,
            access=access,
        )

        # Get case summaries (already converted by service). The service returns
        # the page plus the repository's true total match count so pagination
        # (total_count / has_more) is sound rather than derived from page length.
        case_summaries, total_count = await case_service.list_user_cases(
            current_user.user_id, filters
        )

        # DEFENSIVE: Ensure we actually have CaseSummary objects (validation check)
        from faultmaven.models.api_models import CaseSummary
        from faultmaven.modules.case.domain.models.case import Case as CaseEntity

        validated_summaries = []
        for item in case_summaries:
            if isinstance(item, CaseSummary):
                validated_summaries.append(item)
            elif hasattr(item, "case_id"):  # Duck typing for Case entity
                # logger.warning(f"Unexpected Case entity in list_cases response, converting: {item.case_id}")
                validated_summaries.append(CaseSummary.from_case(item))
            else:
                # logger.error(f"Unknown item type in list_cases: {type(item)}")
                pass

        case_summaries = validated_summaries

        # Build response. total_count is the repository's true match count (all
        # filters applied, before pagination); has_more is derived from the
        # offset + this page's length against that total.
        #
        # Known safe-direction divergence: total_count is a raw COUNT(*), while
        # the page can contain fewer rows than the LIMIT if a row fails to
        # hydrate (skipped in _row_to_case / from_case). total_count can then
        # slightly over-report, keeping has_more True at the true end — the
        # caller fetches one extra page that comes back empty. It never hides a
        # real page, so we accept the over-report rather than reconcile COUNT
        # against hydration on every list call.
        has_more = offset + len(case_summaries) < total_count
        list_response = CaseListResponse(
            cases=case_summaries,
            total_count=total_count,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

        # Set pagination headers
        response.headers["X-Total-Count"] = str(total_count)

        return list_response

    except ServiceException as e:
        # Service-level errors
        logger = logging.getLogger(__name__)
        logger.error(
            f"Service error in list_cases: {exception_log_name(e)}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="CASE_SERVICE_ERROR", message="Case service unavailable"
            ),
        )
        return JSONResponse(
            status_code=503,
            content=error_response.model_dump(),
        )

    except Exception as e:
        # Unexpected errors
        logger = logging.getLogger(__name__)
        logger.error(
            f"Unexpected error in list_cases: {exception_log_name(e)}",
            exc_info=e,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="INTERNAL_ERROR", message="Failed to retrieve cases"
            ),
        )
        return JSONResponse(
            status_code=500,
            content=error_response.model_dump(),
        )


@router.get("/health", response_model=Dict[str, Any])
@trace("api_case_health")
async def get_case_service_health(
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
) -> Dict[str, Any]:
    """
    Get case service health status

    Returns health information about the case persistence system,
    including connectivity and performance metrics.
    """
    check_case_service_available(case_service)

    try:
        # Try to get basic health information
        # This would typically call a health method on the case service
        return {
            "service": "case_management",
            "status": "healthy",
            "timestamp": to_json_compatible(datetime.now(timezone.utc)),
            "features": {
                "case_persistence": True,
                "case_sharing": True,
                "session_integration": True,
                "conversation_history": True,
            },
        }

    except Exception as e:
        logger.error(
            f"Case service health check failed: {exception_log_name(e)}", exc_info=True
        )
        return {
            "service": "case_management",
            "status": "unhealthy",
            "timestamp": to_json_compatible(datetime.now(timezone.utc)),
            "error": "Case service health check failed",
        }


@router.get(
    "/{case_id}",
    response_model=CaseDetail,
    responses=CASE_NOT_FOUND_RESPONSE,
    dependencies=[Depends(require_authentication)],
)
@trace("api_get_case")
async def get_case(
    case_id: str,
    response: Response,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> CaseDetail:
    """
    Get a specific case by ID (v2.0 milestone-based)

    Returns full case details with milestone progress, investigation stage,
    and completion percentage.

    While a delete of the case runs, `deleting` is true: show the case
    read-only and read it again until it is gone (404) or `deleting` clears
    (#2510).

    For an archived case `archive` is set, `description` is a fixed text, the
    counts are 0, `escalated` is false and `current_turn` is `investigation_turn`:
    its title, state, how it ended, milestones, creator, driver and shares
    stay. What it held is in `GET /cases/{case_id}/record`. Every other route
    that returns its content, and every write but a delete and an unshare,
    answers 409 `CASE_ARCHIVED`. From 14 days before a finished case can be
    archived, `archives_at` says when.
    """
    case_service = check_case_service_available(case_service)

    # Prevent browser/extension caching to ensure title updates are visible immediately
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

    try:
        # An archived case is answered too, without its content.
        case = await resolve_case(
            case_service, case_id, current_user.user_id, content=False
        )

        # Convert to CaseDetail (v2.0 API model with milestones)
        detail = CaseDetail.from_case(case)
        if detail.archive:
            detail = detail.without_content()
        # Enrich with team shares (ADR-013 §D4); empty in standalone.
        detail.shared_team_ids = await case_service.get_case_team_ids(case_id)
        # Creator and driver names (ADR-020 D5).
        await case_service.fill_display_names([detail])
        # Marked as being deleted, or a delete of it runs (#2510): the client
        # reads it again.
        detail.deleting = bool(
            case.deleting_since
        ) or await case_service.delete_in_progress(case_id, case.enterprise_id)
        if not detail.deleting:
            detail.archives_at = archive_notice(
                case,
                start=get_settings().case.archiving_start_date,
                now=datetime.now(timezone.utc),
            )
        return detail

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Unexpected error in get_case: {exception_log_name(e)}",
            exc_info=e,
        )
        # Restored from old implementation - proper error response format
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(code="GET_CASE_ERROR", message="Failed to get case"),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error_response.model_dump(),
        )


def _told_apart(meanings: Dict[str, str], more: str = "", **headers: Any) -> dict:
    """A published answer whose ``x-error-code`` is one of ``meanings``."""
    schema = {"type": "string", "enum": [*meanings]}
    told = "; ".join(f"`{code}`: {meaning}" for code, meaning in meanings.items())
    return {
        "description": f"{told}.{more}",
        "headers": {"x-error-code": {"schema": schema}, **headers},
    }


@router.get(
    "/{case_id}/record",
    response_model=CaseRecord,
    responses={
        404: _told_apart(
            {
                CASE_NOT_FOUND: "the case does not exist, was deleted, or the "
                "caller cannot read it; the three are not told apart",
                CASE_RECORD_NOT_FOUND: "the caller can read the case, and it is "
                "not archived",
            }
        ),
        503: _told_apart(
            {
                CASE_RECORD_UNAVAILABLE: "the record is missing or damaged, or its "
                "storage failed, which says nothing about what the case held",
                DATABASE_UNAVAILABLE: "the database could not be reached or did "
                "not answer in time",
                REVOCATION_STATE_UNKNOWN: "the authentication every route requires "
                "could not read the token revocation store",
            },
            " A 503 with no `x-error-code` is an unlabelled one: a service the "
            "route depends on is not available.",
            **{
                "Retry-After": {
                    "description": "Seconds; never with an unlabelled 503.",
                    "schema": {"type": "integer"},
                }
            },
        ),
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_get_case_record")
async def get_case_record(
    case_id: str,
    response: Response,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> CaseRecord:
    """
    Read the record of an archived case

    Whoever may read the case may read its record; that is checked at every read.
    The text is given only when it is exactly what was archived.
    """
    case_service = check_case_service_available(case_service)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await case_service.read_record(case_id, current_user.user_id)
    except NotFoundError as absent:
        raise case_not_found_http() from absent
    except CaseRecordError as refused:
        if refused.error_code == CASE_RECORD_NOT_FOUND:
            headers = {"x-error-code": CASE_RECORD_NOT_FOUND}
            raise HTTPException(404, "This case is not archived.", headers)
        headers = {"x-error-code": CASE_RECORD_UNAVAILABLE, "Retry-After": "60"}
        raise HTTPException(503, "This case's record cannot be read now.", headers)


@router.get(
    "/{case_id}/ui",
    response_model=CaseUIResponse,
    responses={**CASE_NOT_FOUND_RESPONSE, **CASE_ARCHIVED_RESPONSE},
    dependencies=[Depends(require_authentication)],
)
@trace("api_get_case_ui")
async def get_case_ui(
    request: Request,
    case_id: str,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> CaseUIResponse:
    """
    Get phase-adaptive UI-optimized case response.

    Returns different response schemas based on case status:
    - INQUIRY: Focus on problem understanding, clarifying questions
    - INVESTIGATING: Milestone progress, hypotheses, evidence, working conclusion
    - RESOLVED: Root cause, solution, verification, resolution summary

    This endpoint eliminates multiple API calls by returning all UI state
    in a single response optimized for the current investigation phase.
    """
    try:
        case_service = check_case_service_available(case_service)

        # Get case from service
        case = await resolve_case(case_service, case_id, current_user.user_id)

        # Transform to UI response based on phase
        ui_response = transform_case_for_ui(case)

        # Enrich the terminal-phase response with any case-linked runbook
        # drafts. The adapter is pure (no service deps); the case-ui route
        # owns the cross-module composition. The Artifacts strip in the
        # case header reads `reports_available` to render runbook badges.
        from faultmaven.modules.case.contracts import CaseState as _CS

        if case.state in (_CS.RESOLVED, _CS.CLOSED):
            conversion_service = getattr(request.app.state, "conversion_service", None)
            if conversion_service is not None:
                try:
                    drafts = await conversion_service.list_drafts_for_case(case_id)
                except Exception:
                    drafts = []
                if drafts:
                    from faultmaven.models.case_ui import ReportAvailability

                    for d in drafts:
                        ui_response.reports_available.append(
                            ReportAvailability(
                                report_type="runbook",
                                status=(
                                    "available"
                                    if d.get("knowledge_item_id")
                                    else "draft"
                                ),
                                reason=d.get("title"),
                            )
                        )

        return ui_response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Unexpected error in get_case_ui: {exception_log_name(e)}",
            exc_info=e,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="GET_CASE_UI_ERROR", message="Failed to get case UI data"
            ),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error_response.model_dump(),
        )


@router.put(
    "/{case_id}",
    status_code=status.HTTP_200_OK,
    responses={
        **CASE_NOT_DRIVER_RESPONSE,
        **CASE_NOT_FOUND_RESPONSE,
        **conflict_response(
            CASE_TERMINAL,
            CASE_VERSION_CONFLICT,
            *CASE_MARKED_CODES,
            lead="Conflict; this request wrote nothing. A description edit that "
            "finds the case terminal, or a lost race, after the case was read "
            "answers the shared conflict body (`error`, `detail`, `status_code`, "
            "`resource_type`, `resource_id`, `conflict_reason`: `already_closed` "
            "or `concurrent_update`); the turn route's `x-expected-version` and "
            "`x-actual-version` are not sent. ",
        ),
        **leased_write_unavailable_response(),
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_update_case")
async def update_case(
    case_id: str,
    raw_request: Request,
    request: CaseUpdateRequest,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
):
    """
    Update case details

    Updates the case's title or description. Any other field, ``state``
    included, is refused with 422 before the case is read; a case is closed
    through ``POST /cases/{case_id}/close`` (#2823). Only the case's DRIVER
    may update it (ADR-020 D2): a reader who does not drive it gets 403
    ``CASE_NOT_DRIVER``, a caller who cannot read it 404 ``CASE_NOT_FOUND``
    (#2806).
    """
    case_service = check_case_service_available(case_service)

    try:
        # DRIVER only, at the route as well as in ``update_case`` (ADR-020
        # D2), and BEFORE the terminal check: a reader who does not drive is
        # refused for who asked (403 ``CASE_NOT_DRIVER``), not for the case's
        # state (409 ``CASE_TERMINAL``).
        case = await resolve_case(
            case_service, case_id, current_user.user_id, driver_only=True
        )
        # Reject writes on terminal or archived cases
        require_case_not_terminal(case)

        # Build updates dict from request (milestone-based model)
        updates = {}
        if request.title is not None:
            updates["title"] = request.title
        if request.description is not None:
            updates["description"] = request.description

        if not updates:
            # Restored from old implementation - proper error response format
            error_response = ErrorResponse(
                schema_version="3.1.0",
                error=ErrorDetail(code="NO_UPDATES", message="No updates provided"),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=error_response.model_dump(),
            )

        # Raises its access verdict rather than answering False: the case
        # deleted, or its driver changed, while the update ran (#2806).
        # Under the case's lease it reads the driver and the marks again.
        async with case_lease(raw_request, case):
            await case_service.update_case(case_id, updates, current_user.user_id)

        # Return successful update response as expected by tests
        return {
            "case_id": case_id,
            "success": True,
            "message": "Case updated successfully",
        }

    except (HTTPException, ConflictError):
        # A conflict is answered by the shared handler: 409 with its
        # ``x-error-code`` (#2825).
        raise
    except NotFoundError as e:
        logger.warning(
            f"Case not found in update_case: {exception_log_name(e)}",
        )
        raise case_not_found_http() from e
    except CaseNotDriverError as e:
        logger.warning(f"Update of case {case_id} refused: {exception_log_name(e)}")
        raise case_not_driver_http(str(e)) from e
    except AuthorizationError as e:
        logger.warning(
            f"Authorization error in update_case: {exception_log_name(e)}",
        )
        error_response = ErrorResponse(
            schema_version="3.1.0", error=ErrorDetail(code="FORBIDDEN", message=str(e))
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_response.model_dump(),
        )
    except ValidationException as e:
        logger.error(
            f"Validation error in update_case: {exception_log_name(e)}",
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(code="VALIDATION_ERROR", message=str(e)),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_response.model_dump(),
        )
    except Exception as e:
        logger.error(
            f"Unexpected error in update_case: {exception_log_name(e)}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            schema_version="3.1.0",
            error=ErrorDetail(
                code="UPDATE_CASE_ERROR", message="Failed to update case"
            ),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error_response.model_dump(),
        )


@router.post(
    "/{case_id}/title",
    response_model=TitleResponse,
    responses={
        **CASE_NOT_DRIVER_RESPONSE,
        **CASE_NOT_FOUND_RESPONSE,
        **conflict_response(
            *CASE_MARKED_CODES,
            *KEYED_CODES,
            lead="Conflict; this request wrote no title. ",
        ),
        **leased_write_unavailable_response(),
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_generate_case_title")
async def generate_case_title(
    case_id: str,
    request: Request,
    response: Response,
    request_body: Optional[Dict[str, Any]] = Body(
        None, description="Optional request parameters"
    ),
    force: bool = Query(
        False, description="Only overwrite non-default titles when true"
    ),
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> TitleResponse:
    """
    Generate a concise, case-specific title from case messages and metadata.

    **Request body (optional):**
    - `max_words`: integer (3–12, default 8) - Maximum words in generated title
    - `hint`: string - Optional hint to guide title generation
    - `force`: boolean (default false) - Only overwrite non-default titles when true

    **Returns:**
    - 200: TitleResponse with X-Correlation-ID header
    - 403 ``CASE_NOT_DRIVER``: the caller reads the case but does not drive
      it. Naming a case writes it, an investigation write that is the
      driver's (ADR-020 D2), so any other reader is refused here before any
      title is generated (#2806).
    - 404 ``CASE_NOT_FOUND``: the caller cannot read the case.
    - 409 ``CASE_DELETE_IN_PROGRESS``: the case is being deleted; no title
      was written. The call holds the case's in-flight lease while it
      generates and writes the title, as a turn does, so a delete of the case
      meanwhile answers 409 ``CASE_WORK_IN_PROGRESS`` (#2580).
    - 409 ``CASE_ARCHIVED``: the case is archived; no title was written.
    - 503 ``CASE_ARCHIVE_IN_PROGRESS`` + ``Retry-After``: the case is being
      archived; no title was written (#3576).
    - 409 ``IDEMPOTENCY_KEY_REUSE``: the ``Idempotency-Key`` was used for a
      different request body; nothing was generated or written.
    - 409 ``IDEMPOTENCY_REQUEST_IN_PROGRESS`` + ``Retry-After``: a request
      with this ``Idempotency-Key`` has not answered within the wait; nothing
      of this one ran, and the first may have (#2655).
    - 409 ``DUPLICATE_REQUEST`` + ``Retry-After``: a repeat within moments, not run.
    - 422: ValidationException body — see ``api/exception_handlers.py``
      and ``docs/architecture/specifications/exception-contract.md``.
      Raised when there is insufficient meaningful context to generate
      a title (pre-LLM length gate, or LLM + fallback both fail).
      Clients SHOULD keep the existing title unchanged and may retry
      later.
    - 503, unlabelled: the check that keeps sensitive data out of titles could not run
      (a server-side dependency is unavailable), so no title was written.
      The detail is generic. Clients SHOULD keep the existing title and may
      retry later.
    """
    case_service = check_case_service_available(case_service)

    try:
        logger = logging.getLogger(__name__)
        logger.info(
            f"🔍 Title generation started for case {loggable_id(case_id)}",
            extra={"case_id": loggable_id(case_id), "force_query": force},
        )

        # Parse request body parameters (optional) - force can be in body or query
        max_words = MAX_TITLE_WORDS_DEFAULT  # default
        hint = None
        body_force = False
        if request_body:
            max_words = request_body.get("max_words", MAX_TITLE_WORDS_DEFAULT)
            hint = request_body.get("hint")
            body_force = request_body.get("force", False)

        # Use force from body if provided, otherwise from query parameter
        effective_force = body_force or force

        # Validate max_words (3–12, default 8)
        if not isinstance(max_words, int) or max_words < 3 or max_words > 12:
            max_words = MAX_TITLE_WORDS_DEFAULT

        logger.info(
            f"🔍 Effective parameters: case_id={loggable_id(case_id)}, max_words={max_words}, "
            f"hint_len={len(str(hint or ''))}, force={effective_force}",
            extra={
                "case_id": loggable_id(case_id),
                "max_words": max_words,
                "hint_len": len(str(hint or "")),
                "effective_force": effective_force,
            },
        )
        # DRIVER only, and BEFORE any title is generated: naming a case
        # writes its title, an investigation write (ADR-020 D2). Through the
        # read allowlist a reader was admitted here, could spend an LLM call
        # generating a title, and was then refused by ``update_case``'s gate —
        # a 500 after the spend.
        case = await resolve_case(
            case_service, case_id, current_user.user_id, driver_only=True
        )

        logger.info(
            f"🔍 Case retrieved: case_id={case_id}, "
            f"title_len={len(case.title or '')}, force={effective_force}",
            extra={"case_id": case_id, "existing_title_len": len(case.title or "")},
        )

        # A terminal case's title is final and is not regenerated — unless it was
        # never set at all. "Terminal" said nothing about whether the case was ever
        # named: a case that reaches RESOLVED still carrying the placeholder
        # ``Case-YYMMDD-N`` has no final title to protect, and it is the case a user
        # most needs named in their history. Naming it is the one write still owed.
        if case.is_terminal and not _is_default_case_title(case.title):
            return TitleResponse(title=case.title)

        # Idempotency check removed - allow free regeneration
        # Rationale:
        # 1. Hybrid approach makes regeneration nearly free (90% extractive, 1ms, $0)
        # 2. The substance gate below refuses before any LLM call, so a client that
        #    re-asks on a thin case costs reads, not tokens
        # 3. Duplicate request middleware provides rate limiting
        # 4. Better UX - users can regenerate as conversation evolves
        # 5. Titles improve as more context is revealed
        #
        # Previous: Blocked regeneration if title was "meaningful"
        # Now: Always regenerate (respects the substance gate + duplicate protection)

        # The case's in-flight lease (#2096), taken as a turn takes it: the
        # generation reads and saves the case's redaction registry and writes
        # its row, which a delete erases. A delete refuses while this stands;
        # one already running refuses this call before the registry or the
        # conversation is read (#2580).
        case_hold = await take_case_lease(request, case)
        try:
            # Read again under the lease: it can have been marked or ended
            # meanwhile (#3576).
            case = await resolve_case(
                case_service, case_id, current_user.user_id, driver_only=True
            )
            if case.is_terminal and not _is_default_case_title(case.title):
                return TitleResponse(title=case.title)
            generated_title, title_source, substance_length = (
                await _generate_and_persist_title(
                    case=case,
                    case_id=case_id,
                    user_id=current_user.user_id,
                    case_service=case_service,
                    llm_provider=getattr(request.app.state, "llm_provider", None),
                    max_words=max_words,
                    hint=hint,
                    sanitizer=getattr(request.app.state, "sanitizer", None),
                    redis_client=getattr(request.app.state, "redis_client", None),
                )
            )
        except _TitleDisclosureGateUnavailable:
            # The title's disclosure gate (#1967) could not run: a server-side
            # dependency is unavailable, not a fault in the request. Nothing
            # was written; the detail stays generic.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Title generation is temporarily unavailable",
            )
        finally:
            await case_hold.release()

        response.headers["x-title-source"] = (
            title_source  # Log source=llm vs fallback for telemetry
        )
        response.headers["x-content-length"] = str(substance_length)

        # Optional telemetry logging
        logger.info(
            f"Title generation completed successfully",
            extra={
                "case_id": case_id,
                "title_source": title_source,
                "title_length": len(generated_title),
            },
        )

        return TitleResponse(schema_version="3.1.0", title=generated_title)

    except HTTPException:
        raise
    except FaultMavenException:
        # Typed service exceptions (ValidationException, ConflictError,
        # NotFoundError, etc.) propagate to FastAPI's global handlers which
        # map them to 422/409/404. See api/exception_handlers.py. Without
        # this pass-through, the blanket `except Exception` below would
        # swallow them and re-wrap as 500.
        raise
    except RawModelContentRefused:
        # A refusal is answered by its own handler: 500 SERVICE_ERROR (#1998).
        raise
    except Exception as e:
        logger.error(
            f"Unexpected error in generate_case_title: {exception_log_name(e)}",
            exc_info=e,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate title",
        )


@router.post(
    "/search",
    response_model=List[CaseSummary],
    dependencies=[Depends(require_authentication)],
)
@trace("api_search_cases")
async def search_cases(
    request: CaseSearchRequest,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> List[CaseSummary]:
    """
    Search cases by content

    Searches case titles, descriptions, and optionally message content
    for the specified query terms.
    """
    case_service = check_case_service_available(case_service)

    try:
        cases = await case_service.search_cases(
            request, current_user.user_id if current_user else None
        )
        return cases

    except ValidationException as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Case search failed: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Search failed",
        )


@router.get(
    "/{case_id}/analytics",
    response_model=Dict[str, Any],
    responses={**CASE_NOT_FOUND_RESPONSE, **CASE_ARCHIVED_RESPONSE},
    dependencies=[Depends(require_authentication)],
)
@trace("api_get_case_analytics")
async def get_case_analytics(
    case_id: str,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> Dict[str, Any]:
    """
    Get case analytics and metrics

    Returns analytics data including message counts, participant activity,
    resolution time, and other case metrics.
    """
    case_service = check_case_service_available(case_service)

    try:
        # Verify user has access to the case
        await resolve_case(case_service, case_id, current_user.user_id)

        analytics = await case_service.get_case_analytics(case_id)
        return analytics

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to get case analytics: {exception_log_name(e)}", exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get case analytics",
        )
