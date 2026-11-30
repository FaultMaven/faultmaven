"""Unit tests for case_ui_adapter.py (transform_case_for_ui).

Tests the phase-adaptive UI transformation layer:
- INQUIRY → CaseUIResponse_Inquiry
- INVESTIGATING → CaseUIResponse_Investigating
- RESOLVED → CaseUIResponse_Resolved
- CLOSED → CaseUIResponse_Resolved (with closure status)

Covers new fields: EvidenceSummary.collected_at_turn, EvidenceSummary.category,
uploaded_files_count on Investigating and Resolved responses.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from faultmaven.core.investigation.outcome import record_case_outcome
from faultmaven.models.api_models import CaseOutcomeView
from faultmaven.models.case_ui import (
    CaseUIResponse_Inquiry,
    CaseUIResponse_Investigating,
    CaseUIResponse_Resolved,
)
from faultmaven.modules.case.contracts import (
    CLOSURE_REASON_LABELS,
    AttemptOutcome,
    ClosureReason,
    InvestigationActionType,
    ProblemStatus,
    ResolutionReason,
    WritePoint,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.conclusion import (
    ConfidenceLevel,
    RootCauseConclusion,
)
from faultmaven.modules.case.domain.models.evidence import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)
from faultmaven.modules.case.domain.models.hypothesis import (
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.problem import (
    InquiryData,
    ProblemConfirmation,
)
from faultmaven.modules.case.domain.models.solution import (
    ProposedAction,
    Solution,
    SolutionType,
)
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)

# ============================================================
# Helpers
# ============================================================


def _make_case_id() -> str:
    return f"case_{uuid4().hex[:12]}"


def _make_inquiry_case(**overrides) -> Case:
    """Create a minimal INQUIRY case."""
    defaults = dict(
        case_id=_make_case_id(),
        user_id="test-user",
        enterprise_id="test-org",
        title="DNS resolution failing",
        description="",
    )
    defaults.update(overrides)
    return Case(**defaults)


def _make_investigating_case(**overrides) -> Case:
    """Create a valid INVESTIGATING case with required fields."""
    case = _make_inquiry_case(
        description="Production DNS failing",
        **{
            k: v
            for k, v in overrides.items()
            if k
            in {
                "case_id",
                "user_id",
                "enterprise_id",
                "title",
                "description",
            }
        },
    )
    case.inquiry.proposed_problem_statement = "DNS resolution failing on prod"
    case.inquiry.problem_statement_confirmed = True
    case.state = CaseState.INVESTIGATING

    # Apply remaining overrides
    for k, v in overrides.items():
        if k not in {"case_id", "user_id", "enterprise_id", "title", "description"}:
            setattr(case, k, v)

    return case


def _make_resolved_case(**overrides) -> Case:
    """Create a valid RESOLVED case.

    Uses object.__setattr__ to bypass Pydantic's bidirectional validators
    (resolved_at requires RESOLVED status; RESOLVED status requires resolved_at).
    """
    case = _make_investigating_case()
    # Set all terminal fields atomically to bypass cross-field validators
    now = datetime.now(timezone.utc)
    object.__setattr__(case, "resolved_at", now)
    object.__setattr__(case, "closed_at", now)
    # closure_reason is None for RESOLVED — sub-categorization would be
    # redundant with the status itself.
    object.__setattr__(case, "closure_reason", None)
    object.__setattr__(case, "state", CaseState.RESOLVED)
    for k, v in overrides.items():
        object.__setattr__(case, k, v)
    return case


def _make_closed_case(**overrides) -> Case:
    """Create a valid CLOSED case.

    Uses object.__setattr__ to bypass Pydantic's bidirectional validators.
    """
    case = _make_investigating_case()
    now = datetime.now(timezone.utc)
    object.__setattr__(case, "closed_at", now)
    object.__setattr__(case, "closure_reason", "closed_insufficient_evidence")
    object.__setattr__(case, "state", CaseState.CLOSED)
    for k, v in overrides.items():
        object.__setattr__(case, k, v)
    return case


def _make_evidence(
    turn: int = 1,
    category: EvidenceCategory = EvidenceCategory.SYMPTOM_EVIDENCE,
    source_type: EvidenceSourceType = EvidenceSourceType.LOGS,
    summary: str = "Connection timeout errors",
) -> Evidence:
    """Create an Evidence object."""
    return Evidence(
        evidence_id=f"ev_{uuid4().hex[:12]}",
        category=category,
        primary_purpose="symptom_verified",
        summary=summary,
        extract="2025-01-01 ERROR: timeout",
        source_type=source_type,
        source_file_id="file_aabb12345678",
        collected_by="test-user",
        collected_at_turn=turn,
    )


def _make_hypothesis(
    state: HypothesisState = HypothesisState.ACTIVE,
    likelihood: float = 0.7,
    statement: str = "DNS cache stale",
    turn: int = 2,
    refutation_reason: str | None = None,
    retirement_reason: str | None = None,
) -> Hypothesis:
    """Create a Hypothesis object.

    When ``state=REFUTED``, a refutation_reason is required by the domain
    invariant; callers should pass one or accept the default placeholder.
    """
    if state == HypothesisState.REFUTED and refutation_reason is None:
        refutation_reason = "test refutation reason"
    return Hypothesis(
        hypothesis_id=f"hyp_{uuid4().hex[:12]}",
        statement=statement,
        category=HypothesisCategory.CONFIG,
        state=state,
        likelihood=likelihood,
        generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
        rationale="DNS TTL expired",
        generated_at_turn=turn,
        refutation_reason=refutation_reason,
        retirement_reason=retirement_reason,
    )


def _make_uploaded_file(turn: int = 1, filename: str = "test.log") -> UploadedFile:
    """Create an UploadedFile object."""
    return UploadedFile(
        file_id=f"file_{uuid4().hex[:12]}",
        filename=filename,
        size_bytes=2048,
        uploaded_at_turn=turn,
        upload_source="file_upload",
    )


# ============================================================
# INQUIRY Phase Tests
# ============================================================


class TestTransformInquiry:
    """Tests for INQUIRY → CaseUIResponse_Inquiry."""

    def test_basic_inquiry(self):
        case = _make_inquiry_case()
        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Inquiry)
        assert result.state == CaseState.INQUIRY
        assert result.title == "DNS resolution failing"
        assert result.uploaded_files_count == 0

    def test_inquiry_with_uploaded_files(self):
        case = _make_inquiry_case()
        case.uploaded_files.append(_make_uploaded_file(turn=1, filename="auth.log"))
        case.uploaded_files.append(_make_uploaded_file(turn=2, filename="nginx.conf"))

        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Inquiry)
        assert result.uploaded_files_count == 2

    def test_inquiry_with_problem_confirmation(self):
        case = _make_inquiry_case()
        case.inquiry.proposed_problem_statement = "DNS failing"
        case.inquiry.problem_confirmation = ProblemConfirmation(
            problem_type="unavailability",
            severity_guess="high",
        )

        result = transform_case_for_ui(case)

        assert result.inquiry.proposed_problem_statement == "DNS failing"
        assert result.inquiry.problem_confirmation is not None
        assert result.inquiry.problem_confirmation["severity_guess"] == "high"

    def test_inquiry_null_inquiry_data(self):
        """Adapter handles None inquiry gracefully via defensive init."""
        case = _make_inquiry_case()
        # Bypass Pydantic validation to simulate corrupted state
        object.__setattr__(case, "inquiry", None)

        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Inquiry)
        assert result.inquiry is not None

    def test_inquiry_valid_next_states(self):
        case = _make_inquiry_case()
        result = transform_case_for_ui(case)

        assert isinstance(result.valid_next_states, list)
        assert len(result.valid_next_states) > 0


# ============================================================
# INVESTIGATING Phase Tests
# ============================================================


class TestTransformInvestigating:
    """Tests for INVESTIGATING → CaseUIResponse_Investigating."""

    def test_basic_investigating(self):
        case = _make_investigating_case()
        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Investigating)
        assert result.state == CaseState.INVESTIGATING
        assert result.title == "DNS resolution failing"

    def test_investigating_uploaded_files_count(self):
        """uploaded_files_count is populated from case.uploaded_files."""
        case = _make_investigating_case()
        case.uploaded_files.append(_make_uploaded_file(turn=1, filename="auth.log"))
        case.uploaded_files.append(_make_uploaded_file(turn=2, filename="syslog"))
        case.uploaded_files.append(_make_uploaded_file(turn=3, filename="metrics.csv"))

        result = transform_case_for_ui(case)

        assert result.uploaded_files_count == 3

    def test_investigating_zero_uploaded_files(self):
        """uploaded_files_count is 0 when no files uploaded."""
        case = _make_investigating_case()
        result = transform_case_for_ui(case)

        assert result.uploaded_files_count == 0

    def test_evidence_summary_has_collected_at_turn(self):
        """EvidenceSummary includes collected_at_turn from domain Evidence."""
        case = _make_investigating_case()
        case.evidence.append(_make_evidence(turn=3))
        case.evidence.append(_make_evidence(turn=5, summary="Config mismatch"))

        result = transform_case_for_ui(case)

        assert len(result.latest_evidence) == 2
        turns = {ev.collected_at_turn for ev in result.latest_evidence}
        assert turns == {3, 5}

    def test_evidence_summary_has_category(self):
        """EvidenceSummary includes category from domain Evidence."""
        case = _make_investigating_case()
        case.evidence.append(
            _make_evidence(turn=1, category=EvidenceCategory.SYMPTOM_EVIDENCE)
        )
        case.evidence.append(
            _make_evidence(
                turn=2,
                category=EvidenceCategory.CAUSAL_EVIDENCE,
                summary="Root cause found",
            )
        )

        result = transform_case_for_ui(case)

        categories = {ev.category for ev in result.latest_evidence}
        assert "symptom_evidence" in categories
        assert "causal_evidence" in categories

    def test_evidence_summary_category_is_string(self):
        """Category is serialized as string, not enum."""
        case = _make_investigating_case()
        case.evidence.append(_make_evidence(turn=1))

        result = transform_case_for_ui(case)

        assert isinstance(result.latest_evidence[0].category, str)

    def test_evidence_summary_type_field(self):
        """Evidence type is populated from source_type."""
        case = _make_investigating_case()
        case.evidence.append(
            _make_evidence(turn=1, source_type=EvidenceSourceType.METRICS)
        )

        result = transform_case_for_ui(case)

        assert result.latest_evidence[0].type == "metrics"

    def test_evidence_sorted_by_recency_limited_to_5(self):
        """Latest evidence returns most recent 5 items."""
        case = _make_investigating_case()
        for i in range(8):
            case.evidence.append(_make_evidence(turn=i + 1, summary=f"Evidence {i}"))

        result = transform_case_for_ui(case)

        assert len(result.latest_evidence) == 5
        # Should be sorted by collected_at descending (most recent first)
        turns = [ev.collected_at_turn for ev in result.latest_evidence]
        assert turns == sorted(turns, reverse=True)

    def test_hypothesis_summaries(self):
        case = _make_investigating_case()
        h1 = _make_hypothesis(state=HypothesisState.ACTIVE, likelihood=0.8)
        h2 = _make_hypothesis(
            state=HypothesisState.REFUTED,
            likelihood=0.3,
            statement="Network partition",
            refutation_reason="packet capture shows consistent connectivity",
        )
        case.hypotheses[h1.hypothesis_id] = h1
        case.hypotheses[h2.hypothesis_id] = h2

        result = transform_case_for_ui(case)

        assert len(result.active_hypotheses) == 2
        # Sorted by likelihood descending
        assert (
            result.active_hypotheses[0].likelihood
            >= result.active_hypotheses[1].likelihood
        )

    def test_retirement_reason_reaches_the_api_seam(self):
        """A RETIRED hypothesis and a REFUTED one are different outcomes, and
        the Hypotheses tab could not tell them apart: ``refutation_reason`` was
        carried and ``retirement_reason`` was not. In the corpus the engine
        discarding a hypothesis it never grounded is the LARGER cause of
        hypothesis death (40 retired against 8 refuted in the corpus), so the
        missing half was the more common one (#1142)."""
        case = _make_investigating_case()
        retired = _make_hypothesis(
            state=HypothesisState.RETIRED,
            likelihood=0.2,
            statement="Disk pressure",
            retirement_reason=(
                "Anti-anchoring: retired a hypothesis that was never linked to evidence"
            ),
        )
        refuted = _make_hypothesis(
            state=HypothesisState.REFUTED,
            likelihood=0.3,
            statement="Network partition",
            refutation_reason="packet capture shows consistent connectivity",
        )
        case.hypotheses[retired.hypothesis_id] = retired
        case.hypotheses[refuted.hypothesis_id] = refuted

        by_id = {
            h.hypothesis_id: h for h in transform_case_for_ui(case).active_hypotheses
        }

        assert by_id[retired.hypothesis_id].retirement_reason == (
            "Anti-anchoring: retired a hypothesis that was never linked to evidence"
        )
        assert by_id[retired.hypothesis_id].refutation_reason is None
        # The sibling field must stay pinned to its own outcome, or the tab
        # gains a column that is populated on every terminal hypothesis and
        # distinguishes nothing.
        assert by_id[refuted.hypothesis_id].retirement_reason is None

    def test_working_conclusion_from_best_hypothesis(self):
        case = _make_investigating_case()
        h1 = _make_hypothesis(likelihood=0.6, statement="DNS cache stale")
        h2 = _make_hypothesis(likelihood=0.9, statement="Upstream config drift")
        case.hypotheses[h1.hypothesis_id] = h1
        case.hypotheses[h2.hypothesis_id] = h2

        result = transform_case_for_ui(case)

        assert result.working_conclusion is not None
        assert result.working_conclusion.summary == "Upstream config drift"
        assert result.working_conclusion.confidence == 0.9

    def test_no_working_conclusion_without_hypotheses(self):
        case = _make_investigating_case()
        result = transform_case_for_ui(case)

        assert result.working_conclusion is None

    def test_progress_summary(self):
        case = _make_investigating_case()
        case.progress.problem_status = ProblemStatus.VERIFIED
        # The adapter reads the record a saved case carries (#2615 S4a).
        record_case_outcome(case, at=WritePoint.CYCLE)

        result = transform_case_for_ui(case)

        assert "symptom_verified" in result.progress.completed_indicators
        assert result.progress.total_evidence == 0

    def test_progress_total_evidence_count(self):
        case = _make_investigating_case()
        case.evidence.append(_make_evidence(turn=1))
        case.evidence.append(_make_evidence(turn=2))

        result = transform_case_for_ui(case)

        assert result.progress.total_evidence == 2

    def test_progress_transparency_when_stalled(self):
        from datetime import datetime, timezone

        from faultmaven.modules.case.domain.models.progress import VerificationStatus
        from faultmaven.modules.case.domain.models.turn import TurnOutcome, TurnProgress

        case = _make_investigating_case()
        # Phase 3: the persisted verification status is surfaced alongside the
        # stalled-milestone info so the frontend can show the honest partial.
        case.progress.verification_status = VerificationStatus.INSUFFICIENT_EVIDENCE
        # Add 5+ investigative turns without milestones to trigger transparency
        case.turn_history = [
            TurnProgress(
                turn_number=i,
                timestamp=datetime.now(timezone.utc),
                milestones_completed=[],
                evidence_added=[f"ev_{i}"] if i % 2 == 0 else [],
                hypotheses_generated=[],
                hypotheses_validated=[],
                solutions_proposed=[],
                progress_made=False,
                outcome=(
                    TurnOutcome.DATA_PROVIDED
                    if i % 2 == 0
                    else TurnOutcome.DATA_REQUESTED
                ),
                user_message_summary="test",
                agent_response_summary="test",
            )
            for i in range(6)
        ]

        result = transform_case_for_ui(case)

        assert result.progress_transparency is not None
        assert result.progress_transparency.active is True
        assert result.progress_transparency.pending_milestone is not None
        assert (
            result.progress_transparency.verification_status == "insufficient_evidence"
        )

    def test_progress_transparency_carries_cause_assurance(self):
        from datetime import datetime, timezone

        from faultmaven.modules.case.domain.models.progress import CauseAssuranceGrade
        from faultmaven.modules.case.domain.models.turn import TurnOutcome, TurnProgress

        case = _make_investigating_case()
        # The persisted assurance grade rides the same surfacing object so the
        # dashboard can label a lower-assurance (unconfirmed) conclusion.
        case.progress.cause_assurance = CauseAssuranceGrade.MECHANISTIC
        case.turn_history = [
            TurnProgress(
                turn_number=i,
                timestamp=datetime.now(timezone.utc),
                milestones_completed=[],
                evidence_added=[f"ev_{i}"] if i % 2 == 0 else [],
                hypotheses_generated=[],
                hypotheses_validated=[],
                solutions_proposed=[],
                progress_made=False,
                outcome=(
                    TurnOutcome.DATA_PROVIDED
                    if i % 2 == 0
                    else TurnOutcome.DATA_REQUESTED
                ),
                user_message_summary="test",
                agent_response_summary="test",
            )
            for i in range(6)
        ]

        result = transform_case_for_ui(case)

        assert result.progress_transparency is not None
        assert result.progress_transparency.cause_assurance == "mechanistic"

    def test_progress_transparency_advances_past_identified_cause(self):
        """#675 regression on the user-facing path: once cause_state=IDENTIFIED,
        the surfaced pending milestone advances to solution_proposed — not stuck
        on root_cause_identified. The old getattr(progress, milestone_name)
        returned False for the INV-35-removed boolean and reported it perpetually
        pending in the CaseUIResponse."""
        from datetime import datetime, timezone

        from faultmaven.modules.case.domain.models.progress import (
            CauseState,
            InvestigationProgress,
        )
        from faultmaven.modules.case.domain.models.turn import TurnOutcome, TurnProgress

        case = _make_investigating_case()
        # symptom verified AND cause identified (engine-derived); only
        # solution_proposed remains in DIAGNOSIS.
        case.progress = InvestigationProgress(
            problem_status=ProblemStatus.VERIFIED,
            cause_state=CauseState.IDENTIFIED,
            root_cause_likelihood=0.7,
            root_cause_method="hypothesis_validation",
        )
        case.turn_history = [
            TurnProgress(
                turn_number=i,
                timestamp=datetime.now(timezone.utc),
                milestones_completed=[],
                evidence_added=[f"ev_{i}"] if i % 2 == 0 else [],
                hypotheses_generated=[],
                hypotheses_validated=[],
                solutions_proposed=[],
                progress_made=False,
                outcome=(
                    TurnOutcome.DATA_PROVIDED
                    if i % 2 == 0
                    else TurnOutcome.DATA_REQUESTED
                ),
                user_message_summary="test",
                agent_response_summary="test",
            )
            for i in range(6)
        ]
        # The adapter reads the record a saved case carries (#2615 S4a).
        record_case_outcome(case, at=WritePoint.CYCLE)

        result = transform_case_for_ui(case)

        assert result.progress_transparency is not None
        assert result.progress_transparency.pending_milestone == "solution_proposed"


# ============================================================
# RESOLVED Phase Tests
# ============================================================


class TestTransformResolved:
    """Tests for RESOLVED → CaseUIResponse_Resolved."""

    def test_basic_resolved(self):
        case = _make_resolved_case()
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="DNS config drift",
            confidence_level=ConfidenceLevel.CONFIDENT,
            likelihood=0.85,
            mechanism="Upstream DNS changed TTL",
        )

        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Resolved)
        assert result.state == CaseState.RESOLVED
        assert result.root_cause.description == "DNS config drift"

    def test_resolved_uploaded_files_count(self):
        """uploaded_files_count is populated on resolved response."""
        case = _make_resolved_case()
        case.uploaded_files.append(_make_uploaded_file(turn=1))
        case.uploaded_files.append(_make_uploaded_file(turn=3))

        result = transform_case_for_ui(case)

        assert result.uploaded_files_count == 2

    def test_resolved_zero_uploaded_files(self):
        case = _make_resolved_case()
        result = transform_case_for_ui(case)

        assert result.uploaded_files_count == 0

    def test_a_solution_stamped_applied_is_not_what_ran(self):
        """#3140 S4c-3 (ruling Q2): ``Solution.applied_at`` is never written
        in production, so it no longer names the fix; what ran is the
        record's."""
        case = _make_resolved_case()
        case.solutions.append(
            Solution(
                solution_id=f"sol_{uuid4().hex[:12]}",
                solution_type=SolutionType.CONFIG_CHANGE,
                title="Fix DNS config",
                immediate_action="Reverted upstream DNS TTL",
                applied_at=datetime.now(timezone.utc),
            )
        )
        record_case_outcome(case, at=WritePoint.RESOLVED)

        result = transform_case_for_ui(case)

        assert result.solution_applied.description == _NO_FIX

    def test_resolved_duration_calculation(self):
        case = _make_resolved_case()
        resolved_at = case.created_at + timedelta(hours=2, minutes=15)
        object.__setattr__(case, "resolved_at", resolved_at)
        # closed_at must be >= resolved_at
        object.__setattr__(case, "closed_at", resolved_at)

        result = transform_case_for_ui(case)

        assert result.resolution_summary.total_duration_minutes == 135  # 2h15m

    def test_a_hypothesis_set_aside_untested_is_not_counted_as_tested(self):
        """Retired with no evidence and no chain: considered, never tested —
        the rows migration 007 retired from the old queue among them."""
        case = _make_resolved_case()
        tested = _make_hypothesis(state=HypothesisState.REFUTED)
        worked = _make_hypothesis(state=HypothesisState.ACTIVE)
        set_aside = _make_hypothesis(
            state=HypothesisState.RETIRED,
            retirement_reason="Proposed before the problem was verified, and never pursued.",
        )
        case.hypotheses = {h.hypothesis_id: h for h in (tested, worked, set_aside)}

        result = transform_case_for_ui(case)

        assert result.resolution_summary.hypotheses_tested == 2

    def test_resolved_reports_available(self):
        case = _make_resolved_case()

        result = transform_case_for_ui(case)

        assert len(result.reports_available) > 0
        report_types = [r.report_type for r in result.reports_available]
        assert "resolution_summary" in report_types

    def test_resolved_root_cause_from_validated_hypothesis(self):
        case = _make_resolved_case()
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="Config drift",
            confidence_level=ConfidenceLevel.VERIFIED,
            likelihood=0.95,
            mechanism="TTL changed",
        )
        hyp = _make_hypothesis(state=HypothesisState.VALIDATED, likelihood=0.95)
        case.hypotheses[hyp.hypothesis_id] = hyp

        result = transform_case_for_ui(case)

        assert result.root_cause.root_cause_id == hyp.hypothesis_id
        assert result.root_cause.category == "config"

    def test_resolved_root_cause_category_from_rcc_named_hypothesis(self):
        # #695 Defect A item 2: after removing the flat-VALIDATED remnant, a
        # conclusion that NAMED its cause (validated_hypothesis_id) must still
        # label the UI category even when no hypothesis is in the VALIDATED state
        # (e.g. a MECHANISTIC grade) — the RCC-named fallback, not silently None.
        case = _make_resolved_case()
        hyp = _make_hypothesis(state=HypothesisState.ACTIVE, likelihood=0.8)
        case.hypotheses[hyp.hypothesis_id] = hyp
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="Config drift",
            confidence_level=ConfidenceLevel.VERIFIED,
            likelihood=0.95,
            mechanism="TTL changed",
            validated_hypothesis_id=hyp.hypothesis_id,
        )

        result = transform_case_for_ui(case)

        assert result.root_cause.root_cause_id == hyp.hypothesis_id
        assert result.root_cause.category == "config"


# ============================================================
# CLOSED Phase Tests
# ============================================================


class TestTransformClosed:
    """Tests for CLOSED → CaseUIResponse_Resolved (with CLOSED status)."""

    def test_closed_returns_resolved_format(self):
        case = _make_closed_case()

        result = transform_case_for_ui(case)

        assert isinstance(result, CaseUIResponse_Resolved)
        assert result.state == CaseState.CLOSED

    def test_closed_uploaded_files_count(self):
        case = _make_closed_case()
        case.uploaded_files.append(_make_uploaded_file(turn=1))

        result = transform_case_for_ui(case)

        assert result.uploaded_files_count == 1


# ============================================================
# The terminal view reads the record (#3140 S4c-3)
# ============================================================

_CONFIRMED_BY = "Evidence recorded in the case"
_NO_RECORD = "The case's outcome was not recorded."
_NO_FIX = "No fix was recorded as executed."


def _recorded(case: Case, *, rows=(), **record) -> Case:
    """``case`` with its record folded at its terminal write, then given
    ``rows`` as ``resolution.confirmed_row_ids`` and ``record``'s fields."""
    at = WritePoint.RESOLVED if case.state == CaseState.RESOLVED else WritePoint.CLOSED
    assert record_case_outcome(case, at=at)
    outcome = case.progress.outcome
    resolution = outcome.resolution.model_copy(
        update={
            "reason": ResolutionReason.DOCUMENTATION_GAPS,
            "confirmed_row_ids": list(rows),
        }
    )
    case.progress.outcome = outcome.model_copy(
        update={"resolution": resolution, **record}
    )
    return case


def _verification(case: Case) -> tuple:
    status = transform_case_for_ui(case).verification_status
    return status.verified, status.verification_method, status.details


def _statement(case: Case) -> str:
    return CaseOutcomeView.from_case(case).closure.statement


def _description(case: Case) -> str:
    return transform_case_for_ui(case).solution_applied.description


_MIT = InvestigationActionType.MITIGATION


def _action(
    case: Case,
    description: str,
    turn,
    kind=InvestigationActionType.SOLUTION,
    *,
    state: str = "accepted",
    **fields,
) -> ProposedAction:
    """An action of ``case``, proposed in turn 1, accepted in ``turn``."""
    return ProposedAction(
        case_id=case.case_id,
        action_type=kind,
        description=description,
        proposed_in_turn=1,
        state=state,
        accepted_in_turn=turn,
        **fields,
    )


class TestTerminalViewReadsTheRecord:
    """The ruled rows (#3140 S4c-3, ruling Q1-Q3). On ``main`` every terminal
    case read verified, by "Post-resolution monitoring"."""

    def test_resolved_with_stamp_rows_is_verified_whatever_the_reason(self):
        """The predicate is the final ``confirmed_row_ids``, not the re-derived
        ``resolution.reason`` (most RESOLVED records read documentation_gaps)."""
        case = _recorded(_make_resolved_case(), rows=["ev_fixed"])

        assert _verification(case) == (
            True,
            _CONFIRMED_BY,
            "The fix was confirmed to work.",
        )

    def test_resolved_with_no_confirmed_rows_is_not_recorded(self):
        case = _recorded(_make_resolved_case())

        assert _verification(case) == (
            False,
            "Not recorded",
            "The case's record holds no confirmation of the fix.",
        )

    def test_a_declined_resolution_with_its_confirmation_is_verified(self):
        case = _recorded(
            _make_closed_case(closure_reason=ClosureReason.RESOLUTION_DECLINED),
            rows=["ev_fixed"],
        )

        assert _verification(case) == (True, _CONFIRMED_BY, _statement(case))
        assert _statement(case) == (
            "Case closed — the fix was confirmed to work; the case was not "
            "marked resolved."
        )

    def test_a_declined_resolution_with_no_rows_is_not_verified(self):
        case = _recorded(
            _make_closed_case(closure_reason=ClosureReason.RESOLUTION_DECLINED)
        )

        assert _verification(case) == (False, "Not verified", _statement(case))

    @pytest.mark.parametrize(
        "reason",
        [r for r in ClosureReason if r != ClosureReason.RESOLUTION_DECLINED],
    )
    def test_any_other_close_is_not_verified(self, reason):
        """Confirmed rows or not: the field states the solution, and only a
        declined resolution held one."""
        case = _recorded(_make_closed_case(closure_reason=reason), rows=["ev_x"])

        assert _verification(case) == (False, "Not verified", _statement(case))

    def test_below_shape_7_the_details_are_the_closure_label(self):
        reason = ClosureReason.CLOSED_FALSE_ALARM
        case = _recorded(_make_closed_case(closure_reason=reason), shape=6)

        assert _verification(case) == (
            False,
            "Not verified",
            CLOSURE_REASON_LABELS[reason],
        )

    @pytest.mark.parametrize("make", [_make_resolved_case, _make_closed_case])
    def test_no_record_is_not_recorded(self, make):
        case = make()
        assert case.progress.outcome is None

        assert _verification(case) == (False, "Not recorded", _NO_RECORD)
        assert transform_case_for_ui(case).solution_applied.description == _NO_FIX

    @pytest.mark.parametrize("make", [_make_resolved_case, _make_closed_case])
    def test_a_record_folded_under_an_open_state_is_no_record(self, make):
        case = _recorded(
            make(), rows=["ev_fixed"], folded_under=CaseState.INVESTIGATING
        )

        assert _verification(case) == (False, "Not recorded", _NO_RECORD)

    def test_the_description_is_the_last_executed_fix(self):
        """Amended ruling Q2: the report's order (acceptance turn); a pending
        proposal never ran."""
        case = _make_resolved_case()
        later = _action(case, "Pinned the resolver TTL", 4)
        earlier = _action(case, "Reverted upstream DNS TTL", 2)
        pending = _action(case, "Restart the pods", None, state="pending")
        case.proposed_actions = [later, earlier, pending]
        _recorded(case)
        assert {t.action_id for t in case.progress.outcome.attempts} == {
            earlier.action_id,
            later.action_id,
        }

        assert _description(case) == "Pinned the resolver TTL"

    @pytest.mark.parametrize("mitigated_in", [4, None], ids=["turn-4", "undated"])
    def test_a_later_mitigation_is_not_the_fix(self, mitigated_in):
        case = _make_resolved_case()
        case.proposed_actions = [
            _action(case, "Reverted upstream DNS TTL", 3),
            _action(case, "Failed over to the backup resolver", mitigated_in, _MIT),
        ]
        _recorded(case)

        assert _description(case) == "Reverted upstream DNS TTL"

    def test_a_window_0_fix_beside_a_mitigation_is_no_executed_fix(self):
        """A fix made outside the case has no action, so no text to publish."""
        case = _make_resolved_case()
        case.proposed_actions = [
            _action(case, "Failed over to the backup resolver", 2, _MIT)
        ]
        _recorded(case, rows=["ev_fixed"], attempts=[AttemptOutcome()])

        assert _description(case) == _NO_FIX

    def test_a_close_on_a_mitigation_alone_has_no_executed_fix(self):
        case = _make_closed_case(closure_reason=ClosureReason.MITIGATION_SUFFICIENT)
        case.proposed_actions = [
            _action(case, "Failed over to the backup resolver", 2, _MIT)
        ]
        _recorded(case)
        assert case.progress.outcome.attempts == []

        assert _description(case) == _NO_FIX

    def test_the_description_is_the_reports_last_applied_fix(self):
        """One order rule: the adapter names the report's last applied fix
        that the attempts hold, through a turn tie (broken by action id) and
        an undated mitigation, which sorts last and is not a fix."""
        case = _make_resolved_case()
        case.proposed_actions = [
            _action(case, "Pinned the resolver TTL", 3, action_id="act_b"),
            _action(case, "Reverted upstream DNS TTL", 3, action_id="act_a"),
            _action(case, "Failed over to the backup resolver", None, _MIT),
        ]
        _recorded(case)
        record = ReportGenerationService._terminal_record(case)
        tried = {t.action_id for t in record.attempts}
        applied = ReportGenerationService._fix_entries(case, record).applied
        fixes = [a for a, _sol in applied if a.action_id in tried]

        assert fixes[-1].action_id == "act_b"
        assert _description(case) == fixes[-1].description

    def test_with_no_conclusion_no_root_cause_was_recorded(self):
        case = _make_resolved_case()
        hyp = _make_hypothesis(state=HypothesisState.VALIDATED, likelihood=0.95)
        case.hypotheses[hyp.hypothesis_id] = hyp

        root_cause = transform_case_for_ui(case).root_cause

        assert root_cause.description == "No root cause was recorded."
        assert (root_cause.root_cause_id, root_cause.category) == ("unknown", "other")


# ============================================================
# Serialization / JSON Output Tests
# ============================================================


class TestSerialization:
    """Tests that new fields appear in serialized JSON output."""

    def test_evidence_summary_json_has_new_fields(self):
        """Serialized evidence includes collected_at_turn and category."""
        case = _make_investigating_case()
        case.evidence.append(
            _make_evidence(
                turn=4,
                category=EvidenceCategory.CAUSAL_EVIDENCE,
                source_type=EvidenceSourceType.CONFIGURATION,
            )
        )

        result = transform_case_for_ui(case)
        json_data = result.model_dump()

        ev = json_data["latest_evidence"][0]
        assert "collected_at_turn" in ev
        assert ev["collected_at_turn"] == 4
        assert "category" in ev
        assert ev["category"] == "causal_evidence"

    def test_investigating_json_has_uploaded_files_count(self):
        """Serialized investigating response includes uploaded_files_count."""
        case = _make_investigating_case()
        case.uploaded_files.append(_make_uploaded_file())

        result = transform_case_for_ui(case)
        json_data = result.model_dump()

        assert "uploaded_files_count" in json_data
        assert json_data["uploaded_files_count"] == 1

    def test_resolved_json_has_uploaded_files_count(self):
        """Serialized resolved response includes uploaded_files_count."""
        case = _make_resolved_case()
        case.uploaded_files.append(_make_uploaded_file())
        case.uploaded_files.append(_make_uploaded_file(filename="metrics.csv"))

        result = transform_case_for_ui(case)
        json_data = result.model_dump()

        assert "uploaded_files_count" in json_data
        assert json_data["uploaded_files_count"] == 2

    def test_evidence_summary_defaults(self):
        """EvidenceSummary fields have sensible defaults for backward compat."""
        from faultmaven.models.case_ui import EvidenceSummary

        ev = EvidenceSummary(
            evidence_id="ev_test",
            type="log_file",
            summary="Test",
            timestamp=datetime.now(timezone.utc),
            relevance_score=0.5,
        )

        assert ev.collected_at_turn == 0
        assert ev.category == "OTHER"


# ============================================================
# ProblemVerificationData reads the case's own record (#1877)
# ============================================================


def _with_record(case: Case, **fields) -> Case:
    from faultmaven.modules.case.domain.models.problem import ProblemVerification

    case.problem_verification = ProblemVerification(
        symptom_statement="Production DNS failing", **fields
    )
    return case


@pytest.mark.unit
class TestProblemVerificationReadsTheRecord:
    def test_values_are_the_records_lowercased(self):
        from faultmaven.modules.case.domain.models.problem import (
            TemporalState,
            UrgencyLevel,
        )

        case = _with_record(
            _make_investigating_case(),
            severity="HIGH",
            urgency_level=UrgencyLevel.CRITICAL,
            temporal_state=TemporalState.ONGOING,
        )
        pv = transform_case_for_ui(case).problem_verification
        assert pv.severity == "high"
        assert pv.urgency_level == "critical"
        assert pv.temporal_state == "ongoing"

    def test_an_unassessed_record_sends_null_not_a_default(self):
        case = _with_record(_make_investigating_case())
        pv = transform_case_for_ui(case).problem_verification
        assert pv.severity is None
        assert pv.urgency_level is None
        assert pv.temporal_state is None

    def test_a_case_with_no_record_sends_null_everywhere(self):
        case = _make_investigating_case()
        case.problem_verification = None
        case.inquiry.problem_confirmation = ProblemConfirmation(
            problem_type="unavailability", severity_guess="high"
        )
        pv = transform_case_for_ui(case).problem_verification
        assert pv.severity is None
        assert pv.urgency_level is None
        assert pv.temporal_state is None
        assert pv.original_problem_statement is None

    def test_the_inquiry_guess_is_not_read_around_the_record(self):
        case = _with_record(_make_investigating_case())
        case.inquiry.problem_confirmation = ProblemConfirmation(
            problem_type="unavailability", severity_guess="high"
        )
        assert transform_case_for_ui(case).problem_verification.severity is None

    def test_temporal_state_is_the_records_not_inferred_from_evidence(self):
        from faultmaven.modules.case.domain.models.problem import TemporalState

        case = _with_record(
            _make_investigating_case(), temporal_state=TemporalState.HISTORICAL
        )
        case.evidence.append(_make_evidence(turn=1))
        case.evidence.append(_make_evidence(turn=2))
        pv = transform_case_for_ui(case).problem_verification
        assert pv.temporal_state == "historical"

    def test_evidence_alone_does_not_produce_a_temporal_state(self):
        case = _with_record(_make_investigating_case())
        case.evidence.append(_make_evidence(turn=1))
        assert transform_case_for_ui(case).problem_verification.temporal_state is None

    def test_the_description_is_never_mined_for_scope(self):
        case = _with_record(_make_investigating_case())
        case.description = "install rapid call for all users"
        dumped = transform_case_for_ui(case).model_dump(mode="json")
        pv = dumped["problem_verification"]
        assert "impact" not in pv
        assert "user_impact" not in pv
        assert set(pv) == {
            "urgency_level",
            "severity",
            "temporal_state",
            "problem_status",
            "original_problem_statement",
            "pending_revision",
            "invalidation_finding",
        }

    @pytest.mark.parametrize("make", [_make_resolved_case, _make_closed_case])
    def test_terminal_cases_keep_the_statement_fields_and_invent_nothing(self, make):
        from faultmaven.modules.case.domain.models.problem import (
            ProblemInvalidation,
        )

        case = _with_record(make())
        case.problem_verification.invalidation = ProblemInvalidation(
            rationale="the alert misfired"
        )
        case.progress.problem_status = ProblemStatus.INVALIDATED
        pv = transform_case_for_ui(case).problem_verification
        assert pv.problem_status == ProblemStatus.INVALIDATED
        assert pv.invalidation_finding == "the alert misfired"
        assert pv.severity is None
        assert pv.urgency_level is None
        assert pv.temporal_state is None


@pytest.mark.unit
def test_a_resolved_root_cause_summary_carries_no_made_up_severity():
    """The adapter sent the literal "medium" for every resolved case; no
    source records a cause's severity, so the field is gone (#1877)."""
    case = _make_resolved_case()
    case.problem_verification = None
    result = transform_case_for_ui(case)
    assert "severity" not in result.model_dump(mode="json")["root_cause"]
