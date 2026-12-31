"""API routes for document-to-runbook conversion and conversion management.

Case→runbook generation is chat-initiated only (the Copilot RESOLVED
affordance → ``MilestoneEngine._handle_runbook_creation``); there is no
case-conversion HTTP endpoint. The Dashboard is view-only for case runbooks.

Endpoints:
- POST   /knowledge/convert                                    Upload and convert document
- GET    /knowledge/conversions                                List user's conversions
- GET    /knowledge/conversions/{id}                           Get conversion details
- GET    /knowledge/conversions/by-case/{case_id}              Get conversion for a case
- PUT    /knowledge/conversions/{id}/drafts/{draft_id}         Edit draft
- POST   /knowledge/drafts/verify-batch                        Batch activate
- POST   /knowledge/conversions/{id}/drafts/{draft_id}/verify  Activate (verify + ingest)
- DELETE /knowledge/conversions/{id}/drafts/{draft_id}         Delete draft
"""

import asyncio
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from faultmaven.api.exception_handlers import (
    global_service_exception_http_exception,
    is_llm_failure,
    is_redaction_limit,
)
from faultmaven.config.idempotency_key import IDEMPOTENCY_REPLAY_UNAVAILABLE
from faultmaven.config.tenant_context import writable_enterprise_id
from faultmaven.exceptions import (
    LLM_CONFIG_ERROR,
    CircuitBreakerError,
    ExternalCallTimeout,
    FaultMavenException,
    RawModelContentRefused,
    ServiceException,
    is_llm_breaker,
)
from faultmaven.infrastructure.concurrency.request_fingerprint import (
    digest_file,
    request_fingerprint,
)
from faultmaven.models.exceptions import LLMProviderError
from faultmaven.modules.auth.contracts import DevUser
from faultmaven.modules.knowledge.api.request_idempotency import (
    IdempotencyKey,
    KeyedRequest,
    keyed_responses,
    open_keyed_request,
    redis_of,
    replay_committed_request,
    replayed,
)
from faultmaven.modules.knowledge.api.routes import (
    INDEX_REFUSAL_RESPONSES,
    with_gate_responses,
)
from faultmaven.modules.knowledge.domain.models.conversion import (
    ConversionErrorCode,
    DraftUpdateRequest,
)
from faultmaven.modules.knowledge.domain.request_receipts import (
    ROUTE_CONVERT,
    KbReceiptKey,
    KbRequestReceipt,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.errors import (
    LLM_NOT_CONFIGURED,
    ConversionRejectedError,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
    ConversionService,
)
from faultmaven.modules.knowledge.domain.services.document_preprocessor import (
    CONVERSION_BUSY_RETRY_AFTER_SECONDS,
    PreparationFailed,
)
from faultmaven.modules.knowledge.exceptions import KbReceiptExistsError
from faultmaven.modules.knowledge.taxonomy import (
    KnowledgeScope,
    RunbookDifficulty,
    RunbookDomain,
    RunbookSeverity,
    SymptomClass,
    render_vocabulary,
    vocabulary,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge", tags=["knowledge-conversion"])

# Allowed MIME types for conversion
CONVERSION_ALLOWED_TYPES = {
    "text/plain",
    "text/markdown",
    "text/html",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# Also accept by extension for ambiguous MIME types
CONVERSION_ALLOWED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".doc",
    ".txt",
    ".md",
    ".html",
    ".htm",
}


def _get_conversion_service(request: Request) -> ConversionService:
    """Dependency: get ConversionService from app state."""
    service = getattr(request.app.state, "conversion_service", None)
    if not service:
        raise HTTPException(
            status_code=503,
            detail="Document conversion service is not available",
        )
    return service


from faultmaven.api.v1.auth_dependencies import require_authentication as _require_auth
from faultmaven.modules.knowledge.api.platform_tier import (
    require_global_authoring_allowed,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

# Every route below declares the gate TWICE: once on the decorator's
# ``dependencies=[...]``, where FastAPI solves it ahead of every handler
# parameter, and once as ``current_user`` where the body reads the principal.
# The decorator copy is what makes an anonymous caller's answer a 401 rather
# than ``_get_conversion_service``'s 503 (#1494); the parameter copy costs
# nothing, because FastAPI caches a dependency per request. Removing either is
# a behaviour change.

# =============================================================================
# POST /knowledge/convert
# =============================================================================


async def _replayed_conversion(
    receipt: KbRequestReceipt, service: ConversionService, user_id: str
) -> JSONResponse:
    """The receipt's job as ``GET /knowledge/conversions/{id}`` reads it now,
    marked a replay (#2452): the receipt holds no copy of its drafts. A job
    that is gone, or whose stored rows no longer parse, is 409
    ``IDEMPOTENCY_REPLAY_UNAVAILABLE``."""
    unavailable = HTTPException(
        status_code=409,
        detail="This conversion committed; reload your conversions.",
        headers={"x-error-code": IDEMPOTENCY_REPLAY_UNAVAILABLE},
    )
    try:
        conversion = (
            await service.get_conversion(receipt.conversion_id, user_id)
            if receipt.conversion_id
            else None
        )
    # A stored JSON list where an object belongs raises TypeError.
    except (ValidationError, ValueError, TypeError) as unreadable:
        # The class only: the message would carry the stored row's values.
        logger.error(
            "Conversion %s cannot be replayed: its rows no longer parse (%s)",
            receipt.conversion_id,
            type(unreadable).__name__,
        )
        raise unavailable from None
    if conversion is None:
        logger.warning(
            "Conversion %s cannot be replayed: its job is gone",
            receipt.conversion_id,
        )
        raise unavailable
    return replayed(receipt, content=conversion.model_dump(mode="json"))


@router.post(
    "/convert",
    status_code=201,
    dependencies=[Depends(_require_auth)],
    responses=keyed_responses(
        created="The conversion job and its drafts.",
        location=False,
        replay_body=(
            "the job as `GET /knowledge/conversions/{conversion_id}` returns it "
            "now: drafts as edited or verified since, discarded drafts left "
            "out, in that read's order (unsorted)"
        ),
        conflicts=(
            f" `{IDEMPOTENCY_REPLAY_UNAVAILABLE}` (the conversion committed and "
            "can no longer be read: reload your conversions)."
            " Without `x-error-code`, `conflict_reason: duplicate_runbook_id`: "
            "a live draft already holds a runbook id this conversion minted."
        ),
        codes=[IDEMPOTENCY_REPLAY_UNAVAILABLE],
    ),
)
async def convert_document(
    file: UploadFile = File(...),
    scope: str = Form(...),
    team_id: Optional[str] = Form(None),
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
    request: Request = None,  # noqa: B008 - app.state carries the claim store
    idempotency_key: IdempotencyKey = None,
):
    """Upload a document and convert it to one or more runbook drafts.

    A draft's title is redacted before the draft is stored (#1981). If that
    check cannot run (the sanitizer or its pseudonym key is unavailable) the
    request answers **503**, a retryable server-side condition, with a generic
    detail, and nothing is saved.

    **Retries (`Idempotency-Key`).** A keyed conversion commits a receipt with
    its job, in the same transaction. A request with a key this caller already
    used for a conversion: the same file and fields, once the job committed →
    **201** with that job as `GET /knowledge/conversions/{conversion_id}`
    returns it now (its drafts as edited, verified or discarded since) and
    `X-Idempotency-Replayed: true`, and no new job or drafts; a different file
    or fields → **409** `IDEMPOTENCY_KEY_REUSE`; the first still running →
    **409** `KB_REQUEST_IN_PROGRESS` with `Retry-After`. Without a key, every
    request converts again.
    """
    # Validate scope. A 400, not the 422 a typed Form field would answer:
    # this form field predates the taxonomy enums and its status is part of
    # the published contract. The allowed set is the enum's.
    if scope not in vocabulary(KnowledgeScope):
        raise HTTPException(
            status_code=400,
            detail=f"scope must be one of: {render_vocabulary(KnowledgeScope)}",
        )

    if scope == "team" and not team_id:
        raise HTTPException(
            status_code=400, detail="team_id is required when scope is 'team'"
        )

    # Access control: global scope is the platform tier — never authorable
    # from a tenant session under multi (#770), admin-only in single-tenant.
    if scope == "global":
        require_global_authoring_allowed()
        if not current_user.is_platform_admin():
            raise HTTPException(
                status_code=403,
                detail="Global KB conversion requires platform admin role",
            )

    # Validate file type
    content_type = file.content_type or ""
    filename = file.filename or "document"
    ext = Path(filename).suffix.lower()

    if (
        content_type not in CONVERSION_ALLOWED_TYPES
        and ext not in CONVERSION_ALLOWED_EXTENSIONS
    ):
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported file type: {content_type or ext}. "
                f"Allowed: PDF, DOCX, TXT, Markdown, HTML"
            ),
        )

    # Per-file size cap, from settings rather than a local literal. Starlette
    # bounds only non-file form fields (see main.py); file parts arrive
    # unbounded, so the ceiling has to be enforced here.
    from faultmaven.config.settings import get_settings as _get_settings

    max_upload_mb = _get_settings().upload.max_upload_size_mb
    max_upload_bytes = max_upload_mb * 1024 * 1024

    def _too_large() -> ConversionRejectedError:
        """The canonical refusal: the except-branch maps it to 413."""
        return ConversionRejectedError(
            f"File exceeds maximum size of {max_upload_mb}MB",
            error_code=ConversionErrorCode.FILE_TOO_LARGE,
        )

    tmp_path: Optional[Path] = None
    # The keyed conversion's claim, released in ``finally`` (#2433).
    keyed: Optional[KeyedRequest] = None
    try:
        # Refuse before reading anything. Starlette populates file.size for
        # spooled uploads, so the common case never touches memory or disk.
        if file.size is not None and file.size > max_upload_bytes:
            raise _too_large()

        # Save upload to temp file. Streamed off the event loop rather than
        # read() into a bytes object, so the whole upload is never resident.
        # The log names the temp file, so of the user's file name it holds an
        # allowed extension and nothing else (#3614).
        suffix = ext if ext in CONVERSION_ALLOWED_EXTENSIONS else ""
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            await asyncio.to_thread(shutil.copyfileobj, file.file, tmp)
            tmp_path = Path(tmp.name)

        # Fallback for uploads that arrive without a declared size.
        if file.size is None and tmp_path.stat().st_size > max_upload_bytes:
            raise _too_large()

        # The idempotency step (#2433), as the upload route's. The file is
        # fingerprinted from the temp file, off the event loop, so it is still
        # never resident in memory.
        if idempotency_key:
            digest = await asyncio.to_thread(digest_file, filename, tmp_path)
            keyed = await open_keyed_request(
                redis=redis_of(request),
                receipt_key=KbReceiptKey(
                    enterprise_id=writable_enterprise_id(None),
                    author_id=current_user.user_id,
                    route_name=ROUTE_CONVERT,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint(
                        {
                            "scope": scope,
                            "team_id": team_id,
                            "content_type": content_type,
                        },
                        [digest],
                    ),
                ),
                lookup=service.get_request_receipt,
            )
            if keyed.replay is not None:
                return await _replayed_conversion(
                    keyed.replay, service, current_user.user_id
                )

        result = await service.convert_document(
            file_path=tmp_path,
            content_type=content_type,
            original_filename=filename,
            scope=scope,
            user_id=current_user.user_id,
            enterprise_id=getattr(current_user, "enterprise_id", None),
            team_id=team_id,
            receipt_key=keyed.receipt_key if keyed is not None else None,
        )

        # JSON mode, as the replay and ``GET /conversions/{id}`` answer.
        return result.model_dump(mode="json")

    except HTTPException:
        # The idempotency step's 409s; and defensive: the blanket handler
        # below returns a 500 for anything it catches, so an HTTPException
        # raised here would be silently rewritten without this clause.
        raise

    except KbReceiptExistsError:
        # Another conversion under this key published while this one ran
        # without a claim; nothing of this one did. Answered as its retry.
        return await _replayed_conversion(
            await replay_committed_request(
                keyed=keyed, lookup=service.get_request_receipt
            ),
            service,
            current_user.user_id,
        )

    except FaultMavenException as e:
        # Typed service exceptions (AuthorizationError for a team the caller
        # doesn't belong to, ValidationException for team publishing being
        # unavailable) propagate to the global handlers for canonical 403/422
        # translation instead of being swallowed into a 500 below. The LLM's
        # own deadline is the one with no handler: answered here (#1632).
        if isinstance(e, ExternalCallTimeout) and is_llm_failure(e):
            logger.error(f"Conversion failed: {exception_log_name(e)}", exc_info=True)
            raise global_service_exception_http_exception(e) from e
        raise

    except ConversionRejectedError as e:
        error_code = getattr(e, "error_code", "UNKNOWN")
        status_map = {
            ConversionErrorCode.FILE_TOO_LARGE: 413,
            ConversionErrorCode.DOCUMENT_TOO_LONG: 413,
            ConversionErrorCode.UNSUPPORTED_FORMAT: 415,
            ConversionErrorCode.LLM_UNAVAILABLE: 503,
            ConversionErrorCode.CONVERSION_BUSY: 503,
            ConversionErrorCode.FILE_EMPTY: 422,
            ConversionErrorCode.FILE_CORRUPT: 422,
            ConversionErrorCode.ENCODING_ERROR: 422,
            ConversionErrorCode.NO_TEXT_LAYER: 422,
            ConversionErrorCode.DOCUMENT_TOO_SHORT: 422,
            ConversionErrorCode.DOCUMENT_TOO_COMPLEX: 422,
            ConversionErrorCode.NOT_ACTIONABLE: 422,
            ConversionErrorCode.NO_FAILURE_MODES: 422,
            ConversionErrorCode.NO_TECHNICAL_CONTENT: 422,
            ConversionErrorCode.ALREADY_A_RUNBOOK: 422,
            ConversionErrorCode.LLM_PARSE_ERROR: 422,
        }
        status = status_map.get(error_code, 422)
        # Safe in place, and allowlisted as such in
        # ``tests/unit/api/test_api_surface_error_text_not_echoed.py``:
        # ``ConversionRejectedError`` is a TYPED domain exception whose every
        # construction is a hand-written caller-facing sentence ("No LLM
        # provider is configured. Set CHAT_PROVIDER…"), which is the whole
        # point of the error-code map above. That held for ten of the eleven
        # construction sites; the eleventh interpolated a parse exception and
        # was made static under #1400, so the promise this arm relies on is
        # now true for all of them. The broad ``except Exception`` directly
        # below is separately sanitised.
        return JSONResponse(
            status_code=status,
            content={"detail": str(e), "error_code": error_code},
            headers=(
                {"Retry-After": str(CONVERSION_BUSY_RETRY_AFTER_SECONDS)}
                if error_code == ConversionErrorCode.CONVERSION_BUSY
                else None
            ),
        )

    except RawModelContentRefused:
        # A refusal is answered by its own handler: 500 SERVICE_ERROR (#1998).
        raise
    except PreparationFailed:
        # A worker death not known to be the document's: the global 500, with
        # the request id and no advice (#2622).
        raise
    except Exception as e:
        logger.error(f"Conversion failed: {exception_log_name(e)}", exc_info=True)
        # The LLM failures that are not FaultMavenExceptions (#1632). The LLM
        # layer's configuration error, raised or latched by the open LLM
        # breaker, is Step 0's refusal in either state; anything else on an
        # LLM chain answers as an LLMException passed above does, where an
        # outer typed declaration decides. Another service's breaker keeps
        # the 500 below.
        if getattr(e, "error_code", None) == LLM_CONFIG_ERROR and (
            isinstance(e, LLMProviderError)
            or (isinstance(e, CircuitBreakerError) and is_llm_breaker(e))
        ):
            return JSONResponse(
                status_code=503,
                content={
                    "detail": LLM_NOT_CONFIGURED,
                    "error_code": ConversionErrorCode.LLM_UNAVAILABLE,
                },
            )
        # A text redaction could not read in time is the document's: 422.
        if is_llm_failure(e) or is_redaction_limit(e):
            raise global_service_exception_http_exception(e) from e
        return JSONResponse(
            status_code=500,
            content={
                "detail": "Document conversion failed. Please try again.",
                "error_code": ConversionErrorCode.LLM_GENERATION_FAILED,
            },
        )

    finally:
        # Only now is the conversion fully answered, its receipt committed.
        if keyed is not None:
            await keyed.release()
        # Clean up temp file. Unset when the pre-read size refusal fired, in
        # which case there is nothing on disk to remove.
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


# =============================================================================
# GET /knowledge/conversions
# =============================================================================


@router.get("/conversions", dependencies=[Depends(_require_auth)])
async def list_conversions(
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0, ge=0),
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """List the current user's conversion jobs."""
    return await service.list_conversions(
        user_id=current_user.user_id,
        limit=limit,
        offset=offset,
    )


# =============================================================================
# GET /knowledge/drafts — flat list of all user's drafts
# =============================================================================


@router.get("/drafts", dependencies=[Depends(_require_auth)])
async def list_all_drafts(
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """List all non-deleted drafts across all conversion jobs."""
    return await service.list_all_drafts(user_id=current_user.user_id)


# =============================================================================
# POST /knowledge/scan — import the standalone runbook directory as drafts
# =============================================================================


@router.post(
    "/scan",
    dependencies=[Depends(_require_auth)],
    responses=with_gate_responses({}, statuses=(503,)),
)
async def scan_for_runbooks(
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Import the .md files under data/knowledge/ as drafts (standalone only).

    Each file that is not already a live draft or a published runbook becomes a
    draft holding the file's text, so it appears in the Drafts tab for review.
    The import never changes an existing draft (#1950).

    Under ``TENANT_PROVIDER=multi`` the API has no runbook directory — its
    replicas share no disk — so the service refuses with a
    ``ValidationException``, which the global handler answers as 422.

    Global-scope files (the platform corpus) are minted into drafts only for a
    platform operator (#770). Non-global discovery is unaffected.

    A file under ``personal_<id>/`` or ``user_<id>/`` is imported as a personal
    draft. A file under ``team_<id>/`` is imported as a **personal** draft too
    (#1986): the scan runs only where there are no teams, so no team exists to
    share it with, and a team-scope runbook with no team would be visible to
    its owner alone. The response's ``notes`` list names each such file
    ("team_x/foo.md imported as personal: ..."); ``errors`` names the files
    that were not imported.

    Each draft's title is redacted before its row is written (#1981). If that
    check cannot run (the sanitizer or its pseudonym key is unavailable) the
    scan answers **503**, a retryable server-side condition, with a generic
    detail. It can do so MID-WALK: the files imported before the failing one
    stay imported (each is its own draft), and a second scan skips them and
    imports the rest.

    A file the runbook check stops for its input alone is listed in
    ``errors``; a check that is busy or cannot run stops the scan the same way,
    with **503** ``RUNBOOK_VALIDATION_BUSY`` or
    ``RUNBOOK_VALIDATION_UNAVAILABLE`` + ``Retry-After`` (#2661), and a check
    that raises with the generic **500** ``SERVICE_ERROR``.
    """
    return await service.scan_for_runbooks(
        user_id=current_user.user_id,
        enterprise_id=getattr(current_user, "enterprise_id", None),
        is_platform_admin=current_user.is_platform_admin(),
    )


# =============================================================================
# GET /knowledge/conversions/{conversion_id}
# =============================================================================


@router.get(
    "/conversions/{conversion_id}",
    dependencies=[Depends(_require_auth)],
    responses=with_gate_responses({}),
)
async def get_conversion(
    conversion_id: str,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Get conversion job details with all drafts.

    Every draft is stored with its score. Only a knowledge-base upload's draft
    stored before #2661, which has none, is checked on its first read, so that
    read alone can answer the runbook check's 422, 503 or 500. Its score, or
    the 422's refusal, is then stored: a stored refusal answers the same 422
    on every later read, with no check."""
    result = await service.get_conversion(
        conversion_id=conversion_id,
        user_id=current_user.user_id,
    )
    if not result:
        raise HTTPException(status_code=404, detail="Conversion not found")
    # JSON mode, as ``POST /knowledge/convert`` answers: ``created_at`` in Z.
    return result.model_dump(mode="json")


# =============================================================================
# PUT /knowledge/conversions/{id}/drafts/{draft_id}
# =============================================================================


@router.put(
    "/conversions/{conversion_id}/drafts/{draft_id}",
    dependencies=[Depends(_require_auth)],
    responses=with_gate_responses({}),
)
async def update_draft(
    conversion_id: str,
    draft_id: str,
    body: DraftUpdateRequest,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Update draft content. Re-runs validation and quality scoring.

    Editing a global-scope draft is platform-corpus authoring, so the service
    applies the global-authoring gate once the job's scope is loaded (#785);
    the resulting AuthorizationError maps to 403 via the global handlers.
    """
    result = await service.update_draft(
        conversion_id=conversion_id,
        draft_id=draft_id,
        user_id=current_user.user_id,
        content=body.content,
        is_platform_admin=current_user.is_platform_admin(),
    )
    if not result:
        raise HTTPException(status_code=404, detail="Draft not found")
    return result.model_dump()


# =============================================================================
# POST /knowledge/drafts/verify-batch
# =============================================================================


class BatchDraftRef(BaseModel):
    conversion_id: str
    draft_id: str


class BatchVerifyRequest(BaseModel):
    draft_ids: list[BatchDraftRef] = Field(min_length=1, max_length=100)


@router.post("/drafts/verify-batch", dependencies=[Depends(_require_auth)])
async def verify_batch(
    body: BatchVerifyRequest,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Activate multiple drafts sequentially (verify + ingest into KB).

    With ``INDEX_REQUEST_WINDOW_SECONDS`` set, the drafts share the request's
    window (#2055): a draft the window has no room left for is ``deferred``
    (unverified; verify it again), as is every draft after it, and the envelope
    counts them in ``deferred``. A draft too large for any window is
    ``failed``. From the first draft the runbook check is busy for or cannot
    run on, every draft is ``deferred`` too; one it stops for its input alone
    is ``failed`` with the reason's sentence, and one whose check raised is
    ``failed`` by the error's class (#2661). A draft whose verified text would
    be longer than a draft may be (100,000 characters) is ``failed`` with the
    refusal's sentence, and stays a draft (#3155).
    """
    result = await service.verify_batch(
        draft_refs=[(ref.conversion_id, ref.draft_id) for ref in body.draft_ids],
        user_id=current_user.user_id,
        is_platform_admin=current_user.is_platform_admin(),
    )
    return result


# =============================================================================
# POST /knowledge/conversions/{id}/drafts/{draft_id}/verify
# =============================================================================


@router.post(
    "/conversions/{conversion_id}/drafts/{draft_id}/verify",
    dependencies=[Depends(_require_auth)],
    responses=with_gate_responses(INDEX_REFUSAL_RESPONSES),
)
async def verify_draft(
    conversion_id: str,
    draft_id: str,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Promote draft to verified status and trigger ingestion into ChromaDB.

    Verifying a draft publishes it into the KB at the job's scope; a global
    draft is the platform corpus, so the service refuses (AuthorizationError →
    403) unless the caller may author global scope (admin single-tenant; never
    a tenant session under multi, #770).

    Service-layer typed exceptions (AuthorizationError, NotFoundError,
    ConflictError, ValidationException) propagate to the global handlers in
    api/exception_handlers.py for canonical translation to 403 / 404 / 409 /
    422 respectively. The route no longer catches ValueError; see
    docs/architecture/specifications/exception-contract.md.

    The published title is redacted before anything is written (#1981). If that
    check cannot run (the sanitizer or its pseudonym key is unavailable) the
    request answers **503**, a retryable server-side condition, with a generic
    detail, and the draft stays a draft.

    Verifying rewrites the frontmatter, which can lengthen the text; a verified
    text longer than a draft may be (100,000 characters) is refused **422**
    before anything is written, its detail naming both lengths, and the draft
    stays a draft (#3155).

    With ``INDEX_REQUEST_WINDOW_SECONDS`` set, a draft whose indexing would not
    fit the window is refused before anything is written, and stays a draft:
    **413** ``KNOWLEDGE_DOCUMENT_TOO_LARGE`` or **503**
    ``KNOWLEDGE_INDEXING_BUSY`` + ``Retry-After`` (#2055). An embed that failed
    is **503** ``KNOWLEDGE_EMBEDDER_UNAVAILABLE`` or
    ``KNOWLEDGE_EMBEDDER_TIMEOUT``, its detail a sentence per cause, and the
    draft stays a draft (#2461).
    """
    result = await service.verify_draft(
        conversion_id=conversion_id,
        draft_id=draft_id,
        user_id=current_user.user_id,
        is_platform_admin=current_user.is_platform_admin(),
    )
    if not result:
        raise HTTPException(
            status_code=500,
            detail="Verification completed but no response returned",
        )
    return result.model_dump()


# =============================================================================
# DELETE /knowledge/conversions/{id}/drafts/{draft_id}
# =============================================================================


@router.delete(
    "/conversions/{conversion_id}/drafts/{draft_id}",
    status_code=204,
    dependencies=[Depends(_require_auth)],
)
async def delete_draft(
    conversion_id: str,
    draft_id: str,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Delete a conversion draft.

    Deleting a global-scope draft is platform-corpus authoring — the service
    applies the global-authoring gate once the job's scope is loaded, same as
    edit (#785) and verify.

    Before the draft changes, the model-call traces of its conversion are
    deleted (#2575). Every draft of a conversion was generated from the whole
    document, so the traces of its other drafts go too. When they cannot be
    deleted (the trace backend is unreachable, or did not initialize) the
    request answers **500** "Failed to delete draft" and the draft is
    untouched, so a retry can finish it.
    """
    try:
        success = await service.delete_draft(
            conversion_id=conversion_id,
            draft_id=draft_id,
            user_id=current_user.user_id,
            is_platform_admin=current_user.is_platform_admin(),
        )
    except ServiceException as e:
        logger.error(
            f"Failed to delete draft {loggable_id(draft_id)}: {exception_log_name(e)}",
            exc_info=e,
        )
        raise HTTPException(status_code=500, detail="Failed to delete draft")
    if not success:
        raise HTTPException(status_code=404, detail="Draft not found")


# =============================================================================
# POST /knowledge/runbooks/create — Manual runbook creation
# =============================================================================


class RunbookCreateRequest(BaseModel):
    """A runbook authored field by field (the dashboard's Create form).

    The closed vocabularies are typed with the taxonomy enums, so the request
    schema publishes the allowed values and an off-vocabulary value is a 422
    here rather than a draft that fails validation (#1886).
    """

    title: str = Field(min_length=10, max_length=100)
    domain: RunbookDomain
    service: str
    symptom_class: list[SymptomClass] = Field(min_length=1)
    severity: RunbookSeverity
    scope: KnowledgeScope
    tags: list[str] = Field(default_factory=list)
    difficulty: RunbookDifficulty = RunbookDifficulty.INTERMEDIATE
    symptom_recognition: str = Field(min_length=10)
    applicability: str = Field(min_length=10)
    diagnostic_steps: str = Field(min_length=10)
    causes: str = Field(
        min_length=10,
        description=(
            "Pre-formatted markdown with ### Cause N subsections (one ROOT each). "
            "Each cause needs Statement, an optional Chain (root->D rungs), "
            "Indicators (per-rung, [Step N]-anchored), and quadrant-tagged "
            "Interventions (remediation/defensive_fix/mitigation/loop_break). "
            "Include ### Cause Z: Unidentified with a [Default] indicator as fallback."
        ),
    )
    prevention: str = Field(min_length=10)
    team_id: Optional[str] = None


@router.post(
    "/runbooks/create",
    status_code=201,
    dependencies=[Depends(_require_auth)],
    responses=with_gate_responses({}),
)
async def create_runbook_manually(
    body: RunbookCreateRequest,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Create a runbook manually from template fields. Returns a draft for review.

    The title is redacted before the draft, its id and its text are made
    (#1981). If that check cannot run (the sanitizer or its pseudonym key is
    unavailable) the request answers **503**, a retryable server-side condition,
    with a generic detail, and nothing is saved.
    """
    # Access control: global scope is the platform tier — never authorable
    # from a tenant session under multi (#770), admin-only in single-tenant.
    if body.scope == KnowledgeScope.GLOBAL:
        require_global_authoring_allowed()
        if not current_user.is_platform_admin():
            raise HTTPException(
                status_code=403,
                detail="Global KB runbook creation requires platform admin role",
            )
    if body.scope == KnowledgeScope.TEAM and not body.team_id:
        raise HTTPException(
            status_code=400, detail="team_id is required for team scope"
        )

    try:
        result = await service.create_runbook_from_template(
            title=body.title,
            domain=body.domain.value,
            service_name=body.service,
            symptom_class=[item.value for item in body.symptom_class],
            severity=body.severity.value,
            scope=body.scope.value,
            tags=body.tags,
            difficulty=body.difficulty.value,
            symptom_recognition=body.symptom_recognition,
            applicability=body.applicability,
            diagnostic_steps=body.diagnostic_steps,
            causes=body.causes,
            prevention=body.prevention,
            user_id=current_user.user_id,
            enterprise_id=getattr(current_user, "enterprise_id", None),
            team_id=body.team_id,
        )
        return {
            "conversion_id": result["conversion_id"],
            "draft": result["draft"].model_dump(),
        }
    except FaultMavenException:
        # See convert_document — typed refusals (team membership,
        # team-publishing unavailable) map to 403/422, not 500.
        raise
    except Exception as e:
        logger.error(
            f"Manual runbook creation failed: {exception_log_name(e)}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Runbook creation failed")


# =============================================================================
# GET /knowledge/conversions/by-case/{case_id} — Get conversion for a case
# =============================================================================


@router.get("/conversions/by-case/{case_id}", dependencies=[Depends(_require_auth)])
async def get_conversion_by_case(
    case_id: str,
    service: ConversionService = Depends(_get_conversion_service),
    current_user: DevUser = Depends(_require_auth),
):
    """Get the conversion job and drafts for a specific case: its latest job,
    as `GET /knowledge/conversions/{conversion_id}` returns it."""
    result = await service.get_conversion_by_case(
        case_id=case_id,
        user_id=current_user.user_id,
    )
    if not result:
        raise HTTPException(status_code=404, detail="No conversion found for this case")
    # JSON mode, as ``GET /conversions/{id}`` answers: ``created_at`` in Z.
    return result.model_dump(mode="json")
