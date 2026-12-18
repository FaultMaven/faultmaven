"""Phase-adaptive UI response models for milestone-based investigation.

These models provide optimized responses for the browser extension UI based on case state.
Each state (INQUIRY, INVESTIGATING, RESOLVED) returns a different response schema
with fields relevant to that phase of the investigation.

This eliminates the need for multiple API calls to assemble UI state.
"""

from datetime import datetime
from typing import Annotated, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field

from faultmaven.models.api_models import (
    DISPOSITION_ELIGIBILITY_DELTA,
    DISPOSITION_ELIGIBILITY_DESCRIPTION,
    VALID_NEXT_STATES_DESCRIPTION,
    ProgressTransparencyInfo,
)
from faultmaven.modules.case.domain.models.conclusion import ConfidenceLevel
from faultmaven.modules.case.domain.models.hypothesis import (
    HypothesisCategory,
    HypothesisState,
)
from faultmaven.modules.case.domain.models.lifecycle import (
    CaseState,
    ClosureReason,
    DispositionEligibility,
)
from faultmaven.modules.case.domain.models.problem import (
    InvestigationStage,
    ProblemStatus,
)
from faultmaven.modules.case.domain.services.case_action_manager import (
    SelectableNextState,
)

# ============================================================
# Supporting Models for Phase-Adaptive Responses
# ============================================================


class InquiryRequestSummary(BaseModel):
    """Summary of user's initial request during INQUIRY phase."""

    original_message: str = Field(
        description="User's original problem description", max_length=1000
    )

    parsed_intent: str = Field(
        description="Detected intent: diagnose_error | performance_issue | availability | guidance | other",
        max_length=100,
    )

    severity: str = Field(
        description="Detected severity: critical | high | medium | low | unknown",
        max_length=50,
    )


class InquiryQuestion(BaseModel):
    """A question the agent needs answered during INQUIRY."""

    question_id: str = Field(description="Unique question identifier")

    text: str = Field(description="The question text", max_length=500)

    priority: str = Field(description="Priority: high | medium | low", max_length=50)

    answered: bool = Field(
        default=False, description="Whether user answered this question"
    )

    answer: Optional[str] = Field(
        default=None, description="User's answer if provided", max_length=2000
    )


class WorkingConclusionSummary(BaseModel):
    """Agent's current understanding during INVESTIGATING phase."""

    summary: str = Field(
        description="Current best theory about the problem", max_length=1000
    )

    confidence: float = Field(ge=0.0, le=1.0, description="Confidence level (0.0-1.0)")

    last_updated: datetime = Field(description="When this conclusion was last updated")


class InvestigationProgressSummary(BaseModel):
    """Progress metrics for INVESTIGATING phase.

    Purely descriptive — all backward-looking facts, no speculative
    forward-looking predictions. The frontend derives "what's next"
    from current_stage if needed.
    """

    completed_indicators: List[str] = Field(
        default_factory=list,
        description="Completed progress indicators (e.g. symptom_verified, root_cause_identified)",
    )

    completed_stage_gates: List[str] = Field(
        default_factory=list,
        description=(
            "Completed stage-gate milestones (e.g. mitigation_accepted, "
            "solution_verified), as `CaseDetail.milestones_completed` lists them"
        ),
    )

    current_stage: InvestigationStage = Field(
        description="Current stage: DIAGNOSIS | MITIGATION | TREATMENT"
    )

    turns_without_progress: int = Field(
        default=0,
        description="Consecutive turns without milestone, evidence, or hypothesis progress",
    )

    total_evidence: int = Field(
        default=0, ge=0, description="Total evidence items collected"
    )

    active_hypotheses: int = Field(
        default=0, ge=0, description="Number of hypotheses currently being tested"
    )


class HypothesisSummary(BaseModel):
    """Summary of a hypothesis for INVESTIGATING phase UI."""

    hypothesis_id: str = Field(description="Hypothesis identifier")

    text: str = Field(description="Hypothesis statement", max_length=500)

    likelihood: float = Field(ge=0.0, le=1.0, description="Likelihood score (0.0-1.0)")

    state: HypothesisState = Field(
        description="Status: ACTIVE | VALIDATED | REFUTED | INCONCLUSIVE | RETIRED"
    )

    evidence_count: int = Field(
        ge=0, description="Number of evidence items related to this hypothesis"
    )

    refutation_reason: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Reason the hypothesis was refuted. Populated only when "
            "status=REFUTED; None otherwise. Mirrors the domain model's "
            "pair-integrity invariant."
        ),
    )

    # No ``max_length``, unlike its ``refutation_reason`` sibling, and the
    # asymmetry mirrors the domain: ``Hypothesis.refutation_reason`` carries a
    # hard 200-char bound, while ``Hypothesis.retirement_reason`` deliberately
    # does NOT — it truncates in a before-validator, because the user-retire
    # path writes the user's own message into it and a bound there would be a
    # hydration constraint that makes one over-length legacy row unloadable.
    # Re-imposing the bound at this seam would recreate that failure one layer
    # out: a value that slipped past truncation would raise ValidationError on
    # the whole ``GET /cases/{id}/ui`` response instead of costing one string
    # its tail.
    retirement_reason: Optional[str] = Field(
        default=None,
        description=(
            "Why the hypothesis was set aside WITHOUT a verdict. Populated only "
            "when status=RETIRED; None otherwise. Carried beside "
            "``refutation_reason`` because without it the Hypotheses tab cannot "
            "tell a hypothesis that was TESTED and abandoned from one the "
            "engine discarded having never grounded it — and retirement is by "
            "far the commoner end (40 retired against 8 refuted in the corpus), "
            "so the missing half was the larger one (#1142). The domain model "
            "truncates this to 200 characters rather than rejecting it, because "
            "the user-retire path writes the user's own message into the field."
        ),
    )


class EvidenceSummary(BaseModel):
    """Summary of evidence for INVESTIGATING phase UI."""

    evidence_id: str = Field(description="Evidence identifier")

    type: str = Field(
        description="Evidence type: log_file | metrics_data | config_file | etc.",
        max_length=100,
    )

    summary: str = Field(
        description="Brief summary of evidence content", max_length=500
    )

    timestamp: datetime = Field(description="When evidence was collected")

    relevance_score: float = Field(
        ge=0.0, le=1.0, description="Relevance to current investigation (0.0-1.0)"
    )

    collected_at_turn: int = Field(
        default=0, ge=0, description="Turn number when evidence was collected"
    )
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `collected_at_turn` keeps its meaning as the message clock "
            "and is what anchors and jump-to-turn are keyed on, so ADDRESS a "
            "turn with that and DISPLAY this one. Null when the server "
            "predates the field."
        ),
    )

    category: str = Field(
        default="OTHER",
        description="Evidence purpose: SYMPTOM_EVIDENCE | CAUSAL_EVIDENCE | SYMPTOM_ABSENCE_EVIDENCE | CAUSAL_ABSENCE_EVIDENCE | OTHER",
        max_length=50,
    )

    source_filename: Optional[str] = Field(
        default=None,
        description="Original filename of the source file, if evidence originated from an attachment.",
        max_length=255,
    )


class RootCauseSummary(BaseModel):
    """Root cause information for a RESOLVED or CLOSED case."""

    description: str = Field(
        description="The root cause the case concluded, or 'No root cause was "
        "recorded.' when it concluded none",
        max_length=1000,
    )

    root_cause_id: str = Field(
        description="When the case concluded a cause, the id of its first "
        "VALIDATED hypothesis, else of the standing hypothesis the conclusion "
        "named; otherwise 'unknown'"
    )

    category: str = Field(
        description="The category of the hypothesis `root_cause_id` names, else "
        "'other': " + " | ".join(c.value for c in HypothesisCategory),
        max_length=100,
    )

    cause_assurance: str = Field(
        description="Engine-derived assurance grade behind this cause "
        "(no_root | mechanistic | confirmed | unrecorded), read from the case's "
        "outcome record. "
        "The read-time label #572/INV-28 requires beside the cause text: only "
        "'confirmed' is counterfactually verified; 'mechanistic' is identified but "
        "unconfirmed; 'no_root' was stated by the assistant without graph validation; "
        "'unrecorded': the case's record holds no grade.",
        max_length=50,
    )

    cause_overclaim: bool = Field(
        default=False,
        description="True when the conclusion claims 'verified' certainty while the "
        "assurance grade is below 'confirmed' (conclusion_overclaims seam), as the "
        "case's record holds it; false when the grade is 'unrecorded'. The "
        "frontend should surface a caution affordance when set.",
    )


class SolutionSummary(BaseModel):
    """Solution information for a RESOLVED or CLOSED case."""

    description: str = Field(
        description="The last fix the case's outcome record holds as executed, "
        "or 'No fix was recorded as executed.'. The record is read only when it "
        "was folded under the case's current state; otherwise this reads as no fix",
        max_length=2000,
    )

    applied_at: datetime = Field(
        description="The case's terminal time, with or without a recorded fix: a "
        "RESOLVED case's `resolved_at`, a CLOSED case's `closed_at`. Nothing "
        "records when a fix ran"
    )

    applied_by: str = Field(
        description="The case's effective driver (user_id, ADR-020 D6): nothing "
        "records who ran a fix"
    )


# Not named ``VerificationStatus``: that collides with the enum of the same
# name in ``modules.case.domain.models``, and two classes sharing a short name
# make FastAPI's component naming depend on registration order, which is not
# stable across processes (#880). The docstring below is published verbatim as
# this component's `description` in the OpenAPI document, so it describes the
# model rather than explaining the naming.
class SolutionVerificationData(BaseModel):
    """Solution verification details for a RESOLVED or CLOSED case."""

    verified: bool = Field(
        description="Whether the case's outcome record, folded under the case's "
        "current state, holds rows confirming the fix; on a CLOSED case, only when "
        "its closure is on record and the close declined that confirmed resolution "
        "(`resolution_declined`). False with no such record"
    )

    verification_method: str = Field(
        description="'Evidence recorded in the case' when verified; else 'Not "
        "verified' on a CLOSED case whose closure is on record; else 'Not "
        "recorded', as with no outcome record folded under the case's current state",
        max_length=500,
    )

    details: str = Field(
        description='"The case\'s outcome was not recorded." with no outcome '
        "record folded under the case's current state, or on a CLOSED case with no "
        "closure on it; on a CLOSED case whose closure is on record, the closure's "
        "statement (its label where the record holds none); on a RESOLVED case, a "
        "sentence on whether the fix was confirmed",
        max_length=1000,
    )


class ResolutionSummary(BaseModel):
    """Overall resolution metrics for a RESOLVED or CLOSED case."""

    total_duration_minutes: int = Field(
        ge=0,
        description="Minutes from case creation to its terminal time: a RESOLVED "
        "case's `resolved_at`, a CLOSED case's `closed_at`",
    )

    milestones_completed: int = Field(
        ge=0,
        description=(
            "Count of the milestones `CaseDetail.milestones_completed` lists. "
            "A raw count, "
            "not a fraction: milestones complete opportunistically and a case "
            "can resolve without traversing the mitigation path, so there is no "
            "fixed total to compare against."
        ),
    )

    hypotheses_tested: int = Field(
        ge=0,
        description="Every hypothesis except one RETIRED with no evidence linked "
        "and no chain",
    )

    evidence_collected: int = Field(ge=0, description="Total evidence items collected")

    key_insights: List[str] = Field(
        default_factory=list,
        description="Up to five of the concluded cause's contributing factors (its "
        "co-necessary conditions); empty without a conclusion",
    )


class ReportAvailability(BaseModel):
    """Report generation availability status for a RESOLVED or CLOSED case."""

    report_type: str = Field(
        description="Type: resolution_summary | closure_summary | runbook",
        max_length=100,
    )

    status: str = Field(
        description="A summary report: auto_generated | skipped. A runbook: "
        "available (published) | draft",
        max_length=50,
    )

    reason: Optional[str] = Field(
        default=None,
        description="A summary report: how it was generated, or why it was "
        "skipped. A runbook: its title",
        max_length=500,
    )


class InquiryResponseData(BaseModel):
    """Nested inquiry data for INQUIRY phase response."""

    proposed_problem_statement: Optional[str] = Field(
        default=None,
        description="Agent's formalized problem statement (if ready)",
        max_length=1000,
    )

    problem_statement_confirmed: bool = Field(
        default=False, description="Whether user confirmed the problem statement"
    )

    inquiry_turns: int = Field(
        default=0,
        ge=0,
        description="Number of conversation turns during inquiry phase",
    )

    problem_confirmation: Optional[Dict] = Field(
        default=None, description="Problem type and severity guess"
    )


# InvestigationStrategyData removed (slice 2 cleanup): the descriptive
# `approach` string was the regex bait that fed the frontend's
# `getApproachHint` helper. With that helper removed in slice 4, the field
# had no remaining consumer. The model class and its
# `investigation_strategy` field on CaseUIResponse_Investigating are removed
# entirely. Post path-fork removal there is no prospective path to expose;
# the case shape (direct vs stabilized) is derived retrospectively.


class ProblemVerificationData(BaseModel):
    """Problem verification details for INVESTIGATING and terminal cases."""

    urgency_level: Optional[str] = Field(
        default=None,
        description=(
            "Business-impact urgency the investigation opened with, as the case "
            "record holds it: critical | high | medium | low; null when not "
            "assessed."
        ),
        max_length=50,
    )

    severity: Optional[str] = Field(
        default=None,
        description=(
            "Severity the user's problem confirmation gave, as the case record "
            "holds it: critical | high | medium | low; null when not assessed. "
            "Urgency never substitutes for it."
        ),
        max_length=50,
    )

    temporal_state: Optional[Literal["ongoing", "historical"]] = Field(
        default=None,
        description=(
            "Whether the problem was ongoing or historical, as reported when "
            "the investigation opened (Gate 1); null when not reported."
        ),
    )

    problem_status: Optional[ProblemStatus] = Field(
        default=None,
        description=(
            "Where the confirmed problem statement stands against the evidence: "
            "unverified | verified | revision_pending (a revised statement awaits "
            "the user's confirmation) | invalidated (the reported problem was not "
            "present: a false alarm)"
        ),
    )

    original_problem_statement: Optional[str] = Field(
        default=None,
        description=(
            "The statement the investigation opened on, when the evidence has "
            "since revised it; null when it was never revised."
        ),
    )

    pending_revision: Optional[str] = Field(
        default=None,
        description="The revised statement awaiting the user's confirmation.",
    )

    invalidation_finding: Optional[str] = Field(
        default=None,
        description="What showed the reported problem was not present (false alarm).",
    )


# ============================================================
# Phase-Adaptive Response Models
# ============================================================


class CaseUIResponse_Inquiry(BaseModel):
    """
    UI response for INQUIRY phase.

    Focus: Understanding the problem, asking clarifying questions.
    User hasn't committed to full investigation yet.
    """

    case_id: str = Field(description="Case identifier")

    state: Literal[CaseState.INQUIRY] = Field(
        default=CaseState.INQUIRY,
        description="Always 'inquiry' for this response type",
    )

    title: str = Field(description="Case title", max_length=200)

    current_turn: int = Field(
        ge=0,
        description=(
            "The MESSAGE clock: every persisted exchange advances it, asides "
            "included. It is what `Message.turn_number`, evidence "
            "`uploaded_at_turn` and the conversation anchors are keyed on, so "
            "keep using it to ADDRESS a turn — and prefer "
            "`investigation_turn` to DISPLAY one."
        ),
    )

    investigation_turn: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "How many of this case's turns so far were investigation work "
            "(#1329/#1387) — the same quantity `TurnResponse.investigation_turn` "
            "reports, carried on the case read so a header or a resolution "
            "summary can show it without having just submitted a turn. Excludes "
            "out-of-band turns (small talk, trivia, questions about FaultMaven "
            "itself), which are answered outside the investigation: an aside "
            "advances `current_turn` and leaves this alone. Null when the "
            "server predates the field."
        ),
    )

    created_at: datetime = Field(description="When case was created")

    updated_at: datetime = Field(description="Last update timestamp")

    uploaded_files_count: int = Field(ge=0, description="Total files uploaded")

    valid_next_states: List[SelectableNextState] = Field(
        default_factory=list,
        description=VALID_NEXT_STATES_DESCRIPTION,
    )

    disposition_eligibility: Optional[DispositionEligibility] = Field(
        default=None,
        description=(
            DISPOSITION_ELIGIBILITY_DESCRIPTION + DISPOSITION_ELIGIBILITY_DELTA
        ),
    )

    # ============================================================
    # Inquiry-Specific Fields (Nested)
    # ============================================================
    inquiry: InquiryResponseData = Field(description="Nested inquiry phase data")


class CaseUIResponse_Investigating(BaseModel):
    """
    UI response for INVESTIGATING phase.

    Focus: Active investigation, milestone progress, hypothesis testing.
    User has committed to investigation and agent is working through milestones.
    """

    case_id: str = Field(description="Case identifier")

    state: Literal[CaseState.INVESTIGATING] = Field(
        default=CaseState.INVESTIGATING,
        description="Always 'investigating' for this response type",
    )

    title: str = Field(description="Case title", max_length=200)

    current_turn: int = Field(
        ge=0,
        description=(
            "The MESSAGE clock: every persisted exchange advances it, asides "
            "included. It is what `Message.turn_number`, evidence "
            "`uploaded_at_turn` and the conversation anchors are keyed on, so "
            "keep using it to ADDRESS a turn — and prefer "
            "`investigation_turn` to DISPLAY one."
        ),
    )

    investigation_turn: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "How many of this case's turns so far were investigation work "
            "(#1329/#1387) — the same quantity `TurnResponse.investigation_turn` "
            "reports, carried on the case read so a header or a resolution "
            "summary can show it without having just submitted a turn. Excludes "
            "out-of-band turns (small talk, trivia, questions about FaultMaven "
            "itself), which are answered outside the investigation: an aside "
            "advances `current_turn` and leaves this alone. Null when the "
            "server predates the field."
        ),
    )

    created_at: datetime = Field(description="When case was created")

    updated_at: datetime = Field(description="Last update timestamp")

    uploaded_files_count: int = Field(default=0, description="Number of uploaded files")

    valid_next_states: List[SelectableNextState] = Field(
        default_factory=list,
        description=VALID_NEXT_STATES_DESCRIPTION,
    )

    disposition_eligibility: Optional[DispositionEligibility] = Field(
        default=None,
        description=(
            DISPOSITION_ELIGIBILITY_DESCRIPTION + DISPOSITION_ELIGIBILITY_DELTA
        ),
    )

    problem_statement: Optional[str] = Field(
        default=None,
        description="Confirmed problem statement carried over from INQUIRY (sourced from case.description).",
        max_length=1000,
    )

    # ============================================================
    # Investigation-Specific Fields
    # ============================================================
    working_conclusion: Optional[WorkingConclusionSummary] = Field(
        default=None, description="Agent's current understanding of the problem"
    )

    progress: InvestigationProgressSummary = Field(
        description="Milestone-based progress tracking"
    )

    active_hypotheses: List[HypothesisSummary] = Field(
        default_factory=list, description="Hypotheses currently being tested"
    )

    latest_evidence: List[EvidenceSummary] = Field(
        default_factory=list, description="Most recent evidence collected (last 5)"
    )

    next_actions: List[str] = Field(
        default_factory=list, description="Suggested next steps for investigation"
    )

    agent_status: str = Field(
        description="What agent is currently doing", max_length=500
    )

    # ============================================================
    # Additional Investigation Data (from BACKEND_REMAINING_WORK)
    # ============================================================
    # `investigation_strategy` removed. See InvestigationStrategyData
    # comment earlier in this file for the rationale.

    problem_verification: Optional[ProblemVerificationData] = Field(
        default=None,
        description="Problem verification details (urgency, severity, impact)",
    )

    progress_transparency: Optional[ProgressTransparencyInfo] = Field(
        default=None,
        description="Progress transparency state. Present when investigation "
        "has stalled and agent is surfacing milestone dependencies.",
    )


class CaseUIResponse_Resolved(BaseModel):
    """
    UI response for a RESOLVED or CLOSED case.

    Focus: Resolution summary, root cause, solution applied, verification.
    """

    case_id: str = Field(description="Case identifier")

    state: Literal[CaseState.RESOLVED, CaseState.CLOSED] = Field(
        description="The case's terminal state, 'resolved' or 'closed'. A closed "
        "case may carry an investigation",
    )

    title: str = Field(description="Case title", max_length=200)

    current_turn: int = Field(
        ge=0,
        description=(
            "The MESSAGE clock: every persisted exchange advances it, asides "
            "included. It is what `Message.turn_number`, evidence "
            "`uploaded_at_turn` and the conversation anchors are keyed on, so "
            "keep using it to ADDRESS a turn — and prefer "
            "`investigation_turn` to DISPLAY one."
        ),
    )

    investigation_turn: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "How many of this case's turns so far were investigation work "
            "(#1329/#1387) — the same quantity `TurnResponse.investigation_turn` "
            "reports, carried on the case read so a header or a resolution "
            "summary can show it without having just submitted a turn. Excludes "
            "out-of-band turns (small talk, trivia, questions about FaultMaven "
            "itself), which are answered outside the investigation: an aside "
            "advances `current_turn` and leaves this alone. Null when the "
            "server predates the field."
        ),
    )

    created_at: datetime = Field(description="When case was created")

    updated_at: datetime = Field(description="Last update timestamp")

    resolved_at: datetime = Field(
        description="The case's terminal time: a RESOLVED case's `resolved_at`, a "
        "CLOSED case's `closed_at`"
    )

    uploaded_files_count: int = Field(default=0, description="Number of uploaded files")

    valid_next_states: List[SelectableNextState] = Field(
        default_factory=list,
        description=VALID_NEXT_STATES_DESCRIPTION,
    )

    disposition_eligibility: Optional[DispositionEligibility] = Field(
        default=None,
        description=(
            DISPOSITION_ELIGIBILITY_DESCRIPTION + DISPOSITION_ELIGIBILITY_DELTA
        ),
    )

    problem_statement: Optional[str] = Field(
        default=None,
        description="The case's problem statement (`case.description`), null when "
        "empty. A case closed from INQUIRY confirmed no statement.",
        max_length=1000,
    )

    # ============================================================
    # Resolution-Specific Fields
    # ============================================================
    root_cause: RootCauseSummary = Field(
        description="The root cause the case concluded, if any"
    )

    solution_applied: SolutionSummary = Field(
        description="The last executed fix, as `SolutionSummary.description` " "states"
    )

    verification_status: SolutionVerificationData = Field(
        description="Whether the fix is confirmed, as `SolutionVerificationData` "
        "states"
    )

    resolution_summary: ResolutionSummary = Field(
        description="Overall resolution metrics and insights"
    )

    reports_available: List[ReportAvailability] = Field(
        default_factory=list,
        description="The case's summary report (resolution or closure), then its "
        "runbooks, drafted or published, where the deployment runs the conversion "
        "service",
    )

    problem_verification: Optional[ProblemVerificationData] = Field(
        default=None,
        description=(
            "Where the problem statement stood when the case ended, as on the "
            "INVESTIGATING response: a case closed as "
            f"`{ClosureReason.CLOSED_FALSE_ALARM}` "
            "carries `invalidated` with its `invalidation_finding`, and a "
            "statement a revision or an edit changed carries "
            "`original_problem_statement`. Null for a case closed from "
            "INQUIRY, which confirmed no statement."
        ),
    )


# ============================================================
# Union Type for Discriminated Response
# ============================================================

CaseUIResponse = Annotated[
    Union[
        CaseUIResponse_Inquiry, CaseUIResponse_Investigating, CaseUIResponse_Resolved
    ],
    Field(discriminator="state"),
]
"""
Phase-adaptive case response for UI.

The API returns different response schemas based on case state:
- INQUIRY → CaseUIResponse_Inquiry
- INVESTIGATING → CaseUIResponse_Investigating
- RESOLVED → CaseUIResponse_Resolved

This is discriminated by the 'status' field.
"""
