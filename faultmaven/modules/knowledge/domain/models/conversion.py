"""Domain models for document-to-runbook conversion.

Defines the data structures for the conversion pipeline:
- ConversionJob: Tracks a conversion request lifecycle
- ConversionDraft: Individual runbook draft generated from a source document
- Analysis models: LLM analysis and failure mode detection results
- Request/Response models: API contract types
"""

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from faultmaven.modules.case.contracts import (
    SolutionOutcome,
    action_content_key,
    executed_actions,
    mechanism_for_display,
    solution_content_key,
    solution_display_title,
    solution_outcome,
)
from faultmaven.modules.knowledge.domain.models.validation import (
    QualityScore,
    ValidationResult,
)
from faultmaven.modules.knowledge.draft_content import DRAFT_CONTENT_MAX_CHARS
from faultmaven.modules.knowledge.taxonomy import RunbookDomain
from faultmaven.utils.runbook_id import runbook_id_from_parts

# =============================================================================
# Enums
# =============================================================================


class ConversionStatus(str, Enum):
    """The states a ``conversion_jobs`` row may hold.

    This set and ``conversion_jobs_status_check`` are ONE vocabulary, and the
    database is the wider half of the pair — so this enum must admit every value
    the CHECK does, or a row the database accepts cannot be read back.
    ``get_conversion`` calls ``ConversionStatus(job.status)``, which raises
    ``ValueError`` on an unknown value, i.e. a 500 on
    ``GET /knowledge/conversions/{id}``.

    ``CANCELLED`` is here for exactly that reason and has **no writer** today.
    It is admitted by the CHECK (since the clean baseline), so a row carrying it
    is representable; removing it from the CHECK instead would be a tightening
    that can reject an existing row, whereas widening the enum cannot reject
    anything. Closing the divergence on the side that cannot fail is the whole
    argument. ``PARTIAL`` was the mirror-image half — in the enum, absent from
    the CHECK — and migration 047 closed it.

    ``tests/unit/modules/knowledge/test_conversion_status_vocabulary.py`` pins
    the two halves against each other so this cannot drift again silently; see
    #520 for the same drift class in other enum/CHECK pairs.
    """

    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DraftStatus(str, Enum):
    DRAFT = "draft"
    VERIFIED = "verified"
    DISCARDED = "discarded"


class SourceType(str, Enum):
    DOCUMENT = "document"
    CASE = "case"


class ConversionErrorCode(str, Enum):
    """Structured error codes for frontend translation."""

    # File-level errors
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    FILE_CORRUPT = "FILE_CORRUPT"
    FILE_EMPTY = "FILE_EMPTY"
    ENCODING_ERROR = "ENCODING_ERROR"
    # No text to read, in any format: a scanned PDF, a PDF with no pages or a
    # page tree pypdf reads as empty, a whitespace-only file (#2593)
    NO_TEXT_LAYER = "NO_TEXT_LAYER"

    # Content-level errors
    DOCUMENT_TOO_LONG = "DOCUMENT_TOO_LONG"
    DOCUMENT_TOO_SHORT = "DOCUMENT_TOO_SHORT"
    # pypdf's limits refused it, or reading it outran its time limit (#2153)
    DOCUMENT_TOO_COMPLEX = "DOCUMENT_TOO_COMPLEX"
    NOT_ACTIONABLE = "NOT_ACTIONABLE"
    NO_FAILURE_MODES = "NO_FAILURE_MODES"
    ALREADY_A_RUNBOOK = "ALREADY_A_RUNBOOK"
    NO_TECHNICAL_CONTENT = "NO_TECHNICAL_CONTENT"

    # Case-conversion errors (case → runbook produce path)
    MISSING_ROOT_CAUSE = "MISSING_ROOT_CAUSE"
    CASE_RUNBOOK_EXISTS = "CASE_RUNBOOK_EXISTS"
    # Its uncut parts alone are over CASE_SOURCE_MAX_CHARS (#3116 B5b)
    CASE_SOURCE_TOO_LONG = "CASE_SOURCE_TOO_LONG"

    # No extraction worker was free within the bound; retry (#2153)
    CONVERSION_BUSY = "CONVERSION_BUSY"

    # LLM errors
    LLM_UNAVAILABLE = "LLM_UNAVAILABLE"
    LLM_PARSE_ERROR = "LLM_PARSE_ERROR"
    LLM_GENERATION_FAILED = "LLM_GENERATION_FAILED"

    # Auth errors
    INSUFFICIENT_PERMISSIONS = "INSUFFICIENT_PERMISSIONS"

    # Validation errors
    VALIDATION_FAILED = "VALIDATION_FAILED"
    DRAFT_NOT_FOUND = "DRAFT_NOT_FOUND"
    DRAFT_ALREADY_VERIFIED = "DRAFT_ALREADY_VERIFIED"


# =============================================================================
# LLM Analysis Models (structured output from analysis call)
# =============================================================================


class FailureModeAnalysis(BaseModel):
    id: str
    title: str
    domain: str
    service: str
    symptom_class: List[str]
    severity: Optional[str]  # None: the source carried no severity
    symptoms_summary: str
    resolution_summary: str


class SourceAssessment(BaseModel):
    content_type: str
    actionability_rating: str = Field(description="low, medium, or high")
    missing_information: List[str]


class AnalysisResult(BaseModel):
    is_actionable: bool
    failure_modes: List[FailureModeAnalysis]
    source_assessment: SourceAssessment


# =============================================================================
# Content Triage Model (structured output from classifier call)
# =============================================================================


class TriageResult(BaseModel):
    is_actionable: bool
    # Bounded so an out-of-range value cannot reach the hard-reject threshold
    # from any construction site. The one parse site repairs first
    # (``document_preprocessor._triage_confidence``, fm#1672).
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str


# =============================================================================
# Preprocessing Result
# =============================================================================


class RedactionEntry(BaseModel):
    type: str
    count: int
    context: str


class RedactionReport(BaseModel):
    redactions: List[RedactionEntry] = Field(default_factory=list)
    warning: Optional[str] = None
    total_redacted: int = 0


class PreprocessingResult(BaseModel):
    extracted_text: str
    source_metadata: dict
    redaction_report: RedactionReport = Field(default_factory=RedactionReport)
    triage_result: Optional[TriageResult] = None
    warnings: List[str] = Field(default_factory=list)
    is_rejected: bool = False
    rejection_reason: Optional[str] = None
    error_code: Optional[str] = None
    token_count: int = 0


# =============================================================================
# Source File Info
# =============================================================================


class SourceFileInfo(BaseModel):
    """What the client is told about a conversion's source: its name, size and
    type. Never where it is: no backend holds a conversion source, so there is
    no storage key to give, and a server filesystem path is not the client's
    to see (#836)."""

    filename: str
    size_bytes: int
    content_type: str


# =============================================================================
# Conversion Draft
# =============================================================================


class ConversionDraft(BaseModel):
    draft_id: str
    runbook_id: str
    title: str
    scope: str
    status: DraftStatus = DraftStatus.DRAFT
    source_type: SourceType = SourceType.DOCUMENT
    case_id: Optional[str] = None
    validation: ValidationResult
    quality_score: QualityScore
    content_preview: str = Field(
        max_length=500, description="First 500 chars of generated markdown"
    )
    #: ``conversion_drafts.content``, the draft's one home (#1950): every
    #: replica serves the same text. Required: there is no draft without it.
    content: str = Field(description="Full markdown content, frontmatter included")
    quality_warning: Optional[str] = Field(
        default=None, description="Warning if quality score < 50"
    )


# =============================================================================
# Conversion Error (for partial failures)
# =============================================================================


class ConversionError(BaseModel):
    failure_mode_id: str
    error: str
    retryable: bool = False


# =============================================================================
# Conversion Response
# =============================================================================


class ConversionResponse(BaseModel):
    conversion_id: str
    status: ConversionStatus
    source_file: SourceFileInfo
    analysis: AnalysisResult
    drafts: List[ConversionDraft]
    warnings: List[str] = Field(default_factory=list)
    created_at: datetime

    def has_live_draft(self) -> bool:
        """True if any draft is not discarded — i.e. a runbook already exists (or
        is pending) for this source. The single definition of "already produced a
        runbook" shared by the case→runbook idempotence guards."""
        return any(d.status != DraftStatus.DISCARDED for d in self.drafts)


# =============================================================================
# Draft Management Request/Response
# =============================================================================


class DraftUpdateRequest(BaseModel):
    content: str = Field(
        min_length=100,
        max_length=DRAFT_CONTENT_MAX_CHARS,
        description="Full runbook markdown content including frontmatter",
    )


class VerifyResponse(BaseModel):
    draft_id: str
    runbook_id: str
    status: str = "verified"
    knowledge_item_id: str
    ingested: bool
    ingested_at: Optional[datetime] = None
    collection: str
    chunks_created: int


# =============================================================================
# Case-to-Runbook Conversion Request
# =============================================================================


class CaseConversionRequest(BaseModel):
    """Data extracted from a RESOLVED case for runbook generation.

    Runbooks codify complete troubleshooting scenarios — root cause + verified
    solution — so only RESOLVED cases reach this request shape.

    Fields are populated from the Case domain model:
    - title: Case.title
    - description: Case.problem_verification.symptom_statement
    - root_cause: Case.root_cause_conclusion.root_cause
    - root_cause_mechanism: Case.root_cause_conclusion.mechanism
    - root_cause_conditions: Case.root_cause_conclusion.contributing_factors
    - applied_solutions / proposed_solutions: Structured text from
      Case.solutions[] (title, steps, commands, risks), by outcome
    - hypotheses_summary: Validated hypothesis statements from Case.hypotheses
    - working_conclusion / working_conclusion_reasoning:
      Case.working_conclusion.statement / .reasoning
    - evidence_briefs: the first 10 Case.evidence[].summary
    - severity: Case.problem_verification.severity (None when not assessed)

    No ``service``, and no ``tags``, by design (#1880). A runbook's ``service``
    is the TECHNOLOGY (postgresql, redis, kubernetes); what a case records is
    the user's own service ("checkout", "payment-api"), an incident identifier
    that matches no runbook and must not enter reusable knowledge. A case
    carries no technology field, so the conversion prompt infers it from the
    source material, as it already classifies ``symptom_class``
    (``case_authoring.TECHNOLOGY_RULE``).
    """

    # An unknown field is refused, not dropped: a caller passing a renamed
    # field (``solutions``, ``evidence_summary``) would lose its data (#3116).
    model_config = ConfigDict(extra="forbid")

    case_id: str
    title: str
    description: str
    root_cause: Optional[str] = None
    root_cause_mechanism: Optional[str] = None
    # The cause's co-necessary conditions (#1096). A cause the investigation
    # established as a conjunction reaches the runbook whole or the runbook
    # records half a cause — the same defect the resolution summary carried.
    root_cause_conditions: List[str] = Field(default_factory=list)
    # Kept apart because the source's cut drops proposed blocks and never an
    # applied one (#3116 B5b).
    applied_solutions: List[str] = Field(default_factory=list)
    proposed_solutions: List[str] = Field(default_factory=list)
    hypotheses_summary: str = ""
    working_conclusion: str = ""
    working_conclusion_reasoning: str = ""
    evidence_briefs: List[str] = Field(default_factory=list)
    domain: str = "application"
    symptom_class: List[str] = Field(default_factory=list)
    severity: Optional[str] = None  # None: the case recorded no severity
    scope: str = "personal"

    @classmethod
    def from_case(cls, case, scope: str = "personal") -> "CaseConversionRequest":
        """Extract runbook generation data from a RESOLVED Case domain object.

        Reusable by both the API route and the milestone engine.
        """
        # Root cause
        rc_obj = getattr(case, "root_cause_conclusion", None)
        root_cause = getattr(rc_obj, "root_cause", None) if rc_obj else None
        # Normalized for display (#1097): a runbook OUTLIVES the case it came
        # from, so a legacy conclusion's dangling "→ the problem" terminal would
        # be preserved as knowledge rather than just shown once in a summary.
        rc_mechanism = (
            mechanism_for_display(getattr(rc_obj, "mechanism", None))
            if rc_obj
            else None
        )
        rc_conditions = (
            list(getattr(rc_obj, "contributing_factors", None) or []) if rc_obj else []
        )

        # Problem description
        pv = getattr(case, "problem_verification", None)
        symptom = (getattr(pv, "symptom_statement", "") or "") if pv else ""
        severity = getattr(pv, "severity", None) if pv else None

        # Solutions
        #
        # A solution whose matching ProposedAction was never executed —
        # superseded/rejected or engine-downgraded to DIAGNOSTIC
        # (SolutionOutcome.FAILED) — is dropped so its commands can't be laundered
        # into the generated runbook. Surviving solutions are tagged with their
        # outcome and ordered executed-first so the conversion prompt treats fixes
        # the user actually ran as remediation material and unconfirmed proposals as
        # candidates.
        #
        # Each is classified against only the actions with its content key, the
        # only ones the classifier reads, indexed once: linear in solutions and
        # actions, not their product (#3116 B5b). Which ran is the record's
        # (``progress.outcome``, read duck-typed; #3140 S4c-2b), read once:
        # ``solution_outcome`` with no record is the rule for the rest.
        record = getattr(getattr(case, "progress", None), "outcome", None)
        actions = list(getattr(case, "proposed_actions", []) or [])
        ran = {action_content_key(a) for a in executed_actions(record, actions)}
        actions_by_key: Dict[tuple, list] = {}
        for action in actions:
            actions_by_key.setdefault(action_content_key(action), []).append(action)
        applied_blocks: List[str] = []
        proposed_blocks: List[str] = []
        for sol in getattr(case, "solutions", []) or []:
            key = solution_content_key(sol)
            matching = [] if key is None else actions_by_key.get(key, [])
            outcome = (
                SolutionOutcome.APPLIED
                if key in ran
                else solution_outcome(sol, matching, None)
            )
            if outcome == SolutionOutcome.FAILED:
                continue
            parts = []
            if outcome == SolutionOutcome.APPLIED:
                parts.append("Outcome: applied — the user executed this fix")
            else:
                parts.append("Outcome: proposed — not executed / not confirmed")
            if t := solution_display_title(sol):
                parts.append(f"Solution: {t}")
            if v := getattr(sol, "immediate_action", None):
                parts.append(f"Immediate action: {v}")
            if v := getattr(sol, "longterm_fix", None):
                parts.append(f"Permanent fix: {v}")
            for attr, label, fmt in [
                (
                    "implementation_steps",
                    "Steps",
                    lambda s: "\n".join(f"  {i+1}. {x}" for i, x in enumerate(s)),
                ),
                ("commands", "Commands", lambda s: "\n".join(f"  $ {x}" for x in s)),
                ("risks", "Risks", lambda s: "; ".join(s)),
            ]:
                if v := getattr(sol, attr, None):
                    parts.append(
                        f"{label}:\n{fmt(v)}"
                        if attr != "risks"
                        else f"{label}: {fmt(v)}"
                    )
            # parts always has the Outcome line; require substantive content too.
            if len(parts) > 1:
                block = "\n".join(parts)
                if outcome == SolutionOutcome.APPLIED:
                    applied_blocks.append(block)
                else:
                    proposed_blocks.append(block)

        # Hypotheses
        hypotheses = getattr(case, "hypotheses", {}) or {}
        validated = []
        for h_id, h in hypotheses.items() if isinstance(hypotheses, dict) else []:
            status = getattr(h, "state", None)
            val = status.value if hasattr(status, "value") else str(status)
            if val == "validated":
                validated.append(getattr(h, "statement", None) or str(h))
        hyp_summary = "; ".join(validated) if validated else ""

        # Working conclusion and evidence
        wc = getattr(case, "working_conclusion", None)
        briefs = [
            getattr(e, "summary", None) for e in (getattr(case, "evidence", []) or [])
        ]

        # Resolve `domain` to a ``RunbookDomain`` value so the generated
        # runbook passes validation. The keyword map is intentionally narrow
        # — match on the symptom and root-cause text. When nothing matches we
        # fall back to "application" (the broadest valid bucket) rather than
        # "general" (rejected by RunbookValidator).
        signal_text = " ".join(
            [
                symptom,
                root_cause or "",
                rc_mechanism or "",
            ]
        ).lower()
        domain = _resolve_domain(signal_text)

        return cls(
            case_id=case.case_id,
            title=getattr(case, "title", "Untitled Case") or "Untitled Case",
            description=symptom,
            root_cause=root_cause,
            root_cause_mechanism=rc_mechanism,
            root_cause_conditions=rc_conditions,
            applied_solutions=applied_blocks,
            proposed_solutions=proposed_blocks,
            hypotheses_summary=hyp_summary,
            working_conclusion=(getattr(wc, "statement", "") or "") if wc else "",
            working_conclusion_reasoning=(
                (getattr(wc, "reasoning", None) or "") if wc else ""
            ),
            evidence_briefs=[b for b in briefs if b][:10],
            domain=domain,
            severity=severity.lower() if isinstance(severity, str) else None,
            scope=scope,
        )


# =============================================================================
# Domain Resolution
# =============================================================================

# Keyword maps for case-to-domain classification, keyed by the ``RunbookDomain``
# vocabulary so a key cannot name a domain the validator refuses.
# ``application`` is the catch-all default and intentionally has no keywords —
# anything that matches none of the others lands there.
_DOMAIN_KEYWORDS: dict[RunbookDomain, tuple[str, ...]] = {
    RunbookDomain.NETWORKING: (
        "istio",
        "envoy",
        "service mesh",
        "loadbalancer",
        "load balancer",
        "ingress",
        "egress",
        "dns",
        "tls",
        "ssl",
        "certificate",
        "proxy",
        "nginx",
        "haproxy",
        "destinationrule",
        "virtualservice",
        "gateway",
        "route",
        "routing",
        "upstream",
        "downstream",
        "connection pool",
        "503",
        "504",
        "502",
        "network",
        "tcp",
        "udp",
        "grpc",
    ),
    RunbookDomain.DATABASE: (
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "redis",
        "memcached",
        "mongodb",
        "mongo",
        "cassandra",
        "elasticsearch",
        "opensearch",
        "rds",
        "deadlock",
        "vacuum",
        "replication lag",
        "replica lag",
        "query",
        "index",
        "sql",
        "db pool",
        "connection pool exhaustion",
    ),
    RunbookDomain.COMPUTE: (
        "kubernetes",
        "k8s",
        "pod",
        "container",
        "docker",
        "deployment",
        "statefulset",
        "replicaset",
        "daemonset",
        "node",
        "oom",
        "out of memory",
        "cpu throttl",
        "memory leak",
        "crashloop",
        "imagepull",
        "ec2",
        "vm",
    ),
    RunbookDomain.SECURITY: (
        "auth",
        "oauth",
        "jwt",
        "rbac",
        "iam",
        "permission",
        "forbidden",
        "unauthorized",
        " 401",
        " 403",
        "secret",
        "vault",
        "credential",
        "token",
        "cve",
        "vulnerability",
        "encryption",
    ),
    RunbookDomain.STORAGE: (
        "s3",
        "ebs",
        "efs",
        "pvc",
        " pv ",
        "volume",
        "disk full",
        "no space",
        "blob storage",
        "gcs",
        "azure storage",
        "bucket",
        "object storage",
    ),
    RunbookDomain.MESSAGING: (
        "kafka",
        "rabbitmq",
        "pubsub",
        "sqs",
        "sns",
        "kinesis",
        "queue",
        "topic",
        "partition",
        "consumer lag",
        "broker",
        "nats",
        "activemq",
    ),
}


def _resolve_domain(text: str) -> str:
    """Pick the runbook taxonomy domain that best matches the case signals.

    Counts substring matches per domain over ``text`` (already lowercased by
    the caller) and returns the highest-scoring domain. Ties are broken by
    the dict iteration order. Falls back to "application" when no keyword
    fires — the catch-all bucket for web apps, microservices, and generic
    app-layer issues that the other domains don't cover.
    """
    if not text:
        return RunbookDomain.APPLICATION.value
    scores: dict[RunbookDomain, int] = {}
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        scores[domain] = sum(1 for k in keywords if k in text)
    best_domain, best_score = max(scores.items(), key=lambda kv: kv[1])
    if best_score == 0:
        return RunbookDomain.APPLICATION.value
    return best_domain.value


# =============================================================================
# ID Generation Utilities
# =============================================================================


def generate_conversion_id() -> str:
    return f"conv_{uuid.uuid4().hex[:12]}"


def generate_draft_id() -> str:
    return f"draft_{uuid.uuid4().hex[:12]}"


def generate_runbook_id(failure_mode: FailureModeAnalysis) -> str:
    """Generate kebab-case ID from service and failure description.

    Delegates to ``runbook_id_from_parts``, the single mint point this and
    ``ConversionService.create_runbook`` now share (#1213 follow-up). The
    expression that used to live here is preserved exactly — byte-identical
    output is pinned by a differential test, because this value is persisted to
    ``conversion_drafts.runbook_id`` and into runbook frontmatter, so a drift
    here orphans rows that already exist.
    """
    return runbook_id_from_parts(failure_mode.service, failure_mode.title)
