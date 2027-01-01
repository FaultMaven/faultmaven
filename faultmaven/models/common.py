"""Common models shared across FaultMaven.

This module contains foundational models used throughout the application:
- SessionContext: Session management and state tracking
- AgentState: Agent workflow and execution state
- API Response models: TroubleshootingResponse
- Search models: SearchRequest, SearchResult

Note: Datetime utility functions (utc_timestamp, parse_utc_timestamp) have been
moved to faultmaven.utils.datetime to avoid circular dependencies.
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict

from faultmaven.utils.serialization import to_json_compatible


class AgentState(TypedDict):
    """State representation for the LangGraph agent"""

    session_id: str
    user_query: str
    current_phase: str
    case_context: Dict[str, Any]
    findings: List[Dict[str, Any]]
    recommendations: List[str]
    confidence_score: float
    tools_used: List[str]
    awaiting_user_input: bool
    user_feedback: str


class SessionContext(BaseModel):
    """Session context for maintaining state across requests"""

    # Core session fields (spec-compliant: authentication only)
    session_id: str = Field(..., description="Unique session identifier")
    user_id: str = Field(
        ..., description="User identifier - REQUIRED for authorization"
    )
    # Multi-device support fields (spec lines 263-269)
    client_id: Optional[str] = Field(
        None, description="Client/device identifier for session resumption"
    )
    session_resumed: bool = Field(
        False, description="Whether this session was resumed from existing"
    )
    # Server-set only: the IdP session an SSO login opened, which logout
    # revokes with the deployment's IdP key. It lived in ``metadata``, which
    # clients write on create and replace on update, so a client could plant
    # another user's IdP session id on a session of its own and have logout
    # end it (#2301 review). No route accepts it.
    provider_session_id: Optional[str] = Field(
        None,
        description="The IdP session this session's SSO login opened; server-set",
    )
    # Server-set only, by ``archive_session``; in ``metadata`` a client could
    # replace it (#1854). No route accepts it.
    status: Literal["active", "archived"] = Field(
        "active", description="Whether the session is archived; server-set"
    )
    # Server-set only, from the create request's typed ``session_type``; in
    # ``metadata`` a client could replace it on create or on update (#2772).
    # A ``session_type`` key in client ``metadata`` is not the session's type.
    # No route accepts it as an update.
    session_type: str = Field(
        "troubleshooting", description="The session's type, set at creation"
    )

    # Timestamps
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Session creation timestamp",
    )
    last_activity: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Last activity timestamp",
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Last update timestamp",
    )
    expires_at: Optional[datetime] = Field(
        None,
        description=(
            "When the session lapses: its last write plus SESSION_TIMEOUT_MINUTES, "
            "the TTL the session store set with that write"
        ),
    )

    # Session metadata (authentication context only)
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="Additional session metadata"
    )

    # json_encoders removed in Pydantic V2 - datetime serialization handled by default.
    # extra="forbid": a writer passing an undeclared field fails at construction
    # instead of being silently dropped (#1638). Both session stores rebuild this
    # model field by field, so an old stored session never reaches it as extras.
    model_config = ConfigDict(extra="forbid")


class TroubleshootingResponse(BaseModel):
    """Response model for troubleshooting results"""

    session_id: str = Field(..., description="Session identifier")
    case_id: str = Field(..., description="Unique case identifier")
    status: str = Field(..., description="Status of the case")
    findings: List[Dict[str, Any]] = Field(
        ..., description="Detailed findings from the case"
    )
    root_cause: Optional[str] = Field(None, description="Identified root cause")
    recommendations: List[str] = Field(..., description="Actionable recommendations")
    confidence_score: float = Field(
        ..., description="Confidence in the analysis (0.0-1.0)"
    )
    estimated_mttr: Optional[str] = Field(
        None, description="Estimated Mean Time To Resolution"
    )
    next_steps: List[str] = Field(
        default_factory=list, description="Recommended next steps"
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Case creation timestamp",
    )
    completed_at: Optional[datetime] = Field(
        None, description="Case completion timestamp"
    )

    # json_encoders removed in Pydantic V2 - datetime serialization handled by default
    model_config = ConfigDict()


class SearchRequest(BaseModel):
    """Request model for knowledge base search"""

    query: str = Field(..., description="Search query", min_length=1)
    document_type: Optional[str] = Field(None, description="Filter by document type")
    category: Optional[str] = Field(None, description="Filter by document category")
    tags: Optional[str] = Field(None, description="Filter by tags (comma-separated)")
    # String values only (#3365): ``document_type`` lands in the vector query's
    # ``where`` clause, so no caller-built structure may reach it.
    filters: Optional[Dict[str, str]] = Field(
        None, description="Advanced filters for search; every value is a string"
    )
    similarity_threshold: Optional[float] = Field(
        None, description="Minimum similarity score threshold (0.0-1.0)", ge=0.0, le=1.0
    )
    rank_by: Optional[str] = Field(
        None, description="Field to rank results by (e.g., priority)"
    )
    limit: int = Field(
        default=10, description="Maximum number of results", gt=0, le=100
    )


class SearchResult(BaseModel):
    """Model for search result item"""

    document_id: str = Field(..., description="Document identifier")
    title: str = Field(..., description="Document title")
    document_type: str = Field(..., description="Document type")
    tags: List[str] = Field(..., description="Document tags")
    score: float = Field(..., description="Search relevance score")
    snippet: str = Field(..., description="Relevant content snippet")
    content: Optional[str] = Field(
        default=None,
        description=(
            "The matched chunk's full text, where ``snippet`` is its first 200 "
            "characters. A chunk is one section of a runbook (chunking is "
            "structure-aware), so this is what answers 'what does the runbook "
            "say'. None when the store returned no text."
        ),
    )
    parent_document_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of the parent knowledge_items row this hit's chunk belongs to. "
            "None when the hit carries "
            "no parent identity. Distinct from document_id, which for a chunk hit "
            "is the chunk id."
        ),
    )
    total_chunks: Optional[int] = Field(
        default=None,
        description=(
            "How many chunks the parent document was split into at index time, "
            "as stamped on THIS hit's chunk. Lets a consumer read a hit count "
            "relative to the document's own length: one hit on a one-chunk "
            "document is a COMPLETE match, while one hit on a fourteen-chunk "
            "runbook is a marginal one. None when the stamp is absent "
            "(pre-stamp content), which consumers must read as 'unknown', "
            "never as 'small'."
        ),
    )

    status: Optional[str] = Field(
        default=None,
        description="The runbook's lifecycle state, as its frontmatter gives it.",
    )
    last_updated: Optional[str] = Field(
        default=None,
        description="The date the runbook's frontmatter says it was last updated.",
    )

    rerank_score: Optional[float] = Field(
        default=None,
        description=(
            "The blended reranker score this hit was ORDERED by, when it came "
            "from a hybrid search. Relative to one candidate set, so it is not "
            "comparable across queries and no admission floor may be expressed "
            "in it — that is what ``score`` (raw cosine) is for. None on the "
            "pure-vector path, where ordering IS ``score``."
        ),
    )
