"""Phase-adaptive case response adapter for UI optimization.

This module transforms internal Case domain models into UI-optimized responses
based on case status (INQUIRY, INVESTIGATING, RESOLVED).

Purpose:
- Eliminate multiple API calls to assemble UI state
- Return only relevant fields for each investigation phase
- Provide computed metrics (progress percentages, duration, etc.)
- Extract phase-specific data from case state

Architecture:
- Pure transformer (no external dependencies beyond models)
- Stateless functions
- Zero business logic (just data transformation)
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

# Import from contracts.py per Principle 2 (Vertical Modules with Contracts)
from faultmaven.models.api_models import (
    CaseOutcomeView,
    ProgressTransparencyInfo,
    published_milestones,
)
from faultmaven.models.case_ui import (
    CaseUIResponse,
    CaseUIResponse_Inquiry,
    CaseUIResponse_Investigating,
    CaseUIResponse_Resolved,
    EvidenceSummary,
    HypothesisSummary,
    InquiryQuestion,
    InquiryRequestSummary,
    InquiryResponseData,
    InvestigationProgressSummary,
    ProblemVerificationData,
    ReportAvailability,
    ResolutionSummary,
    RootCauseSummary,
    SolutionSummary,
    SolutionVerificationData,
    WorkingConclusionSummary,
)
from faultmaven.modules.case.contracts import (
    NON_INVESTIGATIVE_OUTCOMES,
    Case,
    CaseOutcome,
    CaseState,
    ClosureReason,
    HypothesisState,
    InquiryData,
    UrgencyLevel,
    executed_actions,
    in_acceptance_order,
)
from faultmaven.modules.case.domain.services.case_action_manager import (
    CaseActionManager,
)


def transform_case_for_ui(case: Case) -> CaseUIResponse:
    """Transform Case model into phase-adaptive UI response.

    Args:
        case: Internal Case domain model

    Returns:
        Phase-specific UI response (Inquiry, Investigating, or Resolved, which
        serves RESOLVED and CLOSED cases)

    Raises:
        ValueError: If case state is none of INQUIRY, INVESTIGATING, RESOLVED
            or CLOSED
    """
    if case.state == CaseState.INQUIRY:
        return _transform_inquiry(case)
    elif case.state == CaseState.INVESTIGATING:
        return _transform_investigating(case)
    elif case.state == CaseState.RESOLVED:
        return _transform_resolved(case)
    elif case.state == CaseState.CLOSED:
        # CLOSED cases: return RESOLVED format with closure details
        return _transform_resolved(case)
    else:
        raise ValueError(f"Unsupported case status for UI transformation: {case.state}")


# ============================================================
# Helper Functions for Data Extraction
# ============================================================


def _extract_problem_verification(case: Case) -> Optional[ProblemVerificationData]:
    """Read problem verification from the case's own record.

    Every value comes from ``case.problem_verification``; where the record
    holds none the response carries null, never a default or an inference.
    """

    pv = case.problem_verification
    original = pv.original_statement(case.description or "") if pv else None
    urgency_level = (
        pv.urgency_level.value
        if pv and pv.urgency_level != UrgencyLevel.UNKNOWN
        else None
    )
    offer = case.offer_record.open
    revision = offer.revision if offer is not None else None
    return ProblemVerificationData(
        urgency_level=urgency_level,
        severity=pv.severity.lower() if pv and pv.severity else None,
        temporal_state=pv.temporal_state.value if pv and pv.temporal_state else None,
        problem_status=case.progress.problem_status if case.progress else None,
        original_problem_statement=original,
        pending_revision=revision.text if revision is not None else None,
        invalidation_finding=(
            pv.invalidation.rationale if pv and pv.invalidation else None
        ),
    )


# ============================================================
# Progress Transparency
# ============================================================

# Milestone dependency descriptions (static map, mirrors progress_monitor.py)
_MILESTONE_DESCRIPTIONS = {
    "symptom_verified": "Verify the reported symptoms with evidence",
    "root_cause_identified": "Validate a hypothesis with supporting causal evidence",
    "solution_proposed": "Propose a concrete fix based on identified root cause",
    "mitigation_verified": (
        "The problem observed relieved after the temporary fix, or the user "
        "declares it stable"
    ),
    "solution_verified": "Verify that the permanent fix resolved the issue",
}

# Threshold for transparent mode (must match ProgressMonitor default)
_TRANSPARENCY_THRESHOLD = 5


def _compute_progress_transparency(
    case: Case, shown: List[str]
) -> Optional[ProgressTransparencyInfo]:
    """Compute progress transparency state from case turn history.
    ``shown``: the milestones the read publishes (``published_milestones``),
    read once by the caller.

    Pure computation — no external dependencies. Mirrors the logic in
    ProgressMonitor but simplified for the UI adapter context (no repair
    pattern detection, just transparency state).
    """
    if not case.progress:
        return None

    # Count investigative turns since last milestone. SKIPPED is a synthetic
    # recovery placeholder, not real work — never count it (mirrors
    # ProgressMonitor._count_investigative_turns_since_milestone).
    investigative_count = 0
    for turn in reversed(case.turn_history):
        if turn.milestones_completed:
            break
        is_investigative = not turn.is_skipped and (
            bool(turn.evidence_added)
            or (turn.outcome and turn.outcome.value not in NON_INVESTIGATIVE_OUTCOMES)
        )
        if is_investigative:
            investigative_count += 1

    if investigative_count < _TRANSPARENCY_THRESHOLD:
        return None

    # Find pending milestone for current stage
    stage = case.current_stage
    stage_name = stage.value.upper() if stage else "DIAGNOSIS"

    # Map stages to their milestone sequences
    stage_milestones = {
        "DIAGNOSIS": [
            "symptom_verified",
            "root_cause_identified",
            "solution_proposed",
        ],
        "MITIGATION": ["mitigation_verified"],
        "TREATMENT": ["solution_verified"],
    }

    verification_status = (
        case.progress.verification_status.value
        if case.progress.verification_status
        else None
    )
    cause_assurance = (
        case.progress.cause_assurance.value if case.progress.cause_assurance else None
    )

    # Completion is the milestones the case read publishes, the record's
    # ``milestones_shown`` (#2615 S4a), NOT ``getattr(progress, milestone_name)``
    # (#675): INV-35 removed the ``root_cause_identified`` boolean and
    # ``mitigation_verified`` lives on the mitigation record, so a plain getattr
    # would stick the pending milestone on root_cause_identified forever.
    completed = set(shown)
    milestones = stage_milestones.get(stage_name, [])
    for milestone_name in milestones:
        if milestone_name not in completed:
            return ProgressTransparencyInfo(
                active=True,
                pending_milestone=milestone_name,
                milestone_description=_MILESTONE_DESCRIPTIONS.get(milestone_name),
                verification_status=verification_status,
                cause_assurance=cause_assurance,
            )

    return None


# ============================================================
# Phase-Specific Transformation Functions
# ============================================================


def _transform_inquiry(case: Case) -> CaseUIResponse_Inquiry:
    """Transform case into INQUIRY phase UI response."""

    # Defensive: Ensure inquiry object exists (should never be None from repository)
    # If somehow None, initialize with default to satisfy API contract requirement
    if case.inquiry is None:
        # InquiryData imported from contracts at module level
        case.inquiry = InquiryData()

    # Build nested inquiry data
    inquiry_data = InquiryResponseData(
        proposed_problem_statement=case.inquiry.proposed_problem_statement,
        problem_statement_confirmed=case.inquiry.problem_statement_confirmed,
        inquiry_turns=case.inquiry.inquiry_turns,
        problem_confirmation=(
            {
                "problem_type": (
                    case.inquiry.problem_confirmation.problem_type
                    if case.inquiry.problem_confirmation
                    else None
                ),
                "severity_guess": (
                    case.inquiry.problem_confirmation.severity_guess
                    if case.inquiry.problem_confirmation
                    else "unknown"
                ),
            }
            if case.inquiry.problem_confirmation
            else None
        ),
    )

    return CaseUIResponse_Inquiry(
        case_id=case.case_id,
        state=CaseState.INQUIRY,
        title=case.title,
        current_turn=case.current_turn,
        investigation_turn=case.investigation_turn_count,
        created_at=case.created_at,
        updated_at=case.updated_at,
        uploaded_files_count=len(case.uploaded_files),
        inquiry=inquiry_data,
        valid_next_states=CaseActionManager.selectable_next_states(case.state),
        disposition_eligibility=case.disposition_eligibility,
    )


def _transform_investigating(case: Case) -> CaseUIResponse_Investigating:
    """Transform case into INVESTIGATING phase UI response."""

    # Build progress summary — purely descriptive, backward-looking facts
    stage_gate_names = {
        "mitigation_accepted",
        "mitigation_verified",
        "solution_accepted",
        "solution_verified",
    }
    # Read once per transform: a case with no record is logged once (#2615 S4a).
    all_completed = published_milestones(case)
    completed_indicators = [m for m in all_completed if m not in stage_gate_names]
    completed_stage_gates = [m for m in all_completed if m in stage_gate_names]

    active_hyp_count = sum(
        1 for h in case.hypotheses.values() if h.state == HypothesisState.ACTIVE
    )

    progress = InvestigationProgressSummary(
        completed_indicators=completed_indicators,
        completed_stage_gates=completed_stage_gates,
        current_stage=case.progress.current_stage,
        turns_without_progress=case.turns_without_progress,
        total_evidence=len(case.evidence),
        active_hypotheses=active_hyp_count,
    )

    # Build working conclusion from highest-confidence active hypothesis
    working_conclusion = None
    if case.hypotheses:
        active_hypotheses = [
            h for h in case.hypotheses.values() if h.state == HypothesisState.ACTIVE
        ]
        if active_hypotheses:
            # Get hypothesis with highest likelihood
            best_hypothesis = max(active_hypotheses, key=lambda h: h.likelihood)
            working_conclusion = WorkingConclusionSummary(
                summary=best_hypothesis.statement,
                confidence=best_hypothesis.likelihood,
                last_updated=case.updated_at,  # Could track hypothesis update time separately
            )

    # Build hypothesis summaries (top 5 by likelihood)
    hypothesis_summaries = []
    if case.hypotheses:
        sorted_hypotheses = sorted(
            case.hypotheses.values(), key=lambda h: h.likelihood, reverse=True
        )[:5]

        for hyp in sorted_hypotheses:
            hypothesis_summaries.append(
                HypothesisSummary(
                    hypothesis_id=hyp.hypothesis_id,
                    text=hyp.statement,
                    likelihood=hyp.likelihood,
                    state=hyp.state,
                    evidence_count=len(hyp.evidence_links),
                    refutation_reason=hyp.refutation_reason,
                    retirement_reason=hyp.retirement_reason,
                )
            )

    # Build evidence summaries (most recent first, limited to 5)
    evidence_summaries = []
    if case.evidence:
        sorted_evidence = sorted(
            case.evidence, key=lambda e: e.collected_at, reverse=True
        )[:5]

        # Built once for the loop: the ordinal formula bisects this list.
        asides = case.out_of_band_turns
        for ev in sorted_evidence:
            file_meta = case.find_uploaded_file(ev.source_file_id)
            source_filename = file_meta.filename if file_meta else None
            evidence_summaries.append(
                EvidenceSummary(
                    evidence_id=ev.evidence_id,
                    type=(
                        ev.source_type.value
                        if hasattr(ev.source_type, "value")
                        else str(ev.source_type)
                    ),
                    summary=ev.summary,
                    timestamp=ev.collected_at,
                    relevance_score=0.8,  # Could compute from hypothesis links
                    collected_at_turn=ev.collected_at_turn,
                    investigation_turn=case.investigation_turn_at(
                        ev.collected_at_turn, asides=asides
                    ),
                    category=(
                        ev.category.value
                        if hasattr(ev.category, "value")
                        else str(ev.category)
                    ),
                    source_filename=source_filename,
                )
            )

    # Agent status message
    agent_status = f"Working on {case.progress.current_stage.value.replace('_', ' ')}"

    # Next actions (from pending milestones)
    next_actions = []
    pending = case.progress.pending_milestones[:3]  # First 3 pending
    for milestone_id in pending:
        # Convert milestone ID to action description
        action = milestone_id.replace("_", " ").title()
        next_actions.append(action)

    # Extract problem verification
    problem_verification_data = _extract_problem_verification(case)

    # Progress transparency: compute from turn history (stateless)
    transparency_info = _compute_progress_transparency(case, all_completed)

    return CaseUIResponse_Investigating(
        case_id=case.case_id,
        state=CaseState.INVESTIGATING,
        title=case.title,
        current_turn=case.current_turn,
        investigation_turn=case.investigation_turn_count,
        created_at=case.created_at,
        updated_at=case.updated_at,
        uploaded_files_count=len(case.uploaded_files),
        problem_statement=(case.description or None),
        working_conclusion=working_conclusion,
        progress=progress,
        active_hypotheses=hypothesis_summaries,
        latest_evidence=evidence_summaries,
        next_actions=next_actions,
        agent_status=agent_status,
        problem_verification=problem_verification_data,
        progress_transparency=transparency_info,
        valid_next_states=CaseActionManager.selectable_next_states(case.state),
        disposition_eligibility=case.disposition_eligibility,
    )


_CONFIRMED_BY = "Evidence recorded in the case"
_NO_RECORD = "The case's outcome was not recorded."


def _verification_status(
    case: Case, record: Optional[CaseOutcome]
) -> SolutionVerificationData:
    """The record's verdict on the fix (#3140 S4c-3, ruling Q1): its final
    ``confirmed_row_ids``, never the re-derived ``resolution.reason``. A
    verified mitigation does not count: the closure text carries its line."""
    view = CaseOutcomeView.from_case(case) if record is not None else None
    closure = view.closure if view is not None else None
    if record is None or (case.state == CaseState.CLOSED and closure is None):
        return SolutionVerificationData(
            verified=False, verification_method="Not recorded", details=_NO_RECORD
        )
    confirmed = bool(record.resolution.confirmed_row_ids)
    if closure is None:  # RESOLVED
        return SolutionVerificationData(
            verified=confirmed,
            verification_method=_CONFIRMED_BY if confirmed else "Not recorded",
            details=(
                "The fix was confirmed to work."
                if confirmed
                else "The case's record holds no confirmation of the fix."
            ),
        )
    verified = confirmed and closure.reason == ClosureReason.RESOLUTION_DECLINED
    return SolutionVerificationData(
        verified=verified,
        verification_method=_CONFIRMED_BY if verified else "Not verified",
        # Below record shape 7 there is no statement: the closure label.
        details=closure.statement or closure.label,
    )


def _terminal_time(case: Case) -> datetime:
    """When a terminal case ended (#3208): ``resolved_at``, which only a
    RESOLVED case has, else ``closed_at``, which every RESOLVED and CLOSED case
    has."""
    return case.resolved_at or case.closed_at


def _executed_fix(case: Case, record: Optional[CaseOutcome]) -> str:
    """The description of the last executed fix (#3140 S4c-3, amended ruling
    Q2): the last action, in the report's order (``in_acceptance_order``),
    whose ``action_id`` the record's attempts hold. An accepted MITIGATION
    is never the fix. The record holds the attempt's id, not its text."""
    tried = set() if record is None else {t.action_id for t in record.attempts}
    fixes = [
        a
        for a in in_acceptance_order(executed_actions(record, case.proposed_actions))
        if a.action_id in tried
    ]
    return fixes[-1].description if fixes else "No fix was recorded as executed."


def _transform_resolved(case: Case) -> CaseUIResponse_Resolved:
    """Transform a RESOLVED or CLOSED case into its UI response."""

    # The record, when one was folded under the case's state (#3140 S4c-3).
    record = case.progress.outcome
    if record is not None and record.folded_under != case.state:
        record = None

    # Extract root cause from conclusion
    root_cause_desc = "No root cause was recorded."
    root_cause_id = "unknown"
    root_cause_category = "other"

    if case.root_cause_conclusion:
        root_cause_desc = case.root_cause_conclusion.root_cause
        # Category/id from the cause hypothesis. Prefer a graph-VALIDATED
        # hypothesis (post-#695 Defect A, VALIDATED ⟺ its chain root is
        # validated); else fall back to the hypothesis the conclusion explicitly
        # NAMED (validated_hypothesis_id), so a conclusion that named its cause
        # still labels the category even without a fully-validated root (e.g. a
        # MECHANISTIC grade). Without this fallback, removing the flat-VALIDATED
        # remnant would silently drop the UI's root-cause category.
        cause_hyp = None
        if case.hypotheses:
            cause_hyp = next(
                (
                    h
                    for h in case.hypotheses.values()
                    if h.state == HypothesisState.VALIDATED
                ),
                None,
            )
            if cause_hyp is None:
                vhid = getattr(
                    case.root_cause_conclusion, "validated_hypothesis_id", None
                )
                if vhid:
                    named = case.hypotheses.get(vhid)
                    # Only a STANDING hypothesis (``STANDING_HYP_STATES``) may
                    # label the resolved root cause. A named hypothesis since
                    # REFUTED, RETIRED or INCONCLUSIVE is not a standing cause
                    # and must not supply the UI category.
                    from faultmaven.core.investigation.cause_assurance import (
                        STANDING_HYP_STATES,
                    )

                    if named is not None and named.state in STANDING_HYP_STATES:
                        cause_hyp = named
        if cause_hyp is not None:
            root_cause_id = cause_hyp.hypothesis_id
            root_cause_category = cause_hyp.category.value

    # Assurance grade for read-time labeling (#572/INV-28): recomputed from the
    # causal graph, NOT read from the persisted progress.cause_assurance field —
    # terminal cases never recompute, so the persisted field can read a stale
    # ``no_root`` default and would falsely discredit a validated conclusion. This
    # mirrors the report service's ``_assurance_note`` for the same reason.
    from faultmaven.core.investigation.cause_assurance import (
        conclusion_overclaims,
        grade_cause_assurance,
    )

    cause_grade = grade_cause_assurance(case)
    cause_overclaim = conclusion_overclaims(case.root_cause_conclusion, cause_grade)

    root_cause = RootCauseSummary(
        description=root_cause_desc,
        root_cause_id=root_cause_id,
        category=root_cause_category,
        cause_assurance=cause_grade.value,
        cause_overclaim=cause_overclaim,
    )

    # ``applied_at`` is the terminal time, and ``applied_by`` the case's
    # effective driver (ADR-020 D6): nothing records when or by whom a fix ran.
    solution_applied = SolutionSummary(
        description=_executed_fix(case, record),
        applied_at=_terminal_time(case),
        applied_by=case.effective_driver_id,
    )
    verification_status = _verification_status(case, record)

    duration = _terminal_time(case) - case.created_at
    duration_minutes = int(duration.total_seconds() / 60)

    # Resolution summary
    key_insights = []
    if case.root_cause_conclusion:
        # Since #1096 this field is engine-derived: the cause's co-necessary
        # conditions, read from the graph's AND-sets (it was LLM-only before,
        # and in practice always empty — the LLM schema never had the field).
        # Surfaced here as key insights because a condition the problem
        # required IS the investigation's finding; the [:5] cut is inherited
        # and holds because an AND-set that wide is not a real differential.
        key_insights = case.root_cause_conclusion.contributing_factors[:5]  # Top 5

    resolution_summary = ResolutionSummary(
        total_duration_minutes=duration_minutes,
        milestones_completed=len(published_milestones(case)),
        # A hypothesis set aside without ever being worked — retired with no
        # evidence linked and no chain — was considered, not tested.
        hypotheses_tested=sum(
            1
            for h in case.hypotheses.values()
            if not (
                h.state == HypothesisState.RETIRED
                and not h.evidence_links
                and h.root_node_id is None
            )
        ),
        evidence_collected=len(case.evidence),
        key_insights=key_insights,
    )

    # Report availability — different per terminal status.
    # RESOLVED: resolution summary is always generated (Change 1).
    # CLOSED: closure summary may be skipped if the case lacks substance;
    # surface the skip reason so the Report tab can render a note instead
    # of an empty state.
    if case.state == CaseState.RESOLVED:
        reports_available = [
            ReportAvailability(
                report_type="resolution_summary",
                status="auto_generated",
                reason="Auto-generated on resolution",
            ),
        ]
    else:  # CaseState.CLOSED
        from faultmaven.core.investigation.terminal_transitions import (
            terminal_summary_skip_reason,
        )

        skip_reason = terminal_summary_skip_reason(case)
        if skip_reason is None:
            reports_available = [
                ReportAvailability(
                    report_type="closure_summary",
                    status="auto_generated",
                    reason="Auto-generated on closure",
                ),
            ]
        else:
            reports_available = [
                ReportAvailability(
                    report_type="closure_summary",
                    status="skipped",
                    reason=skip_reason,
                ),
            ]

    return CaseUIResponse_Resolved(
        case_id=case.case_id,
        state=case.state,  # Use actual state (RESOLVED or CLOSED)
        title=case.title,
        current_turn=case.current_turn,
        investigation_turn=case.investigation_turn_count,
        created_at=case.created_at,
        updated_at=case.updated_at,
        resolved_at=_terminal_time(case),
        uploaded_files_count=len(case.uploaded_files),
        problem_statement=(case.description or None),
        root_cause=root_cause,
        solution_applied=solution_applied,
        verification_status=verification_status,
        resolution_summary=resolution_summary,
        reports_available=reports_available,
        # Gate 1 creates the verification record: a case closed from INQUIRY
        # never confirmed a statement, so there is nothing to judge.
        problem_verification=(
            _extract_problem_verification(case)
            if case.problem_verification is not None
            else None
        ),
        valid_next_states=CaseActionManager.selectable_next_states(case.state),
        disposition_eligibility=case.disposition_eligibility,
    )
