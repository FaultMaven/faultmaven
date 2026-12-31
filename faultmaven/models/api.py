# File: faultmaven/models/api.py

import re
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from faultmaven._class_name import CLASS_NAME_PATTERN
from faultmaven.utils.exception_name import exception_class_name
from faultmaven.utils.serialization import to_json_compatible

# Import for type annotations (avoid circular imports)
if TYPE_CHECKING:
    from faultmaven.modules.agent.domain.models.agentic import SuggestedAction

# Import evidence-centric models
from faultmaven.modules.case.domain.models.lifecycle import (
    CaseState as EvidenceCaseState,
)
from faultmaven.modules.case.domain.models.lifecycle import InvestigationStrategy

# --- Enumerations for Explicit Contracts ---


class ResponseType(str, Enum):
    """Defines the agent's primary intent for this turn - v3.0 Response-Format-Driven Design

    9 response formats designed to serve 16 QueryIntent categories (1.8:1 ratio).
    Each format has strict structural requirements for frontend parsing.
    """

    # Core response formats (7 existing)
    ANSWER = "ANSWER"  # Natural prose response
    PLAN_PROPOSAL = "PLAN_PROPOSAL"  # Numbered steps with commands/rationale
    CLARIFICATION_REQUEST = "CLARIFICATION_REQUEST"  # 2-3 specific questions
    CONFIRMATION_REQUEST = "CONFIRMATION_REQUEST"  # Risk warning + yes/no prompt
    SOLUTION_READY = "SOLUTION_READY"  # Root cause + solution sections
    NEEDS_MORE_DATA = "NEEDS_MORE_DATA"  # Diagnostic data request (what, why, how)
    ESCALATION_REQUIRED = "ESCALATION_REQUIRED"  # Handoff with summary

    # Visual response formats (2 new in v3.0)
    VISUAL_DIAGRAM = "VISUAL_DIAGRAM"  # Mermaid diagram (architecture, flowcharts)
    COMPARISON_TABLE = (
        "COMPARISON_TABLE"  # Markdown table (feature comparisons, pros/cons)
    )


class SourceType(str, Enum):
    """Defines the origin of a piece of evidence."""

    KNOWLEDGE_BASE = "knowledge_base"
    LOG_FILE = "log_file"
    WEB_SEARCH = "web_search"
    DOCUMENTATION = "documentation"
    PREVIOUS_ANALYSIS = "previous_analysis"
    USER_PROVIDED = "user_provided"


class DataType(str, Enum):
    """12 purpose-driven data classifications for preprocessing pipeline."""

    # Processable types (11)
    LOGS_AND_ERRORS = "logs_and_errors"
    UNSTRUCTURED_TEXT = "unstructured_text"
    STRUCTURED_CONFIG = "structured_config"
    METRICS_AND_PERFORMANCE = "metrics_and_performance"
    SOURCE_CODE = "source_code"
    VISUAL_EVIDENCE = "visual_evidence"

    # New diagnostic data types (5) - aligned with data-classification-strategy.md
    TRACE_DATA = "trace_data"  # Distributed traces (OpenTelemetry, Jaeger, Zipkin)
    PROFILING_DATA = (
        "profiling_data"  # Performance profiling (cProfile, flame graphs, perf)
    )
    ERROR_REPORT = "error_report"  # Standalone exception dumps (Sentry, Bugsnag)
    DOCUMENTATION = "documentation"  # Runbooks, wikis, technical docs
    COMMAND_OUTPUT = (
        "command_output"  # Shell command results (top, ps, iostat, netstat)
    )

    # Reference-only type (1)
    UNANALYZABLE = "unanalyzable"


class ProcessingStatus(str, Enum):
    """Defines the status of data processing operations."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class AuthSessionStatus(str, Enum):
    """Defines the status of authentication sessions."""

    ACTIVE = "active"
    EXPIRED = "expired"
    TERMINATED = "terminated"
    ARCHIVED = "archived"


# --- Core Data Structures ---


class Source(BaseModel):
    """Represents a single piece of citable evidence to build user trust."""

    type: SourceType
    content: str
    confidence: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None

    # Verification status for trust badges
    verification_status: Optional[Literal["verified", "community", "experimental"]] = (
        None
    )
    verification_reason: Optional[str] = (
        None  # Tooltip text (e.g., "Reviewed by admin")
    )
    new_this_turn: Optional[bool] = Field(
        None,
        description=(
            "For a knowledge-base source in a turn's `sources`: true when this "
            "runbook excerpt was not in the prompt of the case's previous turn "
            "that carried pre-fetched knowledge-base context. That context "
            "stands in every prompt from the turn it is fetched until the next "
            "fetch replaces it, so a client shows the list where something is "
            "new rather than under every answer. Always true on a source whose "
            "`metadata.trigger` is `question` (the runbooks a lookup found for "
            "the user's own question about the knowledge base) or `kb_qa` (a "
            "section the assistant's own knowledge-base search found and its "
            "reply drew on): those answer that turn. Null on any other source."
        ),
    )


class PlanStep(BaseModel):
    """Represents one step in a multi-step plan."""

    description: str


class UploadedData(BaseModel):
    """A strongly-typed model for data uploaded by the user."""

    id: str
    name: str
    type: DataType
    size_bytes: int
    upload_timestamp: str  # UTC ISO 8601 format
    processing_status: ProcessingStatus
    processing_summary: Optional[str] = None
    likelihood: Optional[float] = None


class AvailableAction(BaseModel):
    """Represents an action the user can take in the current context."""

    id: str
    label: str
    description: str
    requires_confirmation: bool = False


class ProgressIndicator(BaseModel):
    """Shows investigation progress to the user."""

    phase: str
    status: Literal["pending", "in_progress", "completed", "failed"]
    description: str
    percentage: Optional[int] = None


class ViewState(BaseModel):
    """
    Comprehensive view state representing the complete frontend rendering state.
    This is the single source of truth for what the frontend should display.
    """

    session_id: str  # Current authentication session
    user: "User"  # User context for authentication
    active_case: Optional["Case"] = None  # Currently active case
    cases: List["Case"] = Field(default_factory=list)  # All user's cases
    messages: List[Dict[str, Any]] = Field(
        default_factory=list
    )  # Messages for active case
    uploaded_data: List[UploadedData] = Field(
        default_factory=list
    )  # Data for active case
    show_case_selector: bool = True  # UI hint: show case selector
    show_data_upload: bool = True  # UI hint: show data upload option
    loading_state: Optional[str] = None  # Optional loading message
    memory_context: Optional[Dict[str, Any]] = None  # Agent memory context
    planning_state: Optional[Dict[str, Any]] = None  # Agent planning state

    # Investigation Progress
    investigation_progress: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Investigation progress (milestones, evidence, hypotheses)",
    )


# --- Main Payloads ---


class QueryRequest(BaseModel):
    """The JSON payload sent from the frontend when the user asks a question or submits machine data.
    Note: case_id is provided in the URL path, not in the request body.

    Enhanced in v3.2: Supports both human questions and machine data (logs, errors, alerts)
    """

    session_id: str  # For authentication context
    query: str = Field(
        ...,
        min_length=1,
        max_length=200000,
        description="User query or machine data (max 200KB)",
    )
    context: Optional[Dict[str, Any]] = None
    priority: Optional[Literal["low", "normal", "medium", "high", "critical"]] = (
        "normal"
    )
    timestamp: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )

    # v3.2 enhancements for machine data support
    query_type: Optional[Literal["question", "machine_data"]] = (
        None  # Hint from UI about content type
    )
    content_type: Optional[DataType] = (
        None  # Optional data type hint (if UI knows it's logs, metrics, etc.)
    )
    is_raw_content: Optional[bool] = (
        False  # True if copy&paste machine data, False if typed question
    )


class AgentResponse(BaseModel):
    """The single, unified JSON payload returned from the backend (v3.1.0 - Evidence-Centric)."""

    model_config = {
        "extra": "allow"
    }  # Allow additional properties for forward compatibility

    schema_version: str = Field(default="3.1.0")
    content: str
    response_type: ResponseType
    session_id: str  # Current authentication session
    case_id: Optional[str] = None
    likelihood: Optional[float] = None
    sources: List[Source] = Field(default_factory=list)
    next_action_hint: Optional[str] = None
    view_state: Optional[ViewState] = None
    plan: Optional[List[PlanStep]] = None

    # EVIDENCE-CENTRIC FIELDS (v3.1.0)
    investigation_mode: InvestigationStrategy = Field(
        default=InvestigationStrategy.ACTIVE_INCIDENT,
        description="Current investigation approach (speed vs depth)",
    )
    case_state: EvidenceCaseState = Field(
        default=EvidenceCaseState.INQUIRY,
        description="Current case investigation state",
    )

    @model_validator(mode="before")
    @classmethod
    def check_plan_consistency(cls, values):
        """Ensures the 'plan' field is only present for a PLAN_PROPOSAL."""
        if isinstance(values, dict):
            response_type, plan = values.get("response_type"), values.get("plan")
            if response_type == ResponseType.PLAN_PROPOSAL and not plan:
                raise ValueError(
                    "A 'plan' must be provided for a PLAN_PROPOSAL response type."
                )
            if response_type != ResponseType.PLAN_PROPOSAL and plan is not None:
                raise ValueError(
                    "A 'plan' can only be provided for a PLAN_PROPOSAL response type."
                )
        return values


# --- Title generation contracts ---


class TitleGenerateRequest(BaseModel):
    """Request payload for conversation title generation."""

    session_id: str
    context: Optional[Dict[str, Any]] = None
    # Optional guardrail for word count (accepts null for default)
    max_words: Optional[int] = 8


class SessionErrorCode(str, Enum):
    """Session-specific error codes for better frontend error handling."""

    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    SESSION_TIMEOUT = "SESSION_TIMEOUT"
    SESSION_INVALID = "SESSION_INVALID"
    SESSION_CREATION_FAILED = "SESSION_CREATION_FAILED"
    INVALID_CLIENT_ID = "INVALID_CLIENT_ID"
    TIMEOUT_OUT_OF_RANGE = "TIMEOUT_OUT_OF_RANGE"


class ErrorDetail(BaseModel):
    """A detailed error message with optional session-specific error codes."""

    code: str  # General error code or SessionErrorCode value
    message: str
    session_id: Optional[str] = None  # Session context for session-related errors
    timeout_info: Optional[Dict[str, Any]] = None  # Additional timeout information


class ErrorResponse(BaseModel):
    """The standard JSON payload returned from the backend on failure."""

    schema_version: Literal["3.1.0"] = "3.1.0"
    error: ErrorDetail


# --- New REST Endpoint Models ---


class SessionRequest(BaseModel):
    """Request payload for creating a new session."""

    user_id: Optional[str] = None
    context: Optional[Dict[str, Any]] = None


class SessionResponse(BaseModel):
    """Response payload for auth session operations - API spec compliance."""

    schema_version: Literal["3.1.0"] = "3.1.0"
    session_id: str
    user_id: Optional[str] = None
    client_id: Optional[str] = None  # Client/device identifier for session resumption
    status: AuthSessionStatus = AuthSessionStatus.ACTIVE
    created_at: str  # UTC ISO 8601 format
    expires_at: Optional[str] = None  # UTC ISO 8601 format - optional for compliance
    metadata: Optional[Dict[str, Any]] = None
    session_resumed: Optional[bool] = (
        None  # Indicates if this was an existing session resumed
    )


class Case(BaseModel):
    """Represents a troubleshooting case."""

    case_id: str  # Match frontend expectations
    title: str
    description: Optional[str] = None
    state: Literal["inquiry", "investigating", "resolved", "closed"] = (
        "inquiry"  # Valid CaseState values
    )
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    created_at: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )
    updated_at: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )
    message_count: int = 0
    owner_id: str  # Case owner user ID - REQUIRED per spec (no session binding)


class CaseRequest(BaseModel):
    """Request payload for creating a new case."""

    title: str
    initial_query: Optional[str] = None
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    context: Optional[Dict[str, Any]] = None


class CaseResponse(BaseModel):
    """Response payload for case creation."""

    schema_version: Literal["3.1.0"] = "3.1.0"
    case: Case


class CaseListResponse(BaseModel):
    """Response payload for listing cases."""

    schema_version: Literal["3.1.0"] = "3.1.0"
    cases: List[Case]


# --- Authentication Models ---


class User(BaseModel):
    """Represents a user in the system."""

    user_id: str
    email: str
    name: str
    created_at: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )
    last_login: Optional[str] = None


class DevLoginRequest(BaseModel):
    """Request payload for developer login."""

    username: str


class AuthResponse(BaseModel):
    """Response payload for authentication operations with ViewState."""

    schema_version: Literal["3.1.0"] = "3.1.0"
    success: bool = True
    view_state: ViewState


class DataUploadRequest(BaseModel):
    """Request payload for data upload (multipart form data)."""

    description: Optional[str] = None
    expected_type: Optional[DataType] = None
    context: Optional[Dict[str, Any]] = None


# --- API Compliance Response Models ---


class KnowledgeBaseDocument(BaseModel):
    """Response model for knowledge base document operations."""

    document_id: str
    title: str
    content: str
    document_type: str
    category: Optional[str] = None
    status: str = "processed"
    tags: List[str] = Field(default_factory=list)
    source_url: Optional[str] = None
    # REQUIRED — deliberately no default (#1166). "global" is the platform
    # corpus: every tenant reads it. While this defaulted to "global", a
    # publish path that simply neglected to set a scope published
    # tenant-authored content platform-wide, and the omission appeared
    # nowhere in the diff — the one failure shape review is worst at seeing.
    # The read side already fails CLOSED on the same omission (an
    # unidentifiable principal collapses to the global arm alone, i.e. reads
    # LESS); the write side now does too, by refusing to be silent. The
    # dangerous tier is still reachable — it is just no longer reachable by
    # accident. The ChromaDB writer in this codebase,
    # `_index_document_in_vector_store`, re-checks through
    # `domain/write_scope.require_write_scope`, for documents that reach it
    # without passing through this model.
    scope: str
    owner_id: Optional[str] = None
    created_at: str
    updated_at: str
    metadata: Optional[Dict[str, Any]] = None

    # Verification status (0=experimental, 1=community, 2=admin_verified)
    verification_level: int = 0
    verification_status: Optional[Literal["verified", "community", "experimental"]] = (
        "experimental"
    )
    verification_reason: Optional[str] = None


class DocumentSnippetResponse(BaseModel):
    """Response model for document snippet (hover card preview).

    Supports both line-based and relevance-based snippet extraction. Relevance
    is keyword matching over the document text, not vector similarity (#1288).
    """

    document_id: str
    title: str
    snippet: str
    line_range: Optional[tuple[int, int]] = None  # (start, end) line numbers
    total_lines: int
    document_type: str
    verification_status: Literal["verified", "community", "experimental"] = (
        "experimental"
    )
    verification_level: int = 0

    # Lexical match strength (when query_string is provided)
    relevance_score: Optional[float] = None  # How relevant is this snippet to the query


class StandardErrorResponse(BaseModel):
    """Standard error response model with correlation tracking."""

    detail: str
    error_type: str
    correlation_id: str
    timestamp: str


class JobStatus(BaseModel):
    """Async job status tracking model."""

    job_id: str
    status: Literal["pending", "running", "completed", "failed"]
    progress: Optional[int] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: str
    updated_at: str


class QueryJobStatus(BaseModel):
    """Case-scoped query job status tracking model."""

    query_id: str
    case_id: str
    status: Literal[
        "pending", "processing", "running", "completed", "failed", "cancelled"
    ]
    progress_percentage: Optional[int] = Field(
        None, ge=0, le=100, description="Processing progress percentage"
    )
    started_at: Optional[str] = Field(None, description="Job start time (UTC ISO 8601)")
    last_updated_at: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )
    error: Optional[Dict[str, Any]] = Field(
        None, description="Error details if status is failed"
    )
    result: Optional[AgentResponse] = Field(
        None, description="Final result if completed"
    )


class CaseQuerySummary(BaseModel):
    """Summary information for case queries."""

    query_id: str
    case_id: str
    status: Literal[
        "pending", "processing", "running", "completed", "failed", "cancelled"
    ]
    created_at: str
    last_updated_at: str = Field(
        default_factory=lambda: to_json_compatible(datetime.now(timezone.utc))
    )


class CaseSummary(BaseModel):
    """Summary information for cases (used in listings)."""

    case_id: str
    title: str
    description: Optional[str] = None
    status: str
    priority: str
    created_at: str
    updated_at: str
    owner_id: Optional[str] = None
    message_count: Optional[int] = Field(
        None, description="Number of messages/queries in case"
    )
    last_activity_at: Optional[str] = Field(None, description="Last activity timestamp")
    session_id: Optional[str] = None


class Message(BaseModel):
    """Message model for conversation endpoints.

    Schema matches case-storage-design.md Section 4.7 (case_messages table).
    """

    message_id: str
    turn_number: int = Field(
        ..., description="Turn number in conversation (user messages increment turn)"
    )
    investigation_turn: Optional[int] = Field(
        None,
        description=(
            "Which turn OF THE INVESTIGATION this row belongs to (#1387): the "
            "message clock at this row minus the out-of-band turns at or "
            "before it. `turn_number` is the message clock and advances on "
            "every exchange, asides included (small talk, trivia, questions "
            "about FaultMaven itself); this does not, so an aside carries the "
            "same value as the investigation turn before it. A client "
            'displaying "Turn N" against a conversation row should prefer '
            "this, and keep `turn_number` for anything that ADDRESSES a turn "
            "(anchors, `uploaded_at_turn` lookups) — those are message-clock "
            "references and re-basing them breaks jump-to-turn. On the newest "
            "row this equals `TurnResponse.investigation_turn`, which is the "
            "same quantity read at the case level. Null on a row that owns no "
            "turn — a `system` notice reporting a background job, stamped with "
            "whichever turn was open when the job finished — and on a server "
            "that predates the field."
        ),
    )
    role: Literal["user", "assistant", "system"]
    content: str
    created_at: str = Field(
        ..., description="ISO 8601 datetime string (matches SQL schema)"
    )

    # Optional fields
    author_id: Optional[str] = Field(None, description="User who created the message")
    token_count: Optional[int] = Field(None, description="Number of tokens in content")
    metadata: Optional[Dict[str, Any]] = Field(
        None, description="Tools used and other per-turn detail."
    )
    sources: Optional[List[Source]] = Field(
        None,
        description=(
            "On an assistant row: the knowledge-base sections the model was "
            "given on that turn — pre-fetched, found for the user's question "
            "about the knowledge base, or found by the assistant's own kb_qa "
            "search and used in its reply (`metadata.trigger`) — exactly as the "
            "live `TurnResponse.sources` "
            "returned them, `new_this_turn` included, and gated the same way "
            "for the reader making this request: an excerpt of a runbook the "
            "reader cannot open, or one with no `metadata.document_id`, is "
            "returned with empty `content`, null `confidence` and "
            '`metadata` of only `{"access": "restricted", "runbook": n}`. '
            "`n` is an integer from 1, numbered by first appearance among this "
            "row's redacted entries and derived from nothing else, never the "
            "runbook's id: entries sharing `n` are sections of one runbook. "
            "Numbers are per list, so the same `n` in two rows says nothing "
            "about whether they are one runbook. The operator break-glass "
            "transcript (`/admin/cases/{case_id}/messages`) returns the stored "
            "copy, ungated and with no `runbook` key. "
            "Null on a row whose turn listed none (and on every user or "
            "system row)."
        ),
    )


# The failure kinds a ``MessageRetrievalDebugInfo.storage_errors`` entry names.
# Any reader of a case can ask for debug info, so an entry carries a fixed code
# and the exception's class name, never its text; the text goes to the server
# log beside it (#2072).
MESSAGE_PARSE_FAILED = "MESSAGE_PARSE_FAILED"
STORAGE_ERROR_CODES = (MESSAGE_PARSE_FAILED,)
_STORAGE_ERROR_ENTRY = re.compile(
    rf"^({'|'.join(map(re.escape, STORAGE_ERROR_CODES))}): {CLASS_NAME_PATTERN}$"
)


def debug_error(code: str, exc: BaseException) -> str:
    """One ``storage_errors`` entry: ``CODE: ExceptionClass``, no exception text.

    Always an entry the model accepts: an unknown code is a programming error,
    and a class name that is not a plain identifier is reported as ``Exception``.
    """
    if code not in STORAGE_ERROR_CODES:
        raise ValueError(f"Unknown storage error code: {code!r}")
    return f"{code}: {exception_class_name(exc)}"


class MessageRetrievalDebugInfo(BaseModel):
    """Debug information for message retrieval operations."""

    redis_key: str = Field(..., description="Redis key used for message storage")
    redis_operation_time_ms: float = Field(
        ..., description="Time taken for Redis operation"
    )
    storage_errors: List[str] = Field(
        default_factory=list,
        description=(
            "One entry per failure, as a fixed code and the exception's class "
            "name (`CODE: ExceptionClass`, e.g. `MESSAGE_PARSE_FAILED: "
            "ValueError`). Code: `MESSAGE_PARSE_FAILED` (a stored row that "
            "could not be loaded or converted to the response format; it is "
            "skipped). A read that fails as a whole answers an error status, "
            "not an entry here. The exception's text is in the server log."
        ),
    )
    message_parsing_errors: int = Field(
        default=0, description="Number of messages that failed to parse"
    )

    @field_validator("storage_errors")
    @classmethod
    def _coded_entries_only(cls, entries: List[str]) -> List[str]:
        """Refuse any entry ``debug_error`` did not produce: it could carry text."""
        if not all(_STORAGE_ERROR_ENTRY.fullmatch(entry) for entry in entries):
            raise ValueError("storage_errors entries must be `CODE: ExceptionClass`")
        return entries


class CaseMessagesResponse(BaseModel):
    """Enhanced response model for case message retrieval with debugging support."""

    messages: List[Message] = Field(..., description="Array of conversation messages")
    total_count: int = Field(..., description="Total number of messages in the case")
    retrieved_count: int = Field(
        ...,
        description=(
            "Number of messages returned on this page: fewer than the page "
            "consumed when a stored row could not be loaded or converted and "
            "was skipped"
        ),
    )
    has_more: bool = Field(
        ..., description="Whether more messages are available for pagination"
    )
    next_offset: Optional[int] = Field(
        None, description="Offset for next page (null if no more pages)"
    )
    debug_info: Optional[MessageRetrievalDebugInfo] = Field(
        None, description="Debug information (only when include_debug=true)"
    )


class TitleGenerateResponse(BaseModel):
    """Response model for title generation."""

    case_id: str
    generated_title: str
    success: bool = True
    message: str = "Title generated successfully"


class TitleResponse(BaseModel):
    """Simplified title response schema per API spec."""

    schema_version: str = "3.1.0"
    title: str


class SimpleAgentResponse(BaseModel):
    """Simplified AgentResponse schema per API spec."""

    response_type: ResponseType
    content: str
    session_id: str
    case_id: Optional[str] = None
    likelihood: Optional[float] = None
    sources: List[Dict[str, Any]] = Field(default_factory=list)
    next_action_hint: Optional[str] = None


# --- Data Preprocessing Models ---


class SourceMetadata(BaseModel):
    """Metadata about data source origin, used for classification boosting."""

    source_type: Literal["file_upload", "text_paste", "page_capture"]
    source_url: Optional[str] = Field(None, description="URL if from page capture")


class ClassificationResult(BaseModel):
    """
    Result of data type classification

    Used by the classification service to return classification decision
    with confidence scoring and metadata about how the classification was made.
    """

    data_type: DataType = Field(..., description="Classified data type")
    confidence: float = Field(
        ..., description="Classification confidence score (0.0-1.0)", ge=0.0, le=1.0
    )
    source: Literal[
        "user_override",
        "agent_hint",
        "browser_context",
        "source_url",
        "rule_based",
        "rule_based_best_effort",
    ] = Field(..., description="How the classification was determined")
    classification_failed: bool = Field(
        default=False,
        description=(
            "True if the classifier could not decide the type. Where an "
            "extractor would run, the upload is put to the user as type "
            "choices; otherwise it passes through as unstructured_text"
        ),
    )
    suggested_types: Optional[List[DataType]] = Field(
        None, description="Suggested data types for ambiguous cases (user fallback)"
    )
    source_type: Optional[str] = Field(
        None,
        description="Origin of the content: page_capture, user_paste, file_upload. "
        "Propagated from Attachment.source_metadata when available.",
    )
