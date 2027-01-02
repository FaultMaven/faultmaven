"""kb_management.py

Purpose: Knowledge base endpoints

Requirements:
--------------------------------------------------------------------------------
• Handle document uploads
• Provide job status checks
• Manage knowledge base documents

Key Components:
--------------------------------------------------------------------------------
  router = APIRouter()
  @router.post('/kb/documents')

Technology Stack:
--------------------------------------------------------------------------------
FastAPI, Pydantic

Core Design Principles:
--------------------------------------------------------------------------------
• Privacy-First: Sanitize all external-bound data
• Resilience: Implement retries and fallbacks
• Extensibility: Use interfaces for pluggable components
• Observability: Add tracing spans for key operations
"""

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel

from faultmaven.api.exception_handlers import DATABASE_UNAVAILABLE, MAX_DETAIL_CHARS
from faultmaven.api.v1.auth_dependencies import (
    get_current_user_optional,
    require_authentication,
)
from faultmaven.api.v1.utils.parsing import parse_comma_separated_tags
from faultmaven.config.tenant_context import writable_enterprise_id
from faultmaven.exceptions import (
    AuthorizationError,
    CommitOutcomeUnknown,
    ValidationException,
)
from faultmaven.infrastructure.concurrency.inflight import (
    DELETE_UNAVAILABLE_RETRY_AFTER_SECONDS,
)
from faultmaven.infrastructure.concurrency.request_fingerprint import (
    request_fingerprint,
)
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.models import KnowledgeBaseDocument, SearchRequest
from faultmaven.models.api import DocumentSnippetResponse
from faultmaven.models.exceptions import (
    EMBEDDER_FAILURE_CODES,
    EmbedderUnavailable,
    IndexAdmissionRefused,
    KnowledgeBaseError,
)
from faultmaven.modules.auth.contracts import DevUser, is_team_member
from faultmaven.modules.knowledge.api.platform_tier import (
    require_global_authoring_allowed,
)
from faultmaven.modules.knowledge.api.request_idempotency import (
    IdempotencyKey,
    KeyedRequest,
    keyed_responses,
    open_keyed_request,
    redis_of,
    replay_committed_request,
    replayed,
)
from faultmaven.modules.knowledge.domain.document_write import (
    ensure_document_write_allowed,
)
from faultmaven.modules.knowledge.domain.request_receipts import (
    ROUTE_UPLOAD,
    KbReceiptKey,
)
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.knowledge.exceptions import (
    DocumentDeleteUnavailable,
    GateFailed,
    GateOutputTooLarge,
    GateRefused,
    GateTimedOut,
    GateTooLarge,
    GateUnavailable,
    IngestOutcomeUnknown,
    ItemTitleScrubUnavailable,
    KbReceiptExistsError,
    RunbookQualityError,
)
from faultmaven.modules.knowledge.taxonomy import (
    KnowledgeScope,
    render_vocabulary,
    vocabulary,
)
from faultmaven.utils.exception_name import (
    exception_class_name,
    exception_log_name,
)
from faultmaven.utils.line_endings import decode_text
from faultmaven.utils.loggable_key import loggable_id, loggable_media_type

router = APIRouter(prefix="/knowledge", tags=["knowledge_base"])


#: What an author has to produce for the quality gate to pass, rendered into
#: the upload route's 422 body.
RUNBOOK_QUALITY_HELP = (
    "The content must be a valid runbook with YAML frontmatter "
    "(id, title, domain, service, symptom_class, severity, scope, "
    "version, last_updated, verified_by, status) and required sections "
    "(Symptom Recognition, Applicability, Diagnostic Steps, Causes, "
    "Prevention, Sources). "
    "Use Write Runbook to create one from the template, or "
    "Convert to Runbook to generate from a source document."
)


#: What an author has to do when an edit's body is refused for holding a
#: credential (#2012), rendered into the update route's 422 body.
RUNBOOK_SECURITY_HELP = (
    "Replace each credential with a placeholder such as <PASSWORD> or "
    "${DB_PASSWORD}, and rotate it: it has been exposed. Remove any "
    "destructive command. The runbook is unchanged."
)


#: The answers of a route that indexes a document, when indexing it would not
#: fit ``INDEX_REQUEST_WINDOW_SECONDS`` (#2055): ``IndexAdmissionRefused``,
#: raised before anything is written; or when its embed failed (#2461):
#: ``EmbedderUnavailable``. Each route says what its 503 body carries.
INDEX_REFUSAL_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    413: {
        "description": (
            "Too large; nothing was saved. `x-error-code: "
            "KNOWLEDGE_DOCUMENT_TOO_LARGE`: indexing the document alone would "
            "not fit this deployment's request window, however long the client "
            "waits; split it into smaller documents. Without that code, the "
            "request exceeds MAX_UPLOAD_SIZE_MB."
        ),
        "headers": {
            "x-error-code": {
                "description": "KNOWLEDGE_DOCUMENT_TOO_LARGE, when sent.",
                "schema": {"type": "string"},
            }
        },
    },
    503: {
        "description": (
            "Unavailable; nothing was saved. `x-error-code: "
            "KNOWLEDGE_INDEXING_BUSY`: within the request window there is no "
            "room for this document because other indexing is queued on this "
            "server, or an encode is stuck past its time bound; retry after "
            "`Retry-After` seconds. `KNOWLEDGE_EMBEDDER_UNAVAILABLE` or "
            "`KNOWLEDGE_EMBEDDER_TIMEOUT`: preparing the document for search "
            "failed or timed out; on upload and draft verify the detail tells "
            "the user whether to retry or split the document."
        ),
        "headers": {
            "x-error-code": {
                "description": (
                    "KNOWLEDGE_INDEXING_BUSY, KNOWLEDGE_EMBEDDER_UNAVAILABLE or "
                    "KNOWLEDGE_EMBEDDER_TIMEOUT, when sent."
                ),
                "schema": {"type": "string"},
            },
            "Retry-After": {
                "description": "Seconds, with KNOWLEDGE_INDEXING_BUSY.",
                "schema": {"type": "integer"},
            },
        },
    },
}


class RefusalDetail(BaseModel):
    """A 422 that names what to fix in `detail` alone: the runbook body
    refused for its content, or a draft past its bound."""

    detail: str


class RunbookCheckRefusal(BaseModel):
    """The 422 of a runbook check stopped for the document alone (#2661):
    `detail`, `message` and `help` are the reason's sentence, which is also the
    one entry of `errors`."""

    error: str
    detail: str
    message: str
    errors: List[str]
    warnings: List[str]
    help: str
    reason: Literal[GateTimedOut.reason, GateOutputTooLarge.reason, GateTooLarge.reason]


#: The answers of a route that runs the runbook gate (#2661): raised by
#: ``runbook_gate`` and answered by ``api.exception_handlers``. Nothing is saved.
GATE_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    # Any of the three: the gate's refusal joins the request-binding 422 and
    # the `detail` one these routes already answer, which it does not replace.
    422: {
        "content": {
            "application/json": {
                "schema": {
                    "anyOf": [
                        {"$ref": "#/components/schemas/HTTPValidationError"},
                        RefusalDetail.model_json_schema(),
                        RunbookCheckRefusal.model_json_schema(),
                    ]
                }
            }
        },
        "description": (
            "With `reason`, the runbook check stopped for the document alone, "
            "and nothing was saved: `validation_timeout` (it took too long to "
            "check), `validation_output_too_large` (too many problems to list) "
            "or `validation_too_large` (too large to check). Split it into "
            "smaller runbooks. Any other 422 carries `detail` alone."
        ),
    },
    503: {
        "description": (
            "Nothing was saved. `x-error-code: RUNBOOK_VALIDATION_BUSY`: no "
            "runbook check was free within its wait; "
            "`RUNBOOK_VALIDATION_UNAVAILABLE`: the check could not run. Retry "
            "after `Retry-After` seconds."
        ),
        "headers": {
            "x-error-code": {
                "description": "RUNBOOK_VALIDATION_BUSY or "
                "RUNBOOK_VALIDATION_UNAVAILABLE, when sent.",
                "schema": {"type": "string"},
            },
            "Retry-After": {
                "description": "Seconds, with RUNBOOK_VALIDATION_BUSY or "
                "RUNBOOK_VALIDATION_UNAVAILABLE.",
                "schema": {"type": "integer"},
            },
        },
    },
}


def with_gate_responses(
    responses: Dict[int | str, Dict[str, Any]], statuses: tuple = (422, 503)
) -> Dict[int | str, Dict[str, Any]]:
    """``responses`` and the ``GATE_RESPONSES`` of ``statuses``: a status or a
    header both declare keeps both descriptions."""
    merged = dict(responses)
    for status in statuses:
        gate, mine = GATE_RESPONSES[status], merged.get(status, {})
        headers = dict(mine.get("headers", {}))
        for name, header in gate.get("headers", {}).items():
            if name in headers:
                text = f"{headers[name]['description']} {header['description']}"
                header = {**header, "description": text}
            headers[name] = header
        description = " ".join(
            filter(None, [mine.get("description"), gate["description"]])
        )
        merged[status] = {**mine, **gate, "description": description}
        if headers:
            merged[status]["headers"] = headers
    return merged


_QUALITY_MESSAGE = "Runbook does not meet quality standards"


def _cut_suffix(left_out: int, verb: str) -> str:
    finding = "finding" if left_out == 1 else "findings"
    return (
        f" … and {left_out} more {finding}; fix these and {verb} again to see the rest."
    )


def _bounded_quality_message(errors: List[str], verb: str) -> str:
    """Every error, or as many whole ones as fit in ``MAX_DETAIL_CHARS``, all
    counted, and how many were left out (#3016): the handler cuts at the same
    bound mid-finding. ``verb`` is what to do again ("upload", "save")."""
    message = _QUALITY_MESSAGE + (f": {'; '.join(errors)}" if errors else "")
    if len(message) <= MAX_DETAIL_CHARS:
        return message
    kept, length = 0, len(_QUALITY_MESSAGE)
    for error in errors:
        added = len(": " if kept == 0 else "; ") + len(error)
        left_out = len(errors) - kept - 1
        if length + added + len(_cut_suffix(left_out, verb)) > MAX_DETAIL_CHARS:
            break
        kept, length = kept + 1, length + added
    shown = f": {'; '.join(errors[:kept])}" if kept else ""
    return _QUALITY_MESSAGE + shown + _cut_suffix(len(errors) - kept, verb)


def runbook_quality_detail(
    error: RunbookQualityError,
    help_text: str = RUNBOOK_QUALITY_HELP,
    verb: str = "upload",
) -> dict:
    """Render a gate refusal as the structured 422 body.

    The full gate runs in ONE place (``KnowledgeService.upload_document``); its
    security half also refuses an edit's body (``update_document_metadata``,
    #2012), with ``help_text`` saying what to change and ``verb`` "save".
    ``RunbookQualityError`` carries ``errors``/``warnings`` for exactly this —
    the generic ``ValidationException`` handler would flatten them into
    ``str(exc)`` and lose the per-error structure a client renders.

    The errors are in ``message`` too, as many as fit
    (``_bounded_quality_message``): the app's ``http_exception_handler``
    answers a dict ``detail`` with its ``message`` alone, and that is the text
    a client shows (the dashboard's save error). Each error names a finding's
    type and line, never a credential's text (#2012 review F6).
    """
    return {
        "message": _bounded_quality_message(error.errors, verb),
        "errors": error.errors,
        "warnings": error.warnings,
        "help": help_text,
    }


# Local dependency function to avoid circular imports
# Cannot import from api.v1.dependencies due to circular dependency chain:
# api.v1.dependencies → services → case → persistence → knowledge → api/routes → api.v1.dependencies
async def get_knowledge_service(request: Request) -> KnowledgeService:
    """Get KnowledgeService instance from app.state (Composition Root).

    ``None`` means the container composed without a knowledge service — every
    KB route is unserviceable, and saying so is the whole point. This used to
    be papered over one layer up, where the container substituted an in-memory
    stub that answered reads with invented content (#899); a 503 an operator
    can act on is strictly better than a 200 nobody can trust.

    A route that requires a caller declares the gate on its decorator as well
    as ``current_user``. FastAPI solves ``dependencies=[...]`` first, so the
    gate resolves before this provider whatever it does: with the knowledge
    base down, an anonymous caller still gets 401, not this 503 (#1494). The
    parameter copy is cached per request, so the gate runs once.
    """
    service = getattr(request.app.state, "knowledge_service", None)
    if service is None:
        raise HTTPException(
            status_code=503,
            detail="Knowledge base unavailable",
        )
    return service


async def _resolve_team_ids(request: Request, user_id: Optional[str]) -> List[str]:
    """Resolve the caller's team memberships for read-visibility checks.

    One resolver for every document surface (list, id-addressed read, write,
    bulk) so the team arm of the visibility rule cannot drift between them.
    """
    if not user_id:
        return []
    team_service = getattr(request.app.state, "team_service", None)
    if not team_service:
        return []
    return await team_service.list_all_user_team_ids(user_id)


async def _authorize_document_write(
    document: Dict[str, Any],
    document_id: str,
    request: Request,
    knowledge_service: KnowledgeService,
    current_user: DevUser,
) -> None:
    """Apply the write policy to an already-loaded document, 404-safe (#867).

    Policy-first ordering is deliberate: the single-tenant operator override
    applies to documents the operator cannot list, so a visibility-first load
    would 404 legitimate operator writes. Only on refusal do we re-check read
    visibility — an actor who cannot see the target gets the same answer as
    for an absent id, so a 403 never confirms that the document exists. The
    extra query therefore runs only on the refusal path.

    Raises:
        HTTPException: 404 when the refused target is also invisible.
        AuthorizationError: re-raised otherwise; the global handler maps it
            to HTTP 403.
    """
    try:
        ensure_document_write_allowed(
            scope=document.get("scope", "global"),
            owner_id=document.get("owner_id"),
            actor_user_id=current_user.user_id,
            is_platform_admin=current_user.is_platform_admin(),
        )
    except AuthorizationError:
        team_ids = await _resolve_team_ids(request, current_user.user_id)
        visible = await knowledge_service.get_document_visible(
            document_id, user=current_user, team_ids=team_ids
        )
        if visible is None:
            raise HTTPException(status_code=404, detail="Document not found")
        raise


# Upper bound on a bulk write batch. The bounded surface is per-target DB work
# — a document load per id, plus a visibility query per refusal — reachable by
# any authenticated caller since #866 moved these routes off platform_admin.
# Nothing else bounds it: MAX_UPLOAD_SIZE_MB is multipart-only and the rate
# limiter counts requests, not targets within one.
MAX_BULK_DOCUMENT_IDS = 200


def _normalize_bulk_document_ids(document_ids: Any) -> List[str]:
    """Validate, cap and de-duplicate a bulk batch (#866).

    The cap is applied to the RAW list, before dedupe: capping the deduped list
    would still let a caller submit an unbounded one and make the server pay
    for collapsing it.

    Dedupe preserves first-seen order, so the per-target gate runs — and each
    refusal is reported — once per unique id. It also removes a timing oracle:
    an existing-but-invisible target costs two DB round trips against one for
    an absent id, and repeating a single id would otherwise scale that
    difference into a measurable signal despite the identical response strings.
    """
    if not isinstance(document_ids, list) or not all(
        isinstance(doc_id, str) for doc_id in document_ids
    ):
        raise HTTPException(
            status_code=400, detail="document_ids must be a list of strings"
        )
    if len(document_ids) > MAX_BULK_DOCUMENT_IDS:
        raise HTTPException(
            status_code=400,
            detail=(f"Too many documents: at most {MAX_BULK_DOCUMENT_IDS} per request"),
        )
    return list(dict.fromkeys(document_ids))


async def _partition_bulk_targets(
    document_ids: List[str],
    request: Request,
    knowledge_service: KnowledgeService,
    current_user: DevUser,
) -> tuple[List[str], List[str]]:
    """Split bulk targets into (permitted ids, per-target refusal messages).

    The bulk routes are semantically a loop over the single-document write
    routes, so they run the same per-document policy (#866) before anything
    reaches the service — only permitted ids are passed on.

    Refusals carry no existence oracle: a target the actor cannot even see is
    reported with the identical message as an absent one.
    """
    team_ids = await _resolve_team_ids(request, current_user.user_id)
    permitted: List[str] = []
    errors: List[str] = []

    for doc_id in document_ids:
        document = await knowledge_service.get_document(doc_id)
        if not document:
            errors.append(f"Document {doc_id} not found")
            continue
        try:
            ensure_document_write_allowed(
                scope=document.get("scope", "global"),
                owner_id=document.get("owner_id"),
                actor_user_id=current_user.user_id,
                is_platform_admin=current_user.is_platform_admin(),
            )
        except AuthorizationError:
            visible = await knowledge_service.get_document_visible(
                doc_id, user=current_user, team_ids=team_ids
            )
            errors.append(
                f"Document {doc_id}: not authorized"
                if visible is not None
                else f"Document {doc_id} not found"
            )
            continue
        permitted.append(doc_id)

    return permitted, errors


# Suggested document types (not enforced — free-text with UI suggestions)
SUGGESTED_DOCUMENT_TYPES = {
    "runbook",
    "playbook",
    "troubleshooting_guide",
    "reference",
    "how_to",
}


def _document_location(document_id: str) -> str:
    return f"/api/v1/knowledge/documents/{document_id}"


# (No legacy router paths)
@router.post(
    "/documents",
    status_code=201,
    dependencies=[Depends(require_authentication)],
    responses=with_gate_responses(
        {
            **keyed_responses(created="The runbook, published.", location=True),
            **INDEX_REFUSAL_RESPONSES,
        }
    ),
)
@trace("api_upload_document")
async def upload_document(
    file: UploadFile = File(...),
    title: str = Form(...),
    document_type: str = Form(...),
    category: Optional[str] = Form(None),
    tags: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    scope: KnowledgeScope = Form(KnowledgeScope.PERSONAL),
    team_id: Optional[str] = Form(None),
    request: Request = None,  # noqa: B008 — app.state carries team_service
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    response: Response = Response(),
    current_user: DevUser = Depends(require_authentication),
    idempotency_key: IdempotencyKey = None,
) -> dict:
    """
    Upload a document to the knowledge base

    Args:
        file: Document file to upload
        title: Document title
        document_type: Type of document
        tags: Comma-separated tags
        source_url: Source URL if applicable
        scope: Publishing tier — ``personal`` (default), ``team`` or
            ``global``. ``global`` is the platform corpus every tenant reads
            and requires the platform-admin role; ``team`` requires a
            ``team_id`` naming a team you belong to.
        team_id: Required when ``scope`` is ``team``.

    Returns:
        Upload job information

    The title is redacted with the deployment's sanitizer before anything is
    written (#1981): it is shown to every reader of the tier and never
    reversed. If that check cannot run (the sanitizer or its pseudonym key is
    unavailable) the upload answers **503**, a retryable server-side
    condition, with a generic detail, and nothing is saved.

    **Retries (`Idempotency-Key`).** A keyed upload commits a receipt with the
    runbook, in the same transaction. A request with a key this caller already
    used for an upload:

    - for the same upload (same file content, same fields), once it published
      → **201** with that upload's body and `Location`, and
      `X-Idempotency-Replayed: true`. Nothing is published again.
    - for a different upload → **409** `x-error-code: IDEMPOTENCY_KEY_REUSE`.
    - while the first is still running → **409** `x-error-code:
      KB_REQUEST_IN_PROGRESS` with `Retry-After`; retry with the same key.

    A lost response, or this route's **500** `KB_INGEST_OUTCOME_UNKNOWN`
    (whose detail says to retry with the same key), is recovered by retrying
    with the same key: it replays if the first published, and runs if it did
    not. Without a key, every request publishes a new runbook.

    **Indexing window** (`INDEX_REQUEST_WINDOW_SECONDS`, #2055). The runbook is
    indexed inside this request. With a window set, one that indexing would not
    fit is refused before anything is saved: **413** `x-error-code:
    KNOWLEDGE_DOCUMENT_TOO_LARGE` when the document alone cannot fit (split
    it), **503** `x-error-code: KNOWLEDGE_INDEXING_BUSY` with `Retry-After`
    when the indexing queued on this server leaves no room for it. An embed
    that failed is **503** `KNOWLEDGE_EMBEDDER_UNAVAILABLE` or
    `KNOWLEDGE_EMBEDDER_TIMEOUT`, its detail a sentence per cause; nothing is
    saved (#2461).
    """
    logger = logging.getLogger(__name__)
    logger.info(
        f"Uploading document: name_len={len(file.filename or '')}, size={file.size}"
    )

    # Uploading a finished runbook file is an INPUT METHOD, not a publishing
    # tier. It used to be both: the route carried a `require_platform_admin`
    # dependency and hard-coded `scope="global"`, so "operator-only" had become
    # a property of *uploading* rather than of the platform tier it was meant to
    # guard. The effect was that the same file an operator could upload, nobody
    # else could put anywhere — while the other two authoring paths (Convert,
    # Write Runbook) already let any user author at their own scope (#1377).
    #
    # The gate belongs on the SCOPE, and this is the same three-line form
    # `create_runbook_manually` uses, deliberately verbatim so the two cannot
    # drift: global is the org-free platform tier, readable by every tenant and
    # retrieved into every tenant's investigations, so authoring it is a
    # platform-operator action (`global_authoring.py`, #770).
    if scope == KnowledgeScope.GLOBAL:
        require_global_authoring_allowed()
        if not current_user.is_platform_admin():
            raise HTTPException(
                status_code=403,
                detail="Global KB runbook upload requires platform admin role",
            )
    if scope == KnowledgeScope.TEAM:
        if not team_id:
            raise HTTPException(
                status_code=400, detail="team_id is required for team scope"
            )
        # PARSED, not merely validated: the value carried onward is one this
        # route CONSTRUCTED from a parsed UUID, never the caller's string.
        #
        # Team ids are `str(uuid.uuid4())` in a `String(36)` column, so a
        # non-UUID can never name a real team — 400 is the honest answer, and it
        # is a FORMAT error rather than an existence one, so it is not an
        # enumeration oracle.
        try:
            team_id = str(uuid.UUID(team_id))
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(
                status_code=400,
                detail="team_id must be a valid team identifier",
            ) from None
        # #854, and the reason this is not merely a presence check: a `team_id`
        # becomes a `resource_shares` row, i.e. content injected into that
        # team's knowledge scope and retrieved into its investigations. The
        # caller names it, so it must name a team the caller belongs to — the
        # same rule `ConversionService._ensure_team_publish_allowed` enforces
        # on the other two authoring paths, through the same shared predicate.
        # Without it any authenticated user could publish into any team.
        team_service = getattr(request.app.state, "team_service", None)
        if not await is_team_member(team_service, current_user.user_id, team_id):
            raise HTTPException(
                status_code=403,
                detail="You can only publish a runbook to a team you belong to",
            )

    # The keyed upload's claim, held from the idempotency step until the
    # upload is fully answered (released in ``finally``, #2433).
    keyed: Optional[KeyedRequest] = None
    try:
        # Validate file type — runbook upload accepts text formats only
        # Binary formats (PDF, DOCX) should go through "Convert to Runbook"
        allowed_types = {
            "text/plain",
            "text/markdown",
        }
        allowed_extensions = {".md", ".txt", ".markdown"}

        filename = file.filename or ""
        file_ext = filename[filename.rfind(".") :].lower() if "." in filename else ""

        if (
            file.content_type not in allowed_types
            and file_ext not in allowed_extensions
        ):
            logger.warning(
                f"Invalid file type for runbook upload: "
                f"{loggable_media_type(file.content_type)} "
                f"(name_len={len(filename)})"
            )
            raise HTTPException(
                status_code=415,
                detail=(
                    f"Unsupported file type: {file.content_type}. "
                    "Upload Runbook accepts Markdown (.md) and text (.txt) files. "
                    "For PDF, DOCX, or HTML files, use Convert to Runbook instead."
                ),
            )

        # Per-file size cap. Starlette >= 1.1 bounds only non-file form fields
        # (see main.py); file parts arrive unbounded, so enforce the limit
        # before reading the content into memory.
        from faultmaven.config.settings import get_settings as _get_settings

        _max_upload_bytes = _get_settings().upload.max_upload_size_mb * 1024 * 1024
        if file.size is not None and file.size > _max_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"File exceeds the {_max_upload_bytes // (1024 * 1024)}MB "
                    f"upload limit."
                ),
            )

        # Read file content
        content = await file.read()

        # The idempotency step (#2433): claim, look up, replay; order and
        # rationale in ``request_idempotency``. Every form field and the
        # file's bytes are fingerprinted, so another file under the key is a
        # 409, not a replay.
        if idempotency_key:
            keyed = await open_keyed_request(
                redis=redis_of(request),
                receipt_key=KbReceiptKey(
                    enterprise_id=writable_enterprise_id(None),
                    author_id=current_user.user_id,
                    route_name=ROUTE_UPLOAD,
                    idempotency_key=idempotency_key,
                    request_fingerprint=await asyncio.to_thread(
                        request_fingerprint,
                        {
                            "title": title,
                            "document_type": document_type,
                            "category": category,
                            "tags": tags,
                            "source_url": source_url,
                            "description": description,
                            "scope": scope.value,
                            "team_id": team_id,
                        },
                        [(filename, content)],
                    ),
                ),
                lookup=knowledge_service.get_request_receipt,
            )
            if keyed.replay is not None:
                return replayed(
                    keyed.replay,
                    headers={
                        "Location": _document_location(
                            keyed.replay.response["document_id"]
                        )
                    },
                )

        # Universal-newline decode, the same translation ``Path.read_text``
        # applies on every other text path here (#1403). This route was the one
        # place bytes became document text via a bare ``bytes.decode()``, so a
        # CRLF-authored runbook arrived with its ``\r`` intact and every
        # ``^## Section$`` check failed on a document that had every section —
        # 0 of 91 shipped runbooks validated under CRLF. Fusing the translation
        # into the decode is also what makes it free: 3.01 ms vs 3.11 ms for the
        # bare decode on 10 MB, against 11.3 ms for decode-then-substitute.
        try:
            content_str = decode_text(content, "utf-8", errors="strict")
        except UnicodeDecodeError:
            # Try latin-1 fallback
            try:
                content_str = decode_text(content, "latin-1")
            except UnicodeDecodeError:
                logger.warning("File contains unreadable encoding")
                raise HTTPException(
                    status_code=422,
                    detail="File encoding not supported. Re-save as UTF-8 and try again.",
                )

        # NO pre-validation here.
        #
        # This route used to run the full ``RunbookValidator`` and then
        # ``upload_document`` ran it AGAIN — measured at 31.5 ms per pass on the
        # largest shipped runbook (48 KB), so ~63 ms of event-loop-blocking CPU
        # for every accepted upload, scaling with content size toward the
        # MAX_UPLOAD_SIZE_MB cap. Two passes also meant two renderings of the
        # same refusal.
        #
        # The gate now runs ONCE, inside ``upload_document`` — the choke point
        # both publish paths share — and its ``RunbookQualityError`` is rendered
        # here (and at the approve route) into the structured 422 this endpoint
        # has always answered. One decision point, one rendering.

        # Parse tags
        tag_list = parse_comma_separated_tags(tags)

        # Delegate to service layer
        result = await knowledge_service.upload_document(
            content=content_str,
            title=title,
            document_type=document_type,
            # The tier is stated here rather than inherited from a default
            # (#1166); the gate for it is above.
            scope=scope.value,
            team_id=team_id,
            # REQUIRED for personal scope, and it was never passed while this
            # route only wrote global. `owner_id` decides, through
            # `build_kb_scope_filter`, whether the author can see their own
            # item at all — the filter admits a non-global row by its owner
            # arm, `owner_id` within the author's enterprise. Omitted, a
            # personal upload would succeed and then be invisible to the
            # person who made it.
            owner_id=current_user.user_id,
            category=category,
            tags=tag_list,
            source_url=source_url,
            description=description,
            receipt_key=keyed.receipt_key if keyed is not None else None,
        )

        # Set Location header for REST compliance
        document_id = result.get("document_id", result.get("id", "unknown"))
        response.headers["Location"] = _document_location(document_id)

        logger.info(f"Successfully queued document {document_id} for ingestion")

        return result

    except HTTPException:
        raise
    except KbReceiptExistsError:
        # Another upload under this key published while this one ran without
        # a claim; nothing of this one did. Answered as its retry would be.
        receipt = await replay_committed_request(
            keyed=keyed, lookup=knowledge_service.get_request_receipt
        )
        return replayed(
            receipt,
            headers={"Location": _document_location(receipt.response["document_id"])},
        )
    except (GateRefused, GateUnavailable, GateFailed):
        # The runbook check's 422 with its ``reason``, its 503, or its 500: the
        # registered handlers' answers (#2661), never the quality help below.
        raise
    except RunbookQualityError as quality_error:
        # The single gate's refusal, rendered as the structured 422 this route
        # has always answered. Without this the blanket handler below would
        # turn a content refusal into a 500 and log it as an outage.
        raise HTTPException(
            status_code=422, detail=runbook_quality_detail(quality_error)
        ) from quality_error
    except ValidationException:
        # The service's other typed refusal — the draft bound (#1950) — goes to
        # the global handler's 422, not the blanket 500 below.
        raise
    except ItemTitleScrubUnavailable:
        # The title's redaction (#1981) could not run: a server-side
        # dependency, so the global handler's generic 503, not the blanket 500.
        raise
    except IngestOutcomeUnknown as unknown:
        # The upload may have been published (#2396): the global handler's 500
        # with ``KB_INGEST_OUTCOME_UNKNOWN``, here with the upload's own text.
        unknown.from_upload = True
        raise
    except IndexAdmissionRefused:
        # Refused before anything was written (#2055): the global handler's
        # 413, or 503 + Retry-After.
        raise
    except EmbedderUnavailable:
        # The embed failed and nothing was kept (#2461): the global
        # handler's 503 with its code and the cause's sentence.
        raise
    except Exception as e:
        # The class, never the text: a failed row write's text carries its
        # INSERT parameters, the document's content among them (#2365).
        logger.error("Document upload failed: %s", exception_class_name(e), exc_info=e)
        # No str(e) in the response — the rule for every 500 in this module
        # (#866). A DB driver raises with the connection URI in its message, so
        # echoing exception text hands a caller credentials. Each `except` logs
        # the exception (that is where the diagnostic belongs) and answers with
        # the static prefix only.
        raise HTTPException(status_code=500, detail="Document upload failed")
    finally:
        # Only now is the upload fully answered, its receipt committed with it.
        if keyed is not None:
            await keyed.release()


@router.get("/documents")
async def list_documents(
    request: Request,
    document_type: Optional[str] = None,
    tags: Optional[str] = None,
    scope: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: Optional[DevUser] = Depends(get_current_user_optional),
) -> dict:
    """
    List knowledge base documents with optional filtering

    Args:
        document_type: Filter by document type
        tags: Filter by tags (comma-separated)
        scope: Filter by scope (global, team, personal)
        limit: Maximum number of documents to return
        offset: Number of documents to skip

    Returns:
        List of documents
    """
    logger = logging.getLogger(__name__)

    try:
        # Validate scope if provided. The detail must not echo the submitted
        # value: this endpoint takes optional auth, so an anonymous caller
        # would otherwise get arbitrary input reflected back in the body.
        if scope and scope not in vocabulary(KnowledgeScope):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid scope. Allowed: {render_vocabulary(KnowledgeScope)}",
            )

        # Parse tags filter
        tag_list = parse_comma_separated_tags(tags) or None

        # Resolve user's team memberships for RBAC
        team_ids = await _resolve_team_ids(
            request, current_user.user_id if current_user else None
        )

        # Delegate to service layer
        return await knowledge_service.list_documents(
            document_type=document_type,
            tags=tag_list,
            scope=scope,
            limit=limit,
            offset=offset,
            user=current_user,
            team_ids=team_ids,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list documents: {exception_log_name(e)}", exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to list documents")


@router.get("/documents/{document_id}", dependencies=[Depends(require_authentication)])
async def get_document(
    document_id: str,
    request: Request,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> KnowledgeBaseDocument:
    """Get a specific knowledge base document.

    Requires authentication and applies the same read-visibility rule as the
    inventory listing (#867): global ∪ own ∪ shared-to-my-teams. A document
    the caller may not see answers 404, identically to an absent id — the
    refusal must not confirm that someone else's runbook exists.

    Unlike ``GET /documents`` (which stays optionally authenticated so an
    anonymous caller can browse global titles), the id-addressed reads require
    a caller: they return full document content, and no consumer needs them
    anonymously.

    Args:
        document_id: Document identifier

    Returns:
        Document details
    """
    logger = logging.getLogger(__name__)

    try:
        team_ids = await _resolve_team_ids(request, current_user.user_id)
        document = await knowledge_service.get_document_visible(
            document_id, user=current_user, team_ids=team_ids
        )
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")

        return document

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to retrieve document {loggable_id(document_id)}: {exception_log_name(e)}",
            exc_info=e,
        )
        # No str(e) in the response: raw exception text is an internal detail
        # (#867). The log line above names the exception's class.
        raise HTTPException(status_code=500, detail="Failed to retrieve document")


@router.get(
    "/documents/{document_id}/snippet", dependencies=[Depends(require_authentication)]
)
@trace("api_get_document_snippet")
async def get_document_snippet(
    document_id: str,
    request: Request,
    line_start: int = Query(default=1, ge=1, description="Starting line number"),
    line_end: Optional[int] = Query(
        default=None, ge=1, description="Ending line number"
    ),
    max_lines: int = Query(
        default=5, ge=1, le=50, description="Maximum lines to return"
    ),
    query_string: Optional[str] = Query(
        default=None,
        description=(
            "Query for relevance-based snippet extraction (keyword matching, "
            "not vector similarity)"
        ),
    ),
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> DocumentSnippetResponse:
    """
    Get a snippet/preview of a knowledge base document for hover cards.

    Requires authentication and applies the same read-visibility rule as
    ``GET /documents/{document_id}`` (#867): a document the caller may not see
    answers 404, identically to an absent id.

    Supports two modes:
    1. **Line-based extraction**: Extract lines from line_start to line_end (or max_lines)
    2. **Relevance-based extraction**: If query_string is provided, returns the
       line window that best matches the query

    Relevance is **keyword matching, not vector similarity**: the document is
    split into consecutive `max_lines` windows and each is scored by word
    overlap with the query, with a bonus for a verbatim match. No embedding and
    no vector search happen on this path, so a window repeating the query's
    words outranks a paraphrase sharing none of them.

    That is deliberate. The response is a line range over the document text as
    stored, while the knowledge base's vectors are overlapping 512-token chunks
    carrying no line numbers; and this backs a hover card, where an embedding
    round trip per pointer movement would be the wrong trade.

    Args:
        document_id: Document identifier
        line_start: Starting line number (1-indexed, default: 1)
        line_end: Ending line number (optional, computed from max_lines if not provided)
        max_lines: Maximum lines to return (default: 5, max: 50)
        query_string: Query for relevance-based snippet extraction (optional)

    Returns:
        Document snippet with verification status for badge display
    """
    logger = logging.getLogger(__name__)

    try:
        # Get the full document first, scoped to the caller's visibility
        team_ids = await _resolve_team_ids(request, current_user.user_id)
        document = await knowledge_service.get_document_visible(
            document_id, user=current_user, team_ids=team_ids
        )
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")

        content = document["content"]
        lines = content.split("\n")
        total_lines = len(lines)

        snippet = ""
        actual_line_start = line_start
        actual_line_end = line_start + max_lines - 1
        relevance_score = None

        if query_string:
            # Relevance-based extraction: pick the best-matching line window.
            try:
                search_result = await knowledge_service.get_relevant_snippet(
                    document_id=document_id,
                    query=query_string,
                    max_lines=max_lines,
                )
                if search_result:
                    snippet = search_result.get("snippet", "")
                    actual_line_start = search_result.get("line_start", 1)
                    actual_line_end = search_result.get("line_end", max_lines)
                    relevance_score = search_result.get("relevance_score")
                else:
                    # Fallback to line-based extraction
                    snippet = "\n".join(
                        lines[line_start - 1 : line_start - 1 + max_lines]
                    )
            except Exception as snippet_error:
                logger.warning(
                    "Relevance-based snippet extraction failed, falling back "
                    f"to line-based: {exception_log_name(snippet_error)}"
                )
                # Fallback to line-based extraction
                snippet = "\n".join(lines[line_start - 1 : line_start - 1 + max_lines])
        else:
            # Line-based extraction
            end_line = line_end if line_end else line_start + max_lines - 1
            end_line = min(end_line, total_lines)
            actual_line_end = end_line

            # Ensure we don't go past the end of the document
            start_idx = max(0, line_start - 1)
            end_idx = min(end_line, total_lines)

            snippet = "\n".join(lines[start_idx:end_idx])

        # Get verification status
        verification_level = document["verification_level"]
        verification_status = document["verification_status"]

        return DocumentSnippetResponse(
            document_id=document_id,
            title=document["title"],
            snippet=snippet,
            line_range=(actual_line_start, actual_line_end),
            total_lines=total_lines,
            document_type=document["document_type"],
            verification_status=verification_status,
            verification_level=verification_level,
            relevance_score=relevance_score,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to get snippet for document {loggable_id(document_id)}: {exception_log_name(e)}",
            exc_info=e,
        )
        # No str(e) in the response (#867) — see get_document.
        raise HTTPException(status_code=500, detail="Failed to get document snippet")


#: ``x-error-code``s of a document delete (#3566): the record it starts with could
#: not be stored; and the COMMIT that marks the document was not answered.
KNOWLEDGE_DELETE_UNAVAILABLE = "KNOWLEDGE_DELETE_UNAVAILABLE"
KNOWLEDGE_DELETE_OUTCOME_UNKNOWN = "KNOWLEDGE_DELETE_OUTCOME_UNKNOWN"


def _labelled(codes: List[str], description: str, **headers: Any) -> Dict[str, Any]:
    """A declared answer that can carry one of ``codes`` as ``x-error-code``."""
    label = {"schema": {"type": "string", "enum": codes}}
    return {"description": description, "headers": {"x-error-code": label, **headers}}


@router.delete(
    "/documents/{document_id}",
    status_code=204,
    responses={
        202: {
            "description": "The document is marked as being deleted, and this request "
            "could not confirm that the delete ended: the document is gone already, or "
            "the server finishes the delete later. No body. No list, search or read "
            "returns the document, and an edit of it answers 404."
        },
        500: _labelled(
            [KNOWLEDGE_DELETE_OUTCOME_UNKNOWN],
            f"`{KNOWLEDGE_DELETE_OUTCOME_UNKNOWN}`: the database did not confirm that "
            "the document was marked as being deleted, so whether it will be deleted is "
            "not known. Deleting it again is safe. No `Retry-After` is sent. Without an "
            "`x-error-code`: the delete failed before the mark, and the document stays, "
            "unchanged; the model-call traces of its conversions may be gone.",
        ),
        503: _labelled(
            [KNOWLEDGE_DELETE_UNAVAILABLE, DATABASE_UNAVAILABLE],
            f"`{KNOWLEDGE_DELETE_UNAVAILABLE}`: the record that a delete starts with "
            "could not be stored. Nothing was cleared; retry after `Retry-After` "
            f"seconds. `{DATABASE_UNAVAILABLE}`, with no `Retry-After`: the database "
            "could not be reached, or did not answer in time, when the document was "
            "read. Nothing was changed.",
            **{"Retry-After": {"schema": {"type": "integer"}}},
        ),
    },
    dependencies=[Depends(require_authentication)],
)
async def delete_document(
    document_id: str,
    request: Request,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
):
    """
    Delete a knowledge base document

    Ownership-aware (#834): the owner may delete their own personal/team
    document; global-scope deletion is platform-corpus authoring (operator
    only, per the global-tier policy). A refusal over a document the caller
    cannot even see answers 404 rather than 403 (#867).

    A shipped runbook is unpublished. Any other document is deleted: its search
    index entries, the drafts it was published from, text included, the
    conversions that nothing else uses, its team shares and the document (#3566).

    A 204 or a 202 means no chunk of the document is retrievable through a
    knowledge base search, investigation retrieval or runbook dedup (#1966,
    #2397). An excerpt already in a case's conversation context
    stays there until that case next searches the knowledge base.

    First the model-call traces of the conversions its drafts came from are
    deleted (#2575). When they cannot be deleted (the trace backend is
    unreachable, or did not initialize) the request answers 500 "Failed to
    delete document" and the document is untouched. A delete that stops later, but
    before the document is marked as being deleted, leaves it as it was apart from
    those traces. Its index is cleared after the mark: when that fails, the answer
    is 202. Before a failure is answered the document is read again: another request
    may have marked it (202) or ended its delete (204).

    Args:
        document_id: Document identifier

    Returns:
        204, or 202 when the server may still finish the delete.
    """
    logger = logging.getLogger(__name__)

    document = await knowledge_service.get_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")
    await _authorize_document_write(
        document, document_id, request, knowledge_service, current_user
    )

    try:
        result = await knowledge_service.delete_document(
            document_id, requested_by=current_user.user_id
        )
        if not result.get("success"):
            raise HTTPException(status_code=404, detail="Document not found")
        if result.get("action") == "will_finish":
            return Response(status_code=202)

        logger.info(f"Successfully deleted document {document_id}")

        # Return no content for 204 status code
        return None

    except HTTPException:
        raise
    except (DocumentDeleteUnavailable, CommitOutcomeUnknown) as refusal:
        cause = refusal.__cause__ or refusal
        logger.error(
            f"Delete of document {document_id} not confirmed to have started: "
            f"{exception_log_name(cause)}",
            exc_info=refusal,
        )
        if isinstance(refusal, CommitOutcomeUnknown):
            raise HTTPException(
                status_code=500,
                detail="Whether the document will be deleted is not known. It is "
                "safe to delete it again.",
                headers={"x-error-code": KNOWLEDGE_DELETE_OUTCOME_UNKNOWN},
            ) from refusal
        raise HTTPException(
            status_code=503,
            detail="The document could not be deleted just now; try again.",
            headers={
                "x-error-code": KNOWLEDGE_DELETE_UNAVAILABLE,
                "Retry-After": str(DELETE_UNAVAILABLE_RETRY_AFTER_SECONDS),
            },
        ) from refusal
    except Exception as e:
        logger.error(
            f"Failed to delete document {document_id}: {exception_log_name(e)}",
            exc_info=e,
        )
        # See update_document — no internal exception text to the widened
        # audience (#834).
        raise HTTPException(status_code=500, detail="Failed to delete document")


@router.post("/search")
@trace("api_search_documents")
async def search_documents(
    request: SearchRequest,
    http_request: Request,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: Optional[DevUser] = Depends(get_current_user_optional),
) -> dict:
    """
    Search knowledge base documents

    Args:
        request: Search request with query and filters

    Returns:
        Search results
    """
    logger = logging.getLogger(__name__)

    try:
        # Additional validation beyond Pydantic (Pydantic handles empty query via min_length=1)
        if len(request.query.strip()) > 1000:
            logger.warning("Search query too long")
            raise HTTPException(
                status_code=422, detail="Query cannot exceed 1000 characters"
            )

        # Parse tags filter
        tag_list = parse_comma_separated_tags(request.tags) or None

        # Extract category from filters or direct field
        category = request.category
        if request.filters and not category:
            category = request.filters.get("category")

        # Extract document_type from filters if not directly specified
        document_type = request.document_type
        if request.filters and not document_type:
            document_type = request.filters.get("document_type")

        # The team arm of the visible-id allowlist. Resolved HERE because the
        # service cannot: ``team_service`` is composed onto the app, and a
        # request that omits this leaves ``resolve_shared_kb_ids`` with no teams
        # and silently drops every team-shared runbook from the vector surface —
        # the sibling full-text route already resolves it, and the two must
        # agree or "shared with my team" means different things per endpoint.
        team_ids = await _resolve_team_ids(
            http_request,
            current_user.user_id if current_user else None,
        )

        # Delegate to service layer
        return await knowledge_service.search_documents(
            query=request.query.strip(),
            document_type=document_type,
            category=category,
            tags=tag_list,
            limit=request.limit,
            similarity_threshold=request.similarity_threshold,
            rank_by=request.rank_by,
            user=current_user,
            team_ids=team_ids,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Search failed: {exception_log_name(e)}", exc_info=e)
        raise HTTPException(status_code=500, detail="Search failed")


@router.post("/documents/search")
@trace("api_fulltext_search_documents")
async def fulltext_search_documents(
    request: SearchRequest,
    http_request: Request,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: Optional[DevUser] = Depends(get_current_user_optional),
) -> dict:
    """
    Full-text search for knowledge base documents (Microservices Parity)

    Implements full-text search complementing the semantic search at /knowledge/search.
    This endpoint provides simple keyword-based text matching across document titles
    and content, useful when semantic understanding is not required.

    **Differences from /knowledge/search:**
    - `/knowledge/search` - Semantic vector search using embeddings (similarity-based)
    - `/documents/search` - Full-text keyword search (exact/partial word matching)

    **How matching works.** Both the title and the body are matched, on **word
    boundaries** — `"timeout"` matches the word `timeout`, and matches neither
    `"timeouts"` nor the `out` inside `"about"`. Per field the query scores 1.0 if
    its words appear consecutively, otherwise the fraction of its distinct words
    present; the two are combined as `0.7 * title + 0.3 * content`, so a title hit
    outranks a body hit and a document matching both outranks either. The result is
    on a 0.0-1.0 scale, which is the scale `similarity_threshold` filters on.
    **Documents matching neither field are not returned** — this is a search, not a
    ranked listing of the whole knowledge base.

    Matching is literal: `"timeout"` finds documents containing that token, and does
    not find `"unresponsive"`. Use `/knowledge/search` for meaning.

    **Visibility.** Results cover global runbooks, your own, and those shared with
    your teams. `content` is document body text, so it is returned only to an
    authenticated caller — an anonymous one gets titles and metadata with `content`
    empty, matching `GET /documents/{document_id}`, which requires authentication.

    **Use Cases:**
    - Searching for specific error codes or identifiers (these usually appear in the
      body rather than the title, which is why content is matched)
    - Finding documents with exact phrases
    - Faster search when semantic understanding not needed
    - Filtering by document_type, category, tags

    **Request Body:**
    ```json
    {
        "query": "PostgreSQL connection timeout",
        "document_type": "kb_article",
        "category": "database",
        "tags": "postgresql,timeout",
        "limit": 20,
        "similarity_threshold": 0.5
    }
    ```

    **Returns:**
    `content` is an excerpt of the body around the match — the whole phrase where
    it occurs, else the first matching word, else the head of the document (which
    is what a title-only match looks like). It is empty for anonymous callers.

    ```json
    {
        "query": "...",
        "total_results": 5,
        "results": [
            {
                "document_id": "...",
                "content": "...",
                "metadata": {
                    "title": "...",
                    "document_type": "...",
                    "category": "...",
                    "tags": [...],
                    "priority": "..."
                },
                "similarity_score": 0.85
            }
        ]
    }
    ```
    """
    logger = logging.getLogger(__name__)

    try:
        # Validate query length
        if len(request.query.strip()) > 1000:
            logger.warning("Full-text search query too long")
            raise HTTPException(
                status_code=422, detail="Query cannot exceed 1000 characters"
            )

        # Parse tags filter
        tag_list = parse_comma_separated_tags(request.tags) or None

        # Extract category and document_type
        category = request.category
        if request.filters and not category:
            category = request.filters.get("category")

        document_type = request.document_type
        if request.filters and not document_type:
            document_type = request.filters.get("document_type")

        # Resolve the caller's teams, exactly as GET /documents does. Without
        # this the "shared-to-my-teams" arm of the visibility rule this endpoint
        # documents is dead: team_ids stays None and a team-shared runbook is
        # unfindable here while being listed one endpoint over (#1288).
        team_ids = await _resolve_team_ids(
            http_request, current_user.user_id if current_user else None
        )

        # Lexical title+content search, distinct from the semantic /search endpoint
        result = await knowledge_service.fulltext_search_documents(
            query=request.query.strip(),
            document_type=document_type,
            category=category,
            tags=tag_list,
            limit=request.limit,
            similarity_threshold=request.similarity_threshold,
            rank_by=request.rank_by,
            user=current_user,
            team_ids=team_ids,
        )

        logger.info(
            f"Full-text search (user_id="
            f"{current_user.user_id if current_user else None}, query_len="
            f"{len(request.query)}) returned {result.get('total_results', 0)} results"
        )

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Full-text search failed: {exception_log_name(e)}", exc_info=e)
        raise HTTPException(status_code=500, detail="Full-text search failed")


@router.put(
    "/documents/{document_id}",
    dependencies=[Depends(require_authentication)],
    responses=with_gate_responses(
        {
            **INDEX_REFUSAL_RESPONSES,
            422: {
                "description": (
                    "Refused; nothing was saved. The new `content` holds a "
                    "credential or a destructive command, or is longer than a "
                    "draft may be (100,000 characters). Or the body did not bind."
                )
            },
        }
    ),
)
async def update_document(
    document_id: str,
    update_data: dict,
    request: Request,
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> dict:
    """Update document metadata and content.

    Ownership-aware (#834): the owner may edit their own personal/team
    document; global-scope editing is platform-corpus authoring (operator
    only, per the global-tier policy). A refusal over a document the caller
    cannot even see answers 404 rather than 403 (#867).

    A new ``title`` is redacted with the deployment's sanitizer. If that check
    cannot run the update answers **503**, a retryable server-side condition,
    with a generic detail, and nothing is saved (#1981).

    New ``content`` is stored as sent, line endings normalised, and never
    rewritten. Content holding a credential (a private key, a credential URL, a
    provider token, an AWS key, a JWT, a bearer or basic credential) or a
    destructive command is refused with **422**, naming each one's line and
    type but not its text, and nothing is saved (#2012). A placeholder such as
    ``<password>`` or ``${DB_PASS}`` is not refused.

    Search shows and ranks by a new ``title`` or new ``tags`` at once. A new
    ``document_type`` re-indexes the document, as new ``content`` does.

    New ``content`` longer than a draft may be (100,000 characters) is refused
    with **422**. With ``INDEX_REQUEST_WINDOW_SECONDS`` set, content whose
    re-indexing would not fit the window is refused with **413**
    ``KNOWLEDGE_DOCUMENT_TOO_LARGE`` or **503** ``KNOWLEDGE_INDEXING_BUSY`` +
    ``Retry-After``, as on upload. Either way nothing is saved, and search
    serves what it served before (#2055). A failed re-index is **503** with
    one detail for every cause; an embed that failed also carries
    ``x-error-code`` ``KNOWLEDGE_EMBEDDER_UNAVAILABLE`` or
    ``KNOWLEDGE_EMBEDDER_TIMEOUT`` (#2461).
    """
    logger = logging.getLogger(__name__)

    document = await knowledge_service.get_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")
    await _authorize_document_write(
        document, document_id, request, knowledge_service, current_user
    )

    try:
        # Parse tags if provided using standardized utility
        if "tags" in update_data:
            update_data["tags"] = parse_comma_separated_tags(update_data["tags"])

        # The caller is the check's principal (#2661), never a body field.
        update_data.pop("principal", None)
        result = await knowledge_service.update_document_metadata(
            document_id=document_id, principal=current_user.user_id, **update_data
        )

        if not result:
            raise HTTPException(status_code=404, detail="Document not found")

        logger.info(f"Successfully updated document {document_id}")
        return result

    except HTTPException:
        raise
    except ItemTitleScrubUnavailable:
        # The redaction (#1981) could not run: the global handler's generic
        # 503, not the blanket 500 below. Nothing was saved.
        raise
    except (GateRefused, GateUnavailable, GateFailed):  # as on upload (#2661)
        raise
    except RunbookQualityError as quality_error:
        # The body holds a credential or a destructive command (#2012):
        # refused before anything was written. The structured 422 the upload
        # route answers; the blanket handler below would make it a 500.
        raise HTTPException(
            status_code=422,
            detail=runbook_quality_detail(
                quality_error, help_text=RUNBOOK_SECURITY_HELP, verb="save"
            ),
        ) from quality_error
    except ValidationException:
        # Content over the draft bound (#2055): the global handler's 422, not
        # the blanket 500 below. Nothing was saved.
        raise
    except IndexAdmissionRefused:
        # Refused before the first write (#2055), so the document and its
        # vectors are unchanged: the global handler's 413, or 503 +
        # Retry-After. Ahead of the arm below, which answers an indexing
        # failure.
        raise
    except KnowledgeBaseError as e:
        # Re-indexing failed, so the edit was NOT saved: the row is committed
        # only after the new chunks are in place (#952), which is what lets
        # this response promise the document is unchanged rather than
        # describing which half landed.
        #
        # And search is unchanged with it, whatever the error code: the new
        # chunks are written under a new generation and nothing is deleted
        # before the row moves (#2388), so the chunks the row served before
        # the update are still the ones served.
        logger.error(
            f"Failed to re-index document {document_id}: {exception_log_name(e)}",
            exc_info=e,
        )
        searchable_state = (
            "The document is unchanged, and so is what search serves for it."
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"Your edit was not saved: re-indexing for search failed. "
                f"{searchable_state} Retry the update once the knowledge base "
                f"is available."
            ),
            headers=(
                # Matched against the table, never the exception's own value.
                {
                    "x-error-code": code
                    for code in EMBEDDER_FAILURE_CODES.values()
                    if code == e.error_code
                }
                if isinstance(e, EmbedderUnavailable)
                else None
            ),
        )
    except Exception as e:
        logger.error(
            f"Failed to update document {document_id}: {exception_log_name(e)}",
            exc_info=e,
        )
        # No str(e) in the response: this route is now reachable by any
        # authenticated user (#834), and raw exception text is an internal
        # detail. The log line above names the exception's class.
        raise HTTPException(status_code=500, detail="Failed to update document")


@router.post(
    "/documents/bulk-update",
    dependencies=[Depends(require_authentication)],
    responses={
        422: {
            "description": (
                "Refused; nothing was updated. `updates` names `content`: bulk "
                "update changes metadata only, so change a document's content "
                "with `PUT /knowledge/documents/{document_id}`. Or the body did "
                "not bind."
            )
        }
    },
)
async def bulk_update_documents(
    request: Request,
    payload: Dict[str, Any],
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> dict:
    """Bulk update document metadata. ``updates`` naming ``content`` is
    refused with **422** and nothing is updated (#2055): content re-indexes,
    so it changes one document at a time, through ``PUT``.

    Ownership-aware per target (#866): this surface is a loop over
    ``PUT /documents/{id}``, so it carries the same gate — any authenticated
    caller may submit a batch, and the per-document write policy decides each
    target. Refused targets are reported in ``errors`` and never counted as
    updated; ``total_requested`` is the de-duplicated batch size (see
    ``_normalize_bulk_document_ids``), so the counts reconcile.
    """
    logger = logging.getLogger(__name__)

    try:
        document_ids = payload.get("document_ids", [])
        updates = payload.get("updates", {})

        if not document_ids:
            raise HTTPException(status_code=400, detail="Document IDs are required")

        document_ids = _normalize_bulk_document_ids(document_ids)

        # Parse tags in updates if provided using standardized utility
        if "tags" in updates:
            updates["tags"] = parse_comma_separated_tags(updates["tags"])

        permitted_ids, gate_errors = await _partition_bulk_targets(
            document_ids, request, knowledge_service, current_user
        )

        result = await knowledge_service.bulk_update_documents(
            document_ids=permitted_ids, updates=updates, principal=current_user.user_id
        )
        result["errors"] = gate_errors + list(result.get("errors") or [])
        result["total_requested"] = len(document_ids)

        logger.info(f"Bulk updated {result['updated_count']} documents")
        return result

    except (HTTPException, ValidationException):
        # A ValidationException is `content` in `updates` (#2055): the global
        # handler's 422.
        raise
    except Exception as e:
        logger.error(f"Bulk update failed: {exception_log_name(e)}", exc_info=e)
        # No str(e) in the response (#866) — see update_document.
        raise HTTPException(status_code=500, detail="Bulk update failed")


@router.post("/documents/bulk-delete", dependencies=[Depends(require_authentication)])
async def bulk_delete_documents(
    request: Request,
    payload: Dict[str, List[str]],
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> dict:
    """Bulk delete documents.

    Ownership-aware per target (#866): the same gate as
    ``DELETE /documents/{id}``, applied to each target before anything reaches
    the service. Refused targets are reported in ``errors`` and never counted
    as deleted; ``total_requested`` is the de-duplicated batch size (see
    ``_normalize_bulk_document_ids``), so the counts reconcile. Each
    conversion's model-call traces are deleted once for the batch (#2575).
    When they cannot be, that document is reported in ``errors`` and left as it
    was; after that, a document whose traces are not yet deleted is reported
    the same way without another call to the trace backend, and one with none
    left to delete is deleted. Once the record a delete starts with cannot be
    stored, the rest of the batch is reported in ``errors``, unchanged (#3566). A
    failed document is read again first: one that another request has marked as being
    deleted, or whose delete has ended, is counted as deleted.
    ``finishing_count`` says how many of ``deleted_count`` the server may still
    finish, as a 202 of ``DELETE /documents/{id}`` does.
    """
    logger = logging.getLogger(__name__)

    try:
        document_ids = payload.get("document_ids", [])

        if not document_ids:
            raise HTTPException(status_code=400, detail="Document IDs are required")

        document_ids = _normalize_bulk_document_ids(document_ids)

        permitted_ids, gate_errors = await _partition_bulk_targets(
            document_ids, request, knowledge_service, current_user
        )

        result = await knowledge_service.bulk_delete_documents(
            permitted_ids, requested_by=current_user.user_id
        )
        result["errors"] = gate_errors + list(result.get("errors") or [])
        result["total_requested"] = len(document_ids)

        logger.info(f"Bulk deleted {result['deleted_count']} documents")
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Bulk delete failed: {exception_log_name(e)}", exc_info=e)
        # No str(e) in the response (#866) — see update_document.
        raise HTTPException(status_code=500, detail="Bulk delete failed")


@router.get("/stats", dependencies=[Depends(require_authentication)])
async def get_knowledge_stats(
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> dict:
    """Get knowledge base statistics.

    Requires authentication (#867): aggregate counts over the corpus are not
    public, and ``docs/architecture/security/rbac.md`` already documented this
    route as "Any authenticated user".
    """
    logger = logging.getLogger(__name__)

    try:
        stats = await knowledge_service.get_knowledge_stats()
        logger.info("Retrieved knowledge base statistics")
        return stats

    except Exception as e:
        logger.error(
            f"Failed to get knowledge stats: {exception_log_name(e)}", exc_info=e
        )
        raise HTTPException(status_code=500, detail="Failed to get statistics")


@router.get("/analytics/search", dependencies=[Depends(require_authentication)])
async def get_search_analytics(
    knowledge_service: KnowledgeService = Depends(get_knowledge_service),
    current_user: DevUser = Depends(require_authentication),
) -> dict:
    """Get search analytics and insights.

    Requires authentication, for the same reason as ``/stats``.
    """
    logger = logging.getLogger(__name__)

    try:
        analytics = await knowledge_service.get_search_analytics()
        logger.info("Retrieved search analytics")
        return analytics

    except Exception as e:
        logger.error(
            f"Failed to get search analytics: {exception_log_name(e)}", exc_info=e
        )
        raise HTTPException(status_code=500, detail="Failed to get analytics")
