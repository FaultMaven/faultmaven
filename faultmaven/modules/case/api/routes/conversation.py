"""Conversation and turn-submission routes (fm#1707).

The message/turn surface of a case: the enhanced message history read,
session resume, the unified turn endpoint (query + files + pasted content),
and evidence reclassification. Split out of ``case/api/routes.py`` as its own
sub-router (A6); ``dependencies.py`` holds the DI accessors and parsing helpers
every handler here uses.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError

from faultmaven.api.exception_handlers import (
    DATABASE_UNAVAILABLE,
    database_unavailable_http_exception,
    llm_service_error_http_exception,
)
from faultmaven.api.v1.auth_dependencies import (
    admission_requester,
    require_authentication,
)
from faultmaven.api.v1.dependencies import (
    get_evidence_reclassifier,
    get_investigation_service,
    take_case_lease,
)
from faultmaven.config.idempotency_key import (
    IDEMPOTENCY_KEY_MAX_LENGTH,
    IDEMPOTENCY_KEY_MIN_LENGTH,
    IDEMPOTENCY_KEY_PATTERN,
    IDEMPOTENCY_KEY_REUSE,
    IDEMPOTENCY_REPLAY_UNAVAILABLE,
    IDEMPOTENCY_REPLAYED_HEADER,
)
from faultmaven.config.turn_ceiling import resolve_turn_ceiling
from faultmaven.core.investigation.schemas import (
    Attachment,
    QuerySource,
    TurnPayload,
)
from faultmaven.core.investigation.turn_budget import (
    TurnDeadlineExceeded,
    bind_turn_deadline,
)
from faultmaven.exceptions import (
    CASE_ARCHIVED,
    CASE_DELETE_IN_PROGRESS,
    CASE_TERMINAL,
    CASE_VERSION_CONFLICT,
    AuthorizationError,
    CaseMarkedError,
    CaseNotDriverError,
    CommitOutcomeUnknown,
    NotFoundError,
    PermissionDeniedException,
    RawModelContentRefused,
    ServiceException,
    SessionException,
    SessionStoreException,
    ValidationException,
    is_database_unavailable,
)
from faultmaven.infrastructure.concurrency import inflight
from faultmaven.infrastructure.concurrency.request_fingerprint import (
    request_fingerprint,
)
from faultmaven.infrastructure.logging.coordinator import current_correlation_id
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.infrastructure.protection.deferred_charge import charge_deferred_cost
from faultmaven.infrastructure.protection.tenant_turn_cap import (
    TenantTurnCapExceeded,
    TenantTurnCapUnavailable,
)
from faultmaven.models.api import CaseMessagesResponse, DataType, Source
from faultmaven.models.api_models import (
    CASE_ARCHIVE_IN_PROGRESS_MEANING,
    CASE_ARCHIVED_RESPONSE,
    CASE_MARKED_CODES,
    CASE_MARKED_POST_RESPONSE,
    IntentType,
    QueryIntent,
    TurnResponse,
    conflict_response,
)
from faultmaven.models.interfaces_case import ICaseService
from faultmaven.modules.auth.contracts import ISessionService, UserDTO
from faultmaven.modules.case.api.routes.dependencies import (
    CASE_NOT_DRIVER_RESPONSE,
    CASE_NOT_FOUND_RESPONSE,
    _di_get_case_service_dependency,
    _di_get_session_service_dependency,
    _parse_observed_at,
    case_marked_http,
    case_not_driver_http,
    case_not_found_http,
    check_case_service_available,
    resolve_case,
    resolve_paste_source_meta,
)
from faultmaven.modules.case.api.title_generation import _auto_title_case_if_default
from faultmaven.modules.case.api.turn_idempotency import (
    TURN_IN_PROGRESS,
    KeyedTurn,
    open_keyed_turn,
    replay_committed_turn,
)
from faultmaven.modules.case.contracts import TurnReceiptExistsError
from faultmaven.modules.case.exceptions import StaleCaseException
from faultmaven.modules.knowledge.contracts import gate_kb_sources
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

router = APIRouter(prefix="/cases", tags=["cases"])


logger = logging.getLogger(__name__)


# Conversation thread retrieval (messages)


async def _gate_sources_for_viewer(
    request: Request, viewer: Any, source_lists: List[Optional[List[Source]]]
) -> List[Optional[List[Source]]]:
    """Stored runbook excerpts, each one the viewer may not read redacted.

    The excerpts were retrieved with the case driver's knowledge (#1919); a
    viewer is shown only those they can open themselves (``gate_kb_sources``).
    Every surface that returns stored ``sources`` to a case reader calls this;
    the operator break-glass transcript (``/admin/cases``) deliberately does not.
    """
    return await gate_kb_sources(
        source_lists,
        viewer=viewer,
        knowledge_service=getattr(request.app.state, "knowledge_service", None),
        team_service=getattr(request.app.state, "team_service", None),
    )


async def _gate_page_sources(
    request: Request, viewer: Any, page: CaseMessagesResponse
) -> None:
    """Gate every row's stored ``sources`` on a transcript page, in place.

    One visibility check for the whole page (``gate_kb_sources``).
    """
    rows = page.messages
    gated = await _gate_sources_for_viewer(request, viewer, [r.sources for r in rows])
    for row, sources in zip(rows, gated):
        row.sources = sources


async def _turn_gated_for_viewer(
    request: Request, viewer: Any, turn: TurnResponse
) -> TurnResponse:
    """The turn's response with its ``sources`` gated for the requester.

    Live and replayed alike: a receipt replays a stored response, and the
    requester's access is decided now, not when the turn ran.
    """
    (sources,) = await _gate_sources_for_viewer(request, viewer, [turn.sources])
    return turn.model_copy(update={"sources": sources or []})


#: The 503 a transcript read answers when the database could not be reached or
#: did not answer (#2333, #2670).
MESSAGES_UNAVAILABLE_DETAIL = (
    "The database could not be reached or did not answer in time, so the "
    "conversation could not be loaded. Please retry shortly."
)

_MESSAGES_UNAVAILABLE_RESPONSE: dict = {
    503: {
        "description": (
            "Unavailable; the conversation could not be read, and a retry "
            "after `Retry-After` seconds is safe. Told apart by "
            f"`x-error-code`: `{DATABASE_UNAVAILABLE}` (the database could not "
            "be reached or did not answer in time); `REVOCATION_STATE_UNKNOWN` "
            "(the authentication "
            "every route requires could not read the token revocation store). "
            "A 503 with neither header is an unlabelled one: a service the "
            "route depends on is not available."
        ),
        "headers": {
            "x-error-code": {
                "description": "Which dependency was unavailable.",
                "schema": {"type": "string"},
            },
            "Retry-After": {
                "description": (
                    f"Seconds; sent with `{DATABASE_UNAVAILABLE}` and "
                    "`REVOCATION_STATE_UNKNOWN`, never with an unlabelled 503."
                ),
                "schema": {"type": "integer"},
            },
        },
    },
}


@router.get(
    "/{case_id}/messages",
    response_model=CaseMessagesResponse,
    responses={
        **CASE_NOT_FOUND_RESPONSE,
        **CASE_ARCHIVED_RESPONSE,
        **_MESSAGES_UNAVAILABLE_RESPONSE,
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_get_case_messages_enhanced")
async def get_case_messages_enhanced(
    case_id: str,
    request: Request,
    response: Response,
    limit: int = Query(
        50, le=100, ge=1, description="Maximum number of messages to return"
    ),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    include_debug: bool = Query(
        False, description="Include debug information for troubleshooting"
    ),
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> CaseMessagesResponse:
    """
    Retrieve conversation messages for a case with enhanced debugging info.
    Supports pagination and includes metadata about message retrieval status.
    """
    case_service = check_case_service_available(case_service)
    # The body varies by viewer: stored runbook excerpts are gated for the
    # requester (#1919), so no shared or browser cache may serve one reader's
    # page to another. The same headers ``list_cases`` sets.
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

    try:
        # Verify user has access to the case
        await resolve_case(case_service, case_id, current_user.user_id)

        try:
            message_response = await case_service.get_case_messages_enhanced(
                case_id=case_id, limit=limit, offset=offset, include_debug=include_debug
            )
        except NotFoundError as absent:
            # Deleted between the access check above and the service's read.
            raise case_not_found_http() from absent
        # Stored runbook excerpts are checked against THIS viewer (#1919).
        await _gate_page_sources(request, current_user, message_response)

        # Add headers for metadata. X-Total-Count is the canonical pagination
        # header used by every other list endpoint (and expected by the contract
        # probe / any generic paginating client); X-Message-Count is kept for
        # backward compatibility.
        response.headers["X-Total-Count"] = str(message_response.total_count)
        response.headers["X-Message-Count"] = str(message_response.total_count)
        response.headers["X-Retrieved-Count"] = str(message_response.retrieved_count)

        # The page's status, with or without ``include_debug`` (#2333): the
        # rows the page holds against the rows returned, so a skipped stored
        # row reads ``partial``, and a page whose every row failed ``error``.
        page_len = max(0, min(limit, message_response.total_count - offset))
        skipped = page_len - message_response.retrieved_count
        if skipped == 0:
            storage_status = "success"
        elif message_response.retrieved_count == 0:
            storage_status = "error"
        else:
            storage_status = "partial"
        response.headers["X-Storage-Status"] = storage_status

        return message_response

    except HTTPException:
        raise
    except Exception as e:
        # A database timeout or an unreachable database on the access check's
        # read or the service's: either way nothing could be read, which is a
        # retryable 503, never an empty transcript (#2333, #2670). Looked for on
        # the cause chain: an inner session's failure reaches here wrapped in a
        # ``RepositoryException``.
        if is_database_unavailable(e):
            logger.error(
                "Messages of case %s not read: %s",
                loggable_id(case_id),
                exception_log_name(e),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=MESSAGES_UNAVAILABLE_DETAIL,
                headers={"x-error-code": DATABASE_UNAVAILABLE, "Retry-After": "5"},
            ) from e
        logger.error(
            "Unexpected error in get_case_messages_enhanced for case %s: %s",
            loggable_id(case_id),
            exception_log_name(e),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get messages",
        )


@router.post(
    "/sessions/{session_id}/resume/{case_id}",
    response_model=Dict[str, Any],
    responses={
        **CASE_NOT_DRIVER_RESPONSE,
        **CASE_NOT_FOUND_RESPONSE,
        **CASE_MARKED_POST_RESPONSE,
    },
    dependencies=[Depends(require_authentication)],
)
@trace("api_resume_case_in_session")
async def resume_case_in_session(
    session_id: str,
    case_id: str,
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    session_service: ISessionService = Depends(_di_get_session_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
) -> Dict[str, Any]:
    """
    Resume an existing case in a session

    Links the session to an existing case, allowing the user to continue
    a previous troubleshooting conversation.
    """
    case_service = check_case_service_available(case_service)

    try:
        # TWO gates, because this route names two resources (#1390, #1393).
        # The case gate covers the case named in the path and nothing else, the
        # session gate the session; both halves are needed, neither is
        # sufficient — and this route had neither.
        #
        # ── 1. The case ──────────────────────────────────────────────────
        # Enforced in BOTH places, deliberately (#1398).
        #
        # The authoritative gate is inside `link_session_to_case`: it is on
        # `ICaseService`, reachable by another route, the Slack agent or an
        # `fm-*` CLI, and a gate that lives only in this handler protects only
        # this handler. That one also folds in the existence check, so the
        # member asks one question of one load.
        #
        # This early check is a SECOND resolution of the same row, and it is
        # kept for ordering rather than for safety. The session check below
        # cannot always be evaluated — where no session store is configured it
        # answers 503 — and if it ran first it would answer BOTH parties the
        # same way, which is how `test_two_enterprise_surface_probe` stops
        # exercising the case boundary on this route at all ("a parametrisation
        # that never reaches the tenant check asserts nothing"). Refusing here
        # keeps the cross-tenant refusal attributable to the case, and makes it
        # cheap: no session lookup for a caller who was never going to pass.
        #
        # A case the caller cannot reach raises `NotFoundError` from the
        # service, which the app's handler answers as 404; a link that FAILS
        # returns False and is a 500 below. Keeping those apart is the point —
        # conflating them reported a working resume as an absence (#1390).
        #
        # DRIVER only (`driver_only=True`), like every other investigation
        # write on a case (ADR-020 D2). This is a POST that writes
        # `cases.last_activity` through `update_activity_timestamp` and moves
        # the session's current-case pointer, so it resolves through the
        # driver — the same rule `sessions.py` picks by HTTP method, and the
        # turn's own gate. A reader who does not drive is refused 403
        # ``CASE_NOT_DRIVER``, a caller who cannot read the case 404
        # ``CASE_NOT_FOUND`` (#2806).
        await resolve_case(
            case_service, case_id, current_user.user_id, driver_only=True
        )

        # ── 2. The session ───────────────────────────────────────────────
        # Without this, naming SOMEONE ELSE'S session id retargets their
        # `session:{id}:current_case_id` pointer at a case of the caller's
        # choosing: a write to another user's session state, which nothing
        # licenses (no production path picks a case by the pointer, a turn names its
        # case, #3131; the write is refused for what it is) — and the write
        # lands before any of this route's failure paths, so the pre-fix 404
        # never prevented it.
        #
        # Ordered AFTER the case gate on purpose. Both answer 404, so neither
        # ordering leaks anything; but the two-enterprise probe drives this
        # route with a session id belonging to nobody, so checking the session
        # first would refuse BOTH parties there and the case half would stop
        # being exercised — the "parametrisation that never reaches the tenant
        # check asserts nothing" failure that probe's own docstring warns about.
        #
        # `get_session` RAISES rather than returning None when it cannot
        # answer — `ServiceException("Session store not configured")` is the
        # shipped case. Treating it as a nullable return let that escape to the
        # handler's bare `except` and answer 500 on a request the server simply
        # could not evaluate. An unevaluable gate is a 503: the gate cannot be
        # evaluated, so nothing is served.
        try:
            session = await session_service.get_session(session_id, validate=True)
        except (ServiceException, SessionException) as exc:
            # BOTH families. `ServiceException("Session store not configured")`
            # is the unconfigured case; a store that IS configured and
            # unreachable raises `SessionStoreException`, which descends from
            # `SessionException` and NOT from `ServiceException`. Catching one
            # made two spellings of "the gate could not be evaluated" answer
            # 503 and 500 respectively — the inconsistency this is fixing.
            logger.warning(
                f"Cannot evaluate session ownership for {loggable_id(session_id)}: {exception_log_name(exc)}",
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
            # One answer for "no such session" and "not yours": naming
            # another user's session must not be distinguishable from naming
            # one that does not exist. 404 rather than 401 — the caller IS
            # authenticated, and 401 would tell a client to re-authenticate
            # for a request that will never succeed.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Session not found or resume not permitted",
            )

        success = await case_service.resume_case_in_session(
            case_id, session_id, current_user.user_id
        )

        if not success:
            # NOT a 404. A case the caller cannot reach raised `NotFoundError`
            # inside the service and never got here, and the session is theirs
            # — so a falsy result is the link itself failing (a repository
            # error, a session store that refused the write), the server's
            # problem.
            # Reporting it as "not found or not permitted" is the same
            # half-success-as-absence shape this endpoint was fixed for: the
            # client abandons a case that is fine instead of retrying.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to resume case",
            )

        return {
            "case_id": case_id,
            "success": True,
            "message": "Case resumed in session",
        }

    except HTTPException:
        raise
    except (NotFoundError, AuthorizationError):
        # The access verdict from `link_session_to_case` (404 CASE_NOT_FOUND,
        # 403 CASE_NOT_DRIVER when the driver changed after the gate above).
        # Re-raised so the app's handlers answer it; the bare handler below
        # would make it a 500 and tell the caller the server broke on a
        # request it was simply not allowed to make.
        raise
    except ValidationException as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to resume case: {exception_log_name(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to resume case (unexpected error)",
        )


#: ``x-error-code`` of the turn route's 500 for a turn that may have committed
#: (#2813): its COMMIT raised and is not known to have rolled back, or
#: answering it failed after the commit. Every other code on a 500 the route
#: answers means nothing of the turn committed; a 500 with no code was raised
#: outside the route (``internal_server_error_handler``) and says nothing.
TURN_OUTCOME_UNKNOWN = "TURN_OUTCOME_UNKNOWN"

TURN_OUTCOME_UNKNOWN_DETAIL = (
    "The turn may have been saved. Retry with the same Idempotency-Key to "
    "learn whether it was; without a key, reload the case before sending it "
    "again."
)


def _turn_outcome_unknown_http() -> HTTPException:
    """The 500 for a ``CommitOutcomeUnknown`` (#2813).

    No ``Retry-After``, as ``KB_INGEST_OUTCOME_UNKNOWN`` sends none: a timed
    retry is what an unkeyed client must not make blindly. Not a 503, which on
    this route says nothing was saved.
    """
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=TURN_OUTCOME_UNKNOWN_DETAIL,
        headers={"x-error-code": TURN_OUTCOME_UNKNOWN},
    )


#: The turn route's documented non-2xx answers that a client branches on by
#: ``x-error-code`` (#1888). Declared so the contract describes what the route
#: does: an undocumented response is invisible to every client generator and
#: to every contract differ.
_TURN_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    **CASE_NOT_DRIVER_RESPONSE,
    **CASE_NOT_FOUND_RESPONSE,
    200: {
        "description": (
            "The turn's response. A retry of a committed turn under the same "
            f"`Idempotency-Key` is answered with that turn's response, and "
            f"carries `{IDEMPOTENCY_REPLAYED_HEADER}: true`."
        ),
        "headers": {
            IDEMPOTENCY_REPLAYED_HEADER: {
                "description": (
                    "`true` when this response replays a turn that already "
                    "committed under this `Idempotency-Key`; absent otherwise."
                ),
                "schema": {"type": "string", "enum": ["true"]},
            }
        },
    },
    409: {
        "description": (
            "Conflict. Told apart by `x-error-code`: "
            f"`{TURN_IN_PROGRESS}` (a turn with this `Idempotency-Key` is still "
            "running: retry with the same key after `Retry-After` seconds, the "
            "longest the running turn can still hold its claim — an upper "
            "bound, not when it finishes; it may finish sooner); "
            f"`{IDEMPOTENCY_KEY_REUSE}` (the key was used for a different "
            "turn); "
            f"`{IDEMPOTENCY_REPLAY_UNAVAILABLE}` (the turn committed but its "
            "response can no longer be replayed: reload the case); "
            f"`{CASE_VERSION_CONFLICT}` (another writer changed the case while "
            "this turn ran; nothing committed); "
            f"`{CASE_TERMINAL}` (the case is resolved or closed and refuses "
            "new data, a status change or a file reclassification; a "
            "text-only question is still answered); "
            f"`{CASE_DELETE_IN_PROGRESS}` (the case is being deleted; "
            "nothing of the turn committed: reload the case, and while it "
            "reads `deleting: true` show it read-only and read it again until "
            "it is gone (404) or `deleting` clears); "
            f"`{CASE_ARCHIVED}` (the case is archived: nothing ran, and a key "
            "used before is not replayed; do not retry)."
        ),
        "headers": {
            "x-error-code": {
                "description": "Which conflict.",
                "schema": {
                    "type": "string",
                    "enum": [
                        TURN_IN_PROGRESS,
                        IDEMPOTENCY_KEY_REUSE,
                        IDEMPOTENCY_REPLAY_UNAVAILABLE,
                        CASE_VERSION_CONFLICT,
                        CASE_TERMINAL,
                        CASE_DELETE_IN_PROGRESS,
                        CASE_ARCHIVED,
                    ],
                },
            },
            "Retry-After": {
                "description": (
                    f"Seconds, on `{TURN_IN_PROGRESS}` only: the longest the "
                    "running turn can still hold its claim (an upper bound, "
                    "not when it finishes)."
                ),
                "schema": {"type": "integer"},
            },
        },
    },
    503: {
        "description": (
            "Unavailable; nothing of the turn committed, and a retry after "
            "`Retry-After` seconds is safe. Told apart by `x-error-code`: "
            f"`{DATABASE_UNAVAILABLE}` (the database could not be reached or "
            "did not answer while the turn was being prepared or before its "
            f"commit); {CASE_ARCHIVE_IN_PROGRESS_MEANING}; "
            "`TENANT_TURN_CAP_UNAVAILABLE` (the usage "
            "allowance could not be checked); `LLM_OVER_CAPACITY`, "
            "`LLM_PROVIDER_UNAVAILABLE` and `LLM_INVALID_RESPONSE` (the AI "
            "provider could not answer usably); `REVOCATION_STATE_UNKNOWN` (the "
            "authentication every route requires could not read the token "
            "revocation store). A 503 with neither header is an unlabelled "
            "one: a service the route depends on is not available."
        ),
        "headers": {
            "x-error-code": {
                "description": "Which dependency was unavailable.",
                "schema": {"type": "string"},
            },
            "Retry-After": {
                "description": (
                    "Seconds; sent with every labelled 503 above, never with an "
                    "unlabelled one."
                ),
                "schema": {"type": "integer"},
            },
        },
    },
    500: {
        "description": (
            f"`{TURN_OUTCOME_UNKNOWN}`: the turn may have committed. Its commit "
            "failed without the database saying it rolled back (it stopped "
            "answering during it, or the connection was lost), or answering it "
            "failed after the commit. Retry with the same `Idempotency-Key`: a "
            "committed turn is answered from its receipt, one that did not "
            "commit runs. Without a key, reload the case before sending the "
            "turn again. No `Retry-After` is sent. Any other `x-error-code` on "
            "a 500 means nothing of the turn committed. A 500 with no "
            "`x-error-code` failed outside the route (after it answered, or "
            "before it ran) and says nothing about the turn: treat it as "
            f"`{TURN_OUTCOME_UNKNOWN}`."
        ),
        "headers": {
            "x-error-code": {
                "description": (
                    f"`{TURN_OUTCOME_UNKNOWN}` when the turn may have "
                    "committed; any other code means nothing committed; "
                    "absent, the 500 says nothing about the turn."
                ),
                "schema": {"type": "string"},
            },
        },
    },
    504: {
        "description": (
            "Timeout; nothing of the turn committed. Told apart by "
            "`x-error-code`: `REQUEST_TIMEOUT` (the turn used its whole ceiling, "
            "`limits.turnCeilingSeconds` on `GET /api/v1/meta/capabilities`, on "
            "this input; the same input is likely to exhaust it again, so a "
            "client retries at most once, and no `Retry-After` is sent); "
            "`LLM_TIMEOUT` (the AI provider timed out: transient, retry after "
            "`Retry-After` seconds)."
        ),
        "headers": {
            "x-error-code": {
                "description": "Which timeout.",
                "schema": {
                    "type": "string",
                    "enum": ["REQUEST_TIMEOUT", "LLM_TIMEOUT"],
                },
            },
            "Retry-After": {
                "description": "Seconds, on `LLM_TIMEOUT` only.",
                "schema": {"type": "integer"},
            },
        },
    },
}


@router.post(
    "/{case_id}/turns",
    response_model=TurnResponse,
    responses=_TURN_RESPONSES,
    # A Slack account's requester orders its worker admission only (#2852): an
    # attachment's Tier 1, and the gate of the conversion a resolved turn starts.
    dependencies=[Depends(require_authentication), Depends(admission_requester)],
)
@trace("api_submit_turn")
async def submit_turn(
    case_id: str,
    request: Request,
    query: Optional[str] = Form(None),
    # One file per turn (fm#694), enforced by the framework rather than by hand:
    # `max_length=1` both rejects a second file with the app's normalized 422
    # AND publishes `maxItems: 1` into the OpenAPI schema, so the narrowing is
    # visible to clients and to scripts/check_contract_version.py. A hand-rolled
    # `len(files) > 1` raise enforced the same rule invisibly.
    #
    # The cap is on `files` ALONE. `pasted_content` is a separate form field
    # that legitimately rides alongside a file as a second attachment, and that
    # is a shipped path — counting it here would break paste+file turns.
    #
    # One thing this does NOT do, stated so nobody reads more into it: it is
    # correctness-only, not a cost control. Starlette parses and spools the
    # ENTIRE multipart body (main.py patches Request.form with max_files=1000)
    # before pydantic validates, so a 50-file request is fully read off the
    # wire and written to temp files before the 422.
    #
    # It is also not what bounds the clarification emitter. A one-file turn
    # still carries two attachments when a paste rides along, and both can
    # fail classification; the emitter clarifies every failure rather than
    # reasoning from this cap (#1222).
    files: List[UploadFile] = File(
        default=[],
        max_length=1,
        description=(
            "At most ONE file per turn. Submit each additional file as its own "
            "turn. `pasted_content` is a separate field and does not count "
            "toward this limit, so a turn may carry one file *and* a paste."
        ),
    ),
    pasted_content: Optional[str] = Form(None),
    intent_type: Optional[str] = Form(None),
    intent_data: Optional[str] = Form(None),
    input_type: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    observed_at: Optional[str] = Form(None),
    # ``Annotated`` so the Python default is a real ``"typed"`` for direct
    # calls (#2717).
    query_source: Annotated[
        QuerySource,
        Form(
            description=(
                "Who wrote `query`: `typed` (the user typed it into the "
                "message box), `chosen` (the user chose it: a chip or a status "
                "change) or `generated` (the client wrote it). Only typed text "
                "is searched for system output to offer back as data. Absent "
                "or empty, it is `typed`."
            ),
        ),
    ] = "typed",
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    investigation_service=Depends(get_investigation_service),
    current_user: UserDTO = Depends(require_authentication),
    # Injected by FastAPI; the default only serves direct calls.
    http_response: Response = None,
    # ``Annotated`` so the Python default is a real ``None`` for direct calls.
    # The grammar is the one every layer reads (``config.idempotency_key``), so a
    # bad key is a published 422 here.
    idempotency_key: Annotated[
        Optional[str],
        Header(
            alias="Idempotency-Key",
            min_length=IDEMPOTENCY_KEY_MIN_LENGTH,
            max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            pattern=IDEMPOTENCY_KEY_PATTERN,
            description=(
                "Optional. Identifies this turn across retries: a retry under "
                "the same key returns the committed turn instead of running it "
                "again. Stable per turn (the client's message id), new for "
                "every new turn."
            ),
        ),
    ] = None,
) -> TurnResponse:
    """Submit a turn to a case investigation.

    A turn consists of an optional query and/or optional attachments.
    Attachments are preprocessed through Tier 0+1 before the LLM sees them.
    If no query is provided with attachments, an implicit query is generated.

    **One file per turn.** `files` accepts at most one item (`maxItems: 1`);
    more than one is rejected with 422. Submit each additional file as its own
    turn. `pasted_content` is a separate field and does not count against this
    limit, so a turn may legitimately carry one file *and* a paste.

    **Auto-titling:** a case still carrying its auto-generated `Case-YYMMDD-N`
    placeholder is named from its own content as part of processing the turn, if
    it now has enough substance to name — so the name is already in place when
    this responds. Clients do not need to call `POST /cases/{case_id}/title` for
    this; that endpoint remains for user-initiated (re)naming. A case is
    auto-titled at most once — the moment a real title lands, later turns leave
    it alone. Naming is best-effort and time-bounded: it can never fail or
    delay the turn itself.

    **Retries (`Idempotency-Key`).** A turn sent with an `Idempotency-Key`
    commits a receipt with the turn, in the same transaction. A request with a
    key this caller already used on this case:

    - for the same turn (same fields, same file content), once it committed →
      **200** with that turn's response, unchanged but for `sources`, gated
      for this caller as a live answer's are, and
      `X-Idempotency-Replayed: true`. Nothing runs and nothing is charged.
    - for a different turn → **409** `x-error-code: IDEMPOTENCY_KEY_REUSE`.
    - while the first is still running → **409** `x-error-code:
      TURN_IN_PROGRESS` with `Retry-After`; retry with the same key after it.
      `Retry-After` is the longest the first can still hold its claim, an upper
      bound, not when it finishes.

    A response lost after the commit (a disconnect, a timeout on the client's
    side) is recovered by retrying with the same key, and so is a **500**
    `x-error-code: TURN_OUTCOME_UNKNOWN`: the turn may have committed (its
    commit failed without the database saying it rolled back, or answering it
    failed). A 500 with any other code means nothing of the turn committed; one
    with no code failed outside the route and says nothing, so treat it as
    `TURN_OUTCOME_UNKNOWN`. Without a key, every request runs as a new turn.

    **A case being deleted.** A turn holds the case's in-flight lease from
    here to its end, so a delete of the case refuses while it runs; one on a
    case that is being deleted → **409** `x-error-code:
    CASE_DELETE_IN_PROGRESS`, with no `Retry-After`: nothing committed, reload the
    case (#2096). While `GET /cases/{case_id}` reads `deleting: true`, show
    the case read-only and read it again until it is gone (404) or `deleting`
    clears (#2510). The other 409s, `CASE_VERSION_CONFLICT`, `CASE_TERMINAL` and
    `IDEMPOTENCY_REPLAY_UNAVAILABLE`, are described with the 409 response. An
    archived case answers 409 `CASE_ARCHIVED`, a used key included. While a
    case is being archived a turn answers 503 `CASE_ARCHIVE_IN_PROGRESS` with
    `Retry-After`, and `deleting` stays false (#3576).

    **Timing.** `limits.turnResponseBoundSeconds` on
    `GET /api/v1/meta/capabilities` is the NOMINAL bound on this route's answer
    (the turn ceiling plus the commit reserve and the auto-title bound after
    it). It leaves out short steps (the case and receipt lookups before the
    deadline starts, the commit's actual duration), so size a client timeout as
    that plus a network margin that covers them, and re-read it per session,
    because an operator can switch the chat provider and with it the ceiling. A **504** commits nothing:
    `REQUEST_TIMEOUT` means the turn used its whole ceiling on this input and is
    likely to do so again, so retry at most once (it carries no `Retry-After`);
    `LLM_TIMEOUT` is a transient provider timeout, retried after `Retry-After`.
    """
    case_service = check_case_service_available(case_service)
    # The keyed turn's claim, held from the idempotency step until the turn is
    # fully answered (released in ``finally``, #1888).
    keyed: Optional[KeyedTurn] = None
    # The case's in-flight lease, held from after a replay to the same end.
    case_hold: Optional[inflight.CaseHold] = None

    try:
        # An EMPTY turn — no query, no file, no paste — is accepted: it is a
        # bare @mention in Slack, and the service answers it with a state-aware
        # orientation (where the case stands, what to do next) rather than the
        # 400 the client used to have to swallow.

        # Validate case_id
        if not case_id or case_id.strip() in ("", "undefined", "null"):
            raise HTTPException(
                status_code=400,
                detail="Valid case_id is required",
            )

        # Size cap on `query` and `pasted_content`. On every form body Starlette's
        # `max_part_size` (overridden to MAX_UPLOAD_SIZE_MB in main.py) bounds
        # non-file fields in bytes received; file parts reach the route
        # unbounded and are checked per file below. This guard bounds the
        # decoded text's UTF-8 size, which a non-UTF-8 decoding (the latin-1
        # fallback, or a charset the request declares) can grow up to
        # fourfold, so it can fire on a body the parser admitted. Where an
        # extractor runs on a paste, the Tier 1 worker bounds it.
        from faultmaven.config.settings import get_settings as _get_settings

        _max_text_bytes = _get_settings().upload.max_upload_size_mb * 1024 * 1024
        if pasted_content and len(pasted_content.encode("utf-8")) > _max_text_bytes:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"pasted_content exceeds the {_max_text_bytes // (1024 * 1024)}MB "
                    f"limit. Upload as a file instead."
                ),
            )
        if query and len(query.encode("utf-8")) > _max_text_bytes:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"query exceeds the {_max_text_bytes // (1024 * 1024)}MB limit."
                ),
            )

        # Per-attachment size cap. Starlette >= 1.1 bounds only non-file form
        # fields via max_part_size (see main.py); file parts reach the route
        # unbounded, so the same MAX_UPLOAD_SIZE_MB limit is enforced here.
        for upload in files:
            if upload.size is not None and upload.size > _max_text_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"{upload.filename or 'attachment'} exceeds the "
                        f"{_max_text_bytes // (1024 * 1024)}MB upload limit."
                    ),
                )

        # Verify case exists and user has access.
        #
        # The READ resolver (creator ∪ shared), deliberately NOT
        # `driver_only`. Only the case's driver may submit a turn (ADR-020
        # D2), and the gate that says so is
        # `InvestigationService._verify_access_and_reserve`, which this request
        # reaches only AFTER the idempotency step below (#1888). Receipts are
        # keyed on the caller, and a retry of a turn that committed must get
        # that turn back from its receipt; a driver gate here, ahead of the
        # replay, would refuse that retry once the case was reassigned away
        # from the caller while they can still read it. A reader who does not
        # drive is therefore admitted here and refused with 403
        # ``CASE_NOT_DRIVER`` in the service, before the turn cap is charged or
        # anything is written.
        case = await resolve_case(
            case_service, case_id, current_user.user_id, content=False
        )
        # An archived case is refused ahead of the replay: a receipt holds an
        # answer, which is content. The mark needs 90 idle days, so no client is
        # still retrying a turn. One being deleted is refused after it, below.
        if case.archived_at:
            case.require_unmarked()

        # Each file's bytes, read ONCE: the idempotency step fingerprints them
        # and the attachment build below reuses them (#1888). A fingerprint of
        # ``UploadFile`` metadata alone would let two different files of one
        # name and size share a key.
        file_contents = [(f, await f.read()) for f in files]

        # The turn's ceiling and response bound, resolved ONCE for the chat
        # provider in force (#1905): the in-flight claim, the deadline and the
        # timeout's log line all read the same numbers, even if an operator
        # switches the provider while this turn runs.
        from faultmaven.config.settings import get_settings

        turn_ceiling = resolve_turn_ceiling(get_settings())

        # The idempotency step (#1888): after the case lookup (a case the
        # caller cannot see stays a 404) and BEFORE the terminal-case gates,
        # so a retried closing turn replays instead of meeting the closed case
        # its own first attempt made. Order and rationale:
        # ``modules/case/api/turn_idempotency.py``.
        if idempotency_key:
            keyed = await open_keyed_turn(
                redis=getattr(request.app.state, "redis_client", None),
                case=case,
                author_id=current_user.user_id,
                idempotency_key=idempotency_key,
                fingerprint=request_fingerprint(
                    {
                        "query": query,
                        "pasted_content": pasted_content,
                        "intent_type": intent_type,
                        "intent_data": intent_data,
                        "input_type": input_type,
                        "source_url": source_url,
                        "observed_at": observed_at,
                        "query_source": query_source,
                    },
                    [(f.filename or "", content) for f, content in file_contents],
                ),
                case_service=case_service,
                response_bound_seconds=turn_ceiling.response_bound_seconds,
            )
            if keyed.replay is not None:
                if http_response is not None:
                    http_response.headers[IDEMPOTENCY_REPLAYED_HEADER] = "true"
                return await _turn_gated_for_viewer(request, current_user, keyed.replay)

        # Not a replay and not a duplicate of a running turn, so this one runs:
        # the rate limiter's costly charge, which it left to here for a keyed turn.
        await charge_deferred_cost(request)

        # Marked as being deleted (ADR-022): refused before anything runs, and
        # after a replay, which writes nothing.
        case.require_unmarked()

        # The case's in-flight lease (#2096): taken before anything of the turn
        # runs, after a replay (which writes nothing), then the delete's
        # tombstone is read. A delete of the case refuses while it stands, and
        # the tasks this turn spawns hold it on after the turn ends.
        case_hold = await take_case_lease(request, case)
        # Read again under the lease: it can have been marked or closed
        # meanwhile (#3576), and what follows refuses by its state.
        case = await resolve_case(
            case_service, case_id, current_user.user_id, content=False
        )
        case.require_unmarked()

        # Terminal cases: allow text-only Q&A, block evidence and state
        # transitions. Each refusal is labelled `CASE_TERMINAL` (#1907).
        if case.is_terminal:
            if files or pasted_content:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot submit new data to a closed case. Only questions about the case are allowed.",
                    headers={
                        "x-error-code": CASE_TERMINAL,
                    },
                )
            if intent_type == "status_transition":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot change status of a closed case.",
                    headers={
                        "x-error-code": CASE_TERMINAL,
                    },
                )
            if intent_type == "file_reclassification":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot reclassify files on a closed case.",
                    headers={
                        "x-error-code": CASE_TERMINAL,
                    },
                )
            # Saving chat-typed output as data is new data (#1930).
            if intent_type == "save_chat_data":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot submit new data to a closed case.",
                    headers={
                        "x-error-code": CASE_TERMINAL,
                    },
                )

        # Build attachments list
        # Every attachment carries source_metadata so the classifier knows the
        # input origin and can apply the correct confidence boosts:
        #   file_upload  → user selected a local OS file
        #   text_paste   → user pasted raw text into the scratchpad
        #   page_capture → browser extension captured a web page (has source URL)
        attachments = []
        for f, content in file_contents:
            attachments.append(
                Attachment(
                    content=content,
                    filename=f.filename or "unnamed_file",
                    content_type=f.content_type or "application/octet-stream",
                    source_metadata={"source_type": "file_upload"},
                )
            )
        if pasted_content:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")

            # When the caller says the content was OBSERVED. Distinct from the
            # `ts` above, which is ingestion time and is all the synthetic
            # filename can ever carry. A caller forwarding something it did not
            # just witness (the Slack agent relaying an alert posted hours ago)
            # is the only party that knows this, so an unparseable value is
            # dropped to None rather than guessed at: unknown is honest, and
            # "now" would be the exact false claim this field exists to stop.
            observed_at_dt = _parse_observed_at(observed_at)

            # Determine source type from the explicit `input_type` form field.
            # The clients set it (``"paste"`` → ``text_paste``) — the Copilot
            # composer in faultmaven-copilot
            # packages/copilot-ui/shared/ui/components/UnifiedInputBar.tsx.
            #
            # The legacy `--- Page Content (URL) ---` body header is no
            # longer recognized as a page-capture signal: it was a write-
            # around (a paste shaped that way bypassed Tier-1 extraction by
            # entering the page-capture passthrough), and the explicit
            # `input_type` field has fully replaced it.
            source_meta, filename_prefix = resolve_paste_source_meta(
                input_type, source_url
            )
            filename = f"{filename_prefix}{ts}.txt"

            attachments.append(
                Attachment(
                    content=pasted_content.encode("utf-8"),
                    filename=filename,
                    content_type="text/plain",
                    source_metadata=source_meta,
                    observed_at=observed_at_dt,
                )
            )

        # Build intent
        intent = None
        if intent_type:
            data = json.loads(intent_data) if intent_data else {}
            # Remove 'type' from data to avoid conflict with explicit type= arg
            data.pop("type", None)
            # Defensive: a malformed intent from a client must not crash the turn
            # with an unhandled error -> 500. Two failure modes, both -> 422:
            #   (a) an unrecognized intent_type (e.g. a suggestion action_type
            #       like 'free_speech') -> IntentType() ValueError;
            #   (b) a valid intent_type with invalid/missing fields (e.g. a
            #       'status_transition' without to_state) -> QueryIntent
            #       ValidationError.
            try:
                parsed_intent_type = IntentType(intent_type)
            except ValueError:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Unknown intent_type {intent_type!r}. Valid values: "
                        + ", ".join(t.value for t in IntentType)
                        + "."
                    ),
                )
            try:
                intent = QueryIntent(type=parsed_intent_type, **data)
            except (ValidationError, ValueError) as e:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid fields for intent_type={intent_type!r}: {e}",
                )

        payload = TurnPayload(
            query=query,
            attachments=attachments,
            intent=intent,
            query_source=query_source,
        )

        # Process turn with configurable timeout (provider-aware — see ISS-058).
        try:
            agent_timeout = turn_ceiling.ceiling_seconds
            provider_name = turn_ceiling.provider or "default"
            logger.info(
                f"Processing turn for case {case_id} with {agent_timeout}s timeout "
                f"(provider={provider_name})"
            )
            # Bind the same ceiling as a DEADLINE for the duration of the turn,
            # so the LLM retry ladder inside can budget against the cancellation
            # that would otherwise cut it mid-attempt (#1278, #1292). This is the
            # only site that knows both the ceiling and the instant it starts;
            # deriving either independently downstream is exactly the drift the
            # two settings already have between them. Scoped to the turn and
            # nothing else — auto-titling below has its own timeout and must not
            # be charged to the turn budget.
            #
            # The ``wait_for`` bounds the PREPARATION only, which commits
            # nothing; the commit runs outside it (#1882). A cancellation that
            # lands inside a commit leaves its outcome unknown, and one that
            # lands after it answers 504 for a turn that committed. Instead
            # ``commit_turn`` checks, before it starts, that the budget still
            # holds the commit's reserve (``TURN_COMMIT_RESERVE_SECONDS``, which
            # every LLM step leaves unspent) and answers the same 504 when it
            # does not, with nothing committed; once started, the commit runs
            # to its end. So a 2xx means the whole turn committed and a non-2xx
            # means none of it did, with one exception the owner accepted
            # (#2280, 2026-10-25): a COMMIT that goes unanswered (the database
            # stops answering during it, bounded by its command timeout, or
            # the connection is lost), and with it any failure after the
            # commit. Both are answered 500 ``TURN_OUTCOME_UNKNOWN`` (#2813):
            # a keyed retry is answered from the turn receipt; an unkeyed
            # retry may save the turn twice. A live but slow server is not
            # this case: its statement_timeout cancels the statement first,
            # and nothing commits.
            with bind_turn_deadline(agent_timeout):
                try:
                    prepared = await asyncio.wait_for(
                        investigation_service.prepare_turn(
                            case_id=case_id,
                            user_id=current_user.user_id,
                            payload=payload,
                        ),
                        timeout=agent_timeout,
                    )
                except Exception as unavailable:
                    if not is_database_unavailable(unavailable):
                        raise
                    # The database did not answer or could not be reached while
                    # the turn was prepared (#2280, #2670). The preparation
                    # commits nothing, so this is the 503 the revocation read
                    # answers for the same cause, not a timeout of the turn:
                    # REQUEST_TIMEOUT would tell the client the same input will
                    # exhaust the ceiling again.
                    logger.error(
                        "Turn on case %s not prepared: %s",
                        case_id,
                        exception_log_name(unavailable),
                    )
                    raise database_unavailable_http_exception() from unavailable
                committed_elsewhere = False
                try:
                    response = await investigation_service.commit_turn(
                        prepared,
                        receipt_key=keyed.receipt_key if keyed is not None else None,
                    )
                except TurnReceiptExistsError:
                    # Another request under this key committed while this one
                    # ran without a claim (``turn_idempotency``'s degraded
                    # mode); nothing of this one committed. Answered below with
                    # the committed turn, as its retry would be.
                    committed_elsewhere = True
                except Exception as unavailable:
                    if not is_database_unavailable(unavailable):
                        raise
                    # A statement BEFORE the COMMIT went unanswered or could not
                    # reach the database (an unanswered COMMIT is
                    # ``CommitOutcomeUnknown``), so nothing committed: the
                    # preparation's 503 (#2813, #2670).
                    logger.error(
                        "Turn on case %s not committed: %s",
                        case_id,
                        exception_log_name(unavailable),
                    )
                    raise database_unavailable_http_exception() from unavailable

            # The turn is committed, this request's or another's under its key,
            # so a failure from here on may not be answered as one that saved
            # nothing (#2813). An HTTPException is a deliberate answer
            # (``replay_committed_turn``'s 409/503) and passes; anything else is
            # the unanswered COMMIT's 500.
            try:
                if committed_elsewhere:
                    replay = await replay_committed_turn(
                        keyed=keyed,
                        case=case,
                        case_service=case_service,
                    )
                    if http_response is not None:
                        http_response.headers[IDEMPOTENCY_REPLAYED_HEADER] = "true"
                    return await _turn_gated_for_viewer(request, current_user, replay)

                # Name the case from its own content. Called unconditionally:
                # whether the case is *titleable* is decided inside, against
                # the case as it stands after this turn, by the same gate the
                # title endpoint uses.
                #
                # Awaited BEFORE returning rather than deferred to a background
                # task, which orders it ahead of the next turn's load and so
                # keeps that turn's full-row save from writing the placeholder
                # back over the generated title. It costs the turn ~1ms on the
                # extractive path and up to AUTO_TITLE_TIMEOUT_SECONDS in the
                # worst case, once per case. See _auto_title_case_if_default —
                # the placement is load-bearing.
                await _auto_title_case_if_default(
                    case_id=case_id,
                    user_id=current_user.user_id,
                    case_service=case_service,
                    llm_provider=getattr(request.app.state, "llm_provider", None),
                    sanitizer=getattr(request.app.state, "sanitizer", None),
                    redis_client=getattr(request.app.state, "redis_client", None),
                )

                return await _turn_gated_for_viewer(request, current_user, response)
            except HTTPException:
                raise
            except Exception as failure:
                # A ``RawModelContentRefused`` is not let through here: its
                # 500 ``SERVICE_ERROR`` says nothing was saved, false after the
                # commit. The one send on this path, the auto-title, answers
                # its own refusal for that reason (#1998).
                logger.error(
                    "Turn on case %s committed; answering it failed: %s",
                    case_id,
                    exception_log_name(failure),
                    exc_info=failure,
                )
                raise _turn_outcome_unknown_http() from failure

        except (asyncio.TimeoutError, TurnDeadlineExceeded) as timed_out:
            # Both mean the same thing to the client, and are answered the
            # same way: the turn ran out of time and NOTHING of it was
            # committed. ``TurnDeadlineExceeded`` is the preparation finishing
            # with less than the commit's reserve left (#1882).
            #
            # No ``Retry-After`` (#1905): the turn exhausted the ceiling on THIS
            # input, so the same input is likely to exhaust it again, at full
            # LLM cost. A retry is safe but rarely useful; the route documents
            # "at most once", and a header inviting a timed re-run would say
            # the opposite.
            logger.error(
                f"Turn processing timed out for case {case_id} after "
                f"{turn_ceiling.ceiling_seconds}s "
                f"(provider={turn_ceiling.provider or 'default'})"
                + (
                    f": {exception_log_name(timed_out)}"
                    if isinstance(timed_out, TurnDeadlineExceeded)
                    else ""
                )
            )
            raise HTTPException(
                status_code=504,
                detail=(
                    "The turn ran out of time and nothing was saved; the same "
                    "request is likely to time out again."
                ),
                headers={
                    "x-error-code": "REQUEST_TIMEOUT",
                },
            )

    except StaleCaseException as e:
        # OCC conflict — another writer updated the case while this turn
        # was in flight. We deliberately do NOT silently retry: LLM turns
        # are expensive and non-idempotent (tool calls trigger external
        # side effects, tokens get spent). Surface the conflict to the
        # client so it can reload and decide whether to re-submit.
        logger.warning(
            f"Stale case on turn submission for {case_id}: "
            f"expected v{e.expected_version}, db v{e.actual_version}"
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Case state changed while processing this turn. "
                "Reload the case and resubmit if still applicable."
            ),
            headers={
                "x-error-code": CASE_VERSION_CONFLICT,
                "x-expected-version": str(e.expected_version),
                "x-actual-version": str(e.actual_version),
            },
        )
    except TenantTurnCapExceeded as capped:
        # The per-tenant daily cap (ADR-016 D5.3). Raised from
        # ``InvestigationService.process_turn`` once the request is known to be
        # a real turn on a case this caller may write to; the route's job is
        # only to render it. 429 with a distinct ``x-error-code`` because a
        # rate-limit 429 and a cap 429 want opposite reactions from a client:
        # one means slow down, this one means come back tomorrow.
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=capped.user_message,
            headers={
                "x-error-code": "TENANT_TURN_CAP_EXCEEDED",
                "Retry-After": str(capped.retry_after_seconds),
            },
        )
    except TenantTurnCapUnavailable as unavailable:
        # Fail closed, but do not claim the caller spent an allowance they did
        # not: telling somebody their day is gone when the ledger merely failed
        # to write is a false statement about their own account, and it sends
        # them away until midnight for a fault that may clear in seconds.
        logger.error(
            "Turn refused: the tenant turn cap could not be applied: %s",
            exception_log_name(unavailable),
            exc_info=unavailable,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Your usage allowance could not be checked just now. "
                "Please try again in a moment."
            ),
            headers={
                "x-error-code": "TENANT_TURN_CAP_UNAVAILABLE",
                "Retry-After": "10",
            },
        )
    except NotFoundError as e:
        # The case gone by the time the service read it is the case's 404
        # (#2806); any other missing resource goes out unlabelled.
        if e.resource_type == "Case":
            raise case_not_found_http() from e
        raise HTTPException(
            status_code=404,
            detail=str(e),
        )
    except CaseNotDriverError as e:
        raise case_not_driver_http(str(e)) from e
    except CaseMarkedError as e:
        raise case_marked_http(e) from e
    except PermissionDeniedException as e:
        raise HTTPException(
            status_code=403,
            detail=str(e),
        )
    except HTTPException:
        raise
    except CommitOutcomeUnknown as unknown:
        logger.error(
            "Turn on case %s: outcome unknown: %s",
            case_id,
            exception_log_name(unknown),
            exc_info=unknown,
        )
        raise _turn_outcome_unknown_http() from unknown
    except ServiceException as e:
        logger.error(
            f"Turn processing failed: {exception_log_name(e)}",
            exc_info=e,
        )
        # Classify off the typed provider metadata (LLMException.status_code /
        # retryable on the __cause__ chain), not the message string — see
        # llm_service_error_http_exception. Covers billing (→402), rate limits,
        # over-capacity, timeouts, provider 4xx/5xx, and schema-parse failures.
        raise llm_service_error_http_exception(e)
    except RawModelContentRefused:
        # A refusal is answered by its own handler: 500 SERVICE_ERROR (#1998).
        raise
    except Exception as e:
        logger.error(
            f"Unexpected error processing turn: {exception_log_name(e)}",
            exc_info=True,
        )
        # The Error ID is the request's own id: the ``X-Correlation-ID``
        # header and every log line of this request carry it (#2278).
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred. Error ID: {current_correlation_id()}",
            headers={
                "x-error-code": "UNEXPECTED_ERROR",
                "Retry-After": "10",
            },
        )
    finally:
        # Only now is the turn fully answered: the settlement has returned
        # and the auto-title has landed, so a duplicate let in from here on
        # finds the receipt. Released any earlier, it could miss the receipt
        # and run the turn again (#1888).
        try:
            if keyed is not None:
                await keyed.release()
        finally:
            if case_hold is not None:
                await case_hold.release()


@router.patch(
    "/{case_id}/evidence/{evidence_id}/classification",
    responses={
        **CASE_NOT_DRIVER_RESPONSE,
        **CASE_NOT_FOUND_RESPONSE,
        **conflict_response(
            *CASE_MARKED_CODES,
            lead="Without an `x-error-code`: the evidence has no stored file to "
            "read again (`conflict_reason: no_backing_file`); nothing was "
            "written. ",
        ),
    },
    # Route-level, ahead of every provider (#1494's shape): the handler also
    # resolves the case service now (ADR-020 D2), and an anonymous caller must
    # be refused before any collaborator resolves. The requester orders the
    # reprocessing's Tier 1 admission only (#2852).
    dependencies=[Depends(require_authentication), Depends(admission_requester)],
)
@trace("api_reclassify_evidence")
async def reclassify_evidence(
    case_id: str,
    evidence_id: str,
    body: Dict[str, Any] = Body(
        ...,
        description=(
            "Request body: {'data_type': '<DataType value>'}. The data_type "
            "must be one of the enum values in faultmaven.models.api.DataType "
            "(e.g. 'logs_and_errors', 'structured_config')."
        ),
    ),
    evidence_reclassifier=Depends(get_evidence_reclassifier),
    case_service: Optional[ICaseService] = Depends(_di_get_case_service_dependency),
    current_user: UserDTO = Depends(require_authentication),
):
    """Reclassify an existing evidence row under a user-specified data type.

    Phase 1.5 — the escape hatch for "the classifier was confidently
    wrong". Re-runs the preprocessing pipeline on the stored raw file
    with ``user_override=data_type``, overwrites the evidence's
    structural index, and appends to its extractor.attempts history.

    Gated by ``FAULTMAVEN_RECLASSIFY_ENABLED``. Returns 404 when the
    flag is off so the endpoint is invisible in production by default.

    Error responses (dispatched by ``api/exception_handlers.py``):

    - ``404`` — feature disabled, case not found or not readable by the
      caller, or evidence not in case (``NotFoundError``). Only the case's
      own carries ``CASE_NOT_FOUND`` (#2806).
    - ``409`` — evidence has no backing file (``ConflictError`` with
      ``conflict_reason="no_backing_file"``, no code), the case is being deleted
      (``CASE_DELETE_IN_PROGRESS``) or archived (``CASE_ARCHIVED``), or this
      session sent the same request moments ago (``DUPLICATE_REQUEST``).
    - ``403`` ``CASE_NOT_DRIVER`` — the caller reads the case but does not
      drive it (``CaseNotDriverError``, ADR-020 D2). A driver who can no
      longer read it gets the case's 404.
    - ``422`` — invalid or missing ``data_type``, OR the case is terminal
      (both ``ValidationException``). A closed or resolved investigation
      accepts questions, not mutation; the terminal refusal is raised after
      the evidence lookup, so a missing evidence id is still a ``404``.
    - ``500`` — storage/preprocessing failure (``ServiceException``).
    """
    from faultmaven.config.settings import get_settings

    settings = get_settings()
    if not settings.preprocessing.reclassify_enabled:
        raise NotFoundError(message="Reclassification endpoint is not enabled")

    data_type_raw = body.get("data_type") if isinstance(body, dict) else None
    if not data_type_raw or not isinstance(data_type_raw, str):
        raise ValidationException("Request body must include 'data_type' (string)")

    try:
        data_type = DataType(data_type_raw)
    except ValueError:
        valid = ", ".join(t.value for t in DataType)
        raise ValidationException(
            f"Unknown data_type '{data_type_raw}'. Valid: {valid}"
        )

    # Whether the caller READS the case, for the driver gate in the service
    # (ADR-020 D2): an assigned driver is admitted only while they still read
    # it. Not a refusal here — the service keeps this route's refusal shapes
    # (404 absent, 403 not the driver) — only the fact the service cannot
    # resolve for itself.
    # Through ``require_case``: a repository failure propagates, so the
    # reclassifier never refuses a reader with the absent case's
    # ``CASE_NOT_FOUND`` (#2806).
    caller_reads_case = False
    if case_service is not None:
        try:
            await case_service.require_case(case_id, current_user.user_id)
            caller_reads_case = True
        except NotFoundError:
            pass
    updated_evidence = await evidence_reclassifier.reclassify_out_of_band(
        case_id=case_id,
        evidence_id=evidence_id,
        user_id=current_user.user_id,
        data_type=data_type,
        caller_reads_case=caller_reads_case,
    )

    return {
        "evidence_id": updated_evidence.evidence_id,
        "source_type": (
            updated_evidence.source_type.value
            if hasattr(updated_evidence.source_type, "value")
            else str(updated_evidence.source_type)
        ),
        "summary": updated_evidence.summary,
        "metadata": updated_evidence.metadata,
    }
