"""
Report Generation Service - Terminal Summary Generation

Auto-generates structured summaries when cases reach terminal state:
- RESOLUTION_SUMMARY: For RESOLVED cases (root cause, solution, evidence, timeline)
- CLOSURE_SUMMARY: For CLOSED cases (investigation state, approaches, closure reason)

Runbook generation is handled separately by ConversionService.

Architecture Reference: docs/architecture/investigation-engine/investigation-lifecycle-logic.md §1.7.3
"""

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence

from faultmaven.exceptions import (
    QUOTA_EXHAUSTED,
    CaseMarkedError,
    ServiceException,
    ValidationException,
    is_billing_error,
    walk_cause_chain,
)
from faultmaven.infrastructure.concurrency import (
    LockAcquisitionError,
    ReportLockManager,
)
from faultmaven.infrastructure.observability.tracing import trace

# Cross-module imports via contracts (Principle 2: Vertical Modules with Contracts).
# Report models are Case-owned and live in case.contracts.
from faultmaven.modules.case.contracts import (
    CLOSURE_REASON_LABELS,
    PERSISTED_REPORT_TYPES,
    TERMINAL_HYPOTHESIS_STATES,
    Case,
    CaseOutcome,
    CaseReport,
    CaseState,
    CauseAssuranceGrade,
    ClosureReason,
    FixWindowState,
    ICaseRepository,
    InvestigationActionType,
    NeedObtainability,
    NeedPurpose,
    ProblemStatus,
    ReportGenerationRequest,
    ReportGenerationResponse,
    ReportStatus,
    ReportType,
    WritePoint,
    action_content_key,
    established_by_for_display,
    executed_actions,
    in_acceptance_order,
    is_workaround_downgrade,
    mechanism_for_display,
    solution_content_key,
    solution_type_label,
    titled_by_type,
    unregistered_reported_changes,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.serialization import to_json_compatible

logger = logging.getLogger(__name__)


class _FixEntries(NamedTuple):
    """What the fix sections list (``_fix_entries``, #3140 S4c-2b)."""

    applied: list
    proposed: list
    mitigations: list
    permanent: bool
    mitigated: bool
    #: ``proposed``, less each ``Solution`` no action matches.
    offered: Sequence = ()
    #: What the user reported carrying out that registered as nothing.
    reported: Sequence = ()
    #: The fixes refused because their cause was not established, not reported.
    held: Sequence = ()


#: Why a summary lists the case's solutions under "Solutions Proposed": no
#: terminal record, or no ProposedAction, records which fix ran (#3140); with
#: a mitigation on the record, the mitigation's own action is what is missing
#: (ruling R1).
_NO_RECORD_NOTE = (
    "_The outcome record was unavailable, so whether any of these "
    "was accepted or applied is not stated here._\n"
)
_NO_ACTION_NOTE = (
    "_No accepted action was recorded for this case, so whether any of "
    "these was applied is not stated here._\n"
)
_NO_MITIGATION_ACTION_NOTE = (
    "_The mitigation's action was not recorded, so which of these, if any, "
    "it was is not stated here._\n"
)

#: The assurance note of a cause whose grade no terminal record holds (#3216
#: S6b, ruled): neither the NO_ROOT note, which would discredit a validated
#: cause, nor silence, which #572 forbids.
_NO_GRADE_NOTE = "_Assurance: not recorded for this case._\n"

#: #2419's shape (``_identified_unconfirmed``): its Data Boundary and its
#: Recommendation (ruled by consensus on #3140, S4c-1).
_IDENTIFIED_UNCONFIRMED = (
    "A root cause was identified; no fix of it was confirmed to work."
)
_IDENTIFIED_FOLLOW_UP = (
    "A follow-up should start from the identified cause: apply a fix for it "
    "and confirm the problem is gone."
)

#: #3382's shape (``_changed_then_gone``): its Recommendation. The label
#: stays the reason's table entry, the one the API's label states, which
#: claims nothing a reason's case can contradict; the Data Boundary is the
#: shape's sentence (``replies.changed_then_gone_text``).
_CHANGED_THEN_GONE_FOLLOW_UP = (
    "If the problem recurs, a follow-up should start from the action reported "
    "carried out and what it touched."
)

#: The shape from which a declined close holds the confirmation it declined
#: (#3140 S4b-1): fixed, so a later shape raise does not refuse it.
_DECLINED_CONFIRMATION_SHAPE = 6

#: The shape from which the record holds the problem's last observation (#3299).
_OBSERVATION_SHAPE = 8


def _one_line(text: str) -> str:
    """Flatten a stored reason to a single line before it is rendered.

    These reasons are interpolated into the terminal report, which is appended
    to the agent's reply, persisted as a case message, and replayed to the model
    on later turns. ``retirement_reason`` is written verbatim from the user's own
    message on the explicit-retire path, so a newline in it would open a
    ``## Root Cause`` heading inside the report and forge a section the
    investigation never produced. Collapsing the whitespace removes the vector
    without altering the words.
    """
    return " ".join(str(text).split())


class ReportGenerationService:
    """
    Auto-generate terminal summaries for resolved and closed cases.

    Key Features:
    - RESOLUTION_SUMMARY for RESOLVED cases (root cause, solution, evidence, timeline)
    - CLOSURE_SUMMARY for CLOSED cases (investigation state, approaches, closure reason)
    - PII sanitization before storage
    - Rendered by the milestone engine (``render_reports``) into the turn's
      commit plan, so a summary row commits with its terminal state (#1882);
      a render failure does not block the transition
    - Trivial case detection (skipped by should_generate_terminal_summary guardrail)
    """

    MAX_REGENERATIONS = 2  # max total versions per type (initial + 1 regen)
    GENERATION_TIMEOUT_SECONDS = 30

    def __init__(
        self,
        case_repository: Optional[ICaseRepository] = None,
        lock_manager: Optional[ReportLockManager] = None,
        pii_redactor: Optional[Any] = None,
    ):
        """
        Initialize report generation service.

        Args:
            case_repository: Case repository for report persistence
            lock_manager: Optional lock manager for concurrency control
            pii_redactor: Optional PII redactor for sanitization
        """
        self.case_repository = case_repository
        self.lock_manager = lock_manager
        self.pii_redactor = pii_redactor

    @trace("generate_reports")
    async def generate_reports(
        self, case: Case, report_types: List[ReportType]
    ) -> ReportGenerationResponse:
        """
        Generate requested reports for a case with concurrency control.

        ``render_reports`` plus a commit of each row of its own
        (``add_report``). A turn renders with ``render_reports`` instead and
        carries the rows to its own commit (#1882).

        Args:
            case: Case object with investigation context
            report_types: List of report types to generate

        Returns:
            ReportGenerationResponse with generated reports

        Raises:
            ValidationException: If a requested type is not a ``reports`` row,
                the case is not in a valid state, or the regeneration limit is
                exceeded
            LockAcquisitionError: If cannot acquire lock (another generation in progress)
        """
        await self._admit_report_request(case, report_types)

        logger.info(
            f"Generating {len(report_types)} reports for case",
            extra={"case_id": case.case_id, "types": [t.value for t in report_types]},
        )

        # Acquire lock if lock_manager available (prevents concurrent report generation)
        if self.lock_manager:
            async with self.lock_manager.lock(case.case_id, wait_timeout=30):
                logger.debug(f"Acquired report generation lock for case {case.case_id}")
                return await self._generate_reports_locked(case, report_types)
        else:
            # No lock manager - proceed without concurrency protection
            logger.warning(
                "No lock manager available - proceeding without concurrency protection"
            )
            return await self._generate_reports_locked(case, report_types)

    async def render_reports(
        self,
        case: Case,
        report_types: List[ReportType],
        *,
        pending: Optional[Mapping[ReportType, int]] = None,
    ) -> List[CaseReport]:
        """Render the requested reports without writing or locking anything.

        The same admission as ``generate_reports`` (type screen, case state,
        regeneration cap) and the same render, for a caller that commits the
        rows itself: a turn hands them to ``ICaseRepository.save(case,
        reports=...)`` so they commit with the case or not at all (#1882).

        Args:
            case: Case object with investigation context
            report_types: The report types to render
            pending: Per type, the rows the caller holds and has not yet
                committed (a type it does not name holds none). They count
                against that type's regeneration cap and towards its next
                version, as committed rows do.

        Returns:
            The rendered reports, one per type that rendered.

        Raises:
            ValidationException: As ``generate_reports``, and
                ``report_generation_failed`` when no type rendered
            ServiceException: The AI provider is out of quota or credits
        """
        await self._admit_report_request(case, report_types, pending=pending)
        reports = await self._render_admitted(case, report_types, pending=pending)
        if not reports:
            raise ValidationException(
                "report_generation_failed", "Failed to generate any reports"
            )
        return reports

    async def _admit_report_request(
        self,
        case: Case,
        report_types: List[ReportType],
        *,
        pending: Optional[Mapping[ReportType, int]] = None,
    ) -> None:
        """Refuse a request no report can come of: an unsupported type, a case
        in the wrong state, or a type at its regeneration cap.

        ``pending`` counts, per type, rows the caller holds uncommitted (see
        ``render_reports``).
        """
        pending = pending or {}
        # Refuse a type the ``reports`` table cannot hold, before anything else
        # and by name. ``ReportType`` is deliberately wider than
        # ``reports_type_check`` (see PERSISTED_REPORT_TYPES), so
        # ``report_types=["runbook"]`` is a request the OpenAPI schema accepts
        # and no repository can commit. It used to fail four layers down, get
        # swallowed by the per-type ``except Exception: continue`` below, and
        # surface as "Failed to generate any reports" — the caller was told the
        # generation failed rather than that the type is not generatable here.
        # #520.
        unsupported = [t for t in report_types if t not in PERSISTED_REPORT_TYPES]
        if unsupported:
            supported = sorted(t.value for t in PERSISTED_REPORT_TYPES)
            raise ValidationException(
                "invalid_report_type",
                f"{', '.join(sorted(t.value for t in unsupported))} is not a "
                f"generatable report type (supported: {', '.join(supported)}). "
                f"Runbooks are produced by the conversion pipeline and live in "
                f"the knowledge base, not the reports table.",
            )

        # Validate case state
        self._validate_case_for_report_generation(case)

        # Cap check is now per-report-type and derived from the persisted
        # row count (every regen writes a new row), plus the rows the caller
        # holds uncommitted. The previous ``case.report_generation_count``
        # field never existed on the Case model, so the cap was silently never
        # enforced. See ICaseRepository.count_reports.
        if self.case_repository:
            for report_type in report_types:
                count = await self.case_repository.count_reports(
                    case.case_id, report_type
                )
                if count + pending.get(report_type, 0) >= self.MAX_REGENERATIONS:
                    raise ValidationException(
                        "regeneration_limit_exceeded",
                        f"Maximum {self.MAX_REGENERATIONS} versions of "
                        f"{report_type.value} reached for this case",
                    )

    async def _render_admitted(
        self,
        case: Case,
        report_types: List[ReportType],
        *,
        pending: Optional[Mapping[ReportType, int]] = None,
    ) -> List[CaseReport]:
        """Render each admitted type; a type that fails is logged and skipped.

        An error that holds for every type aborts (see ``_skip_failed_report``).
        Each render's version counts the rows of its type the caller holds
        (``pending``) and the same-type rows rendered earlier in this call.
        """
        pending = pending or {}
        reports: List[CaseReport] = []
        for report_type in report_types:
            start_time = time.time()
            earlier = sum(1 for r in reports if r.report_type == report_type)
            try:
                report = await self._generate_single_report(
                    case, report_type, pending=pending.get(report_type, 0) + earlier
                )
            except Exception as e:
                self._skip_failed_report(e, case, report_type)
                continue
            reports.append(report)
            generation_time = int((time.time() - start_time) * 1000)
            logger.info(
                f"Report generated successfully",
                extra={
                    "case_id": case.case_id,
                    "report_type": report_type.value,
                    "generation_time_ms": generation_time,
                },
            )
        return reports

    @staticmethod
    def _skip_failed_report(
        error: Exception, case: Case, report_type: ReportType
    ) -> None:
        """Log one type's failure so the caller can continue with the others.

        Billing/quota exhaustion is permanent and affects every report type —
        it is not swallowed-and-continued (the next type would hit the same
        out-of-credits provider). It aborts as a ServiceException the route
        maps to 402 instead of a misleading "no reports generated". A refusal
        because the case is being deleted or archived holds for every type too,
        and is raised as the 409 it is.
        """
        for cause in walk_cause_chain(error):
            if isinstance(cause, CaseMarkedError):
                raise cause
        if is_billing_error(error):
            raise ServiceException(
                "Report generation failed: AI provider is out of " "quota or credits",
                details={"error_code": QUOTA_EXHAUSTED},
            ) from error
        logger.error(
            f"Failed to generate {report_type.value} report: {exception_log_name(error)}",
            extra={"case_id": case.case_id},
            exc_info=True,
        )

    async def _generate_reports_locked(
        self, case: Case, report_types: List[ReportType]
    ) -> ReportGenerationResponse:
        """
        Internal method: Generate reports with lock already acquired.

        Args:
            case: Case object with investigation context
            report_types: List of report types to generate

        Returns:
            ReportGenerationResponse with generated reports
        """
        # One type at a time: render, then persist, before the next type is
        # rendered. The order is load-bearing: a later type's failure (a
        # billing abort included) leaves the earlier types stored, and a
        # failed write leaves no gap, because the next render of that type
        # reads the count that write did not raise. ``render_reports`` is the
        # batch, write-nothing variant for a caller that commits the rows
        # itself.
        reports = []
        for report_type in report_types:
            start_time = time.time()

            try:
                report = await self._generate_single_report(case, report_type)

                # Persist report to storage via Case repository (TD-001: migrated from IReportStore)
                if self.case_repository:
                    await self.case_repository.add_report(report)
                    logger.info(
                        f"Report persisted to Case repository",
                        extra={"report_id": report.report_id, "case_id": case.case_id},
                    )

                reports.append(report)

                generation_time = int((time.time() - start_time) * 1000)
                logger.info(
                    f"Report generated successfully",
                    extra={
                        "case_id": case.case_id,
                        "report_type": report_type.value,
                        "generation_time_ms": generation_time,
                    },
                )

            except Exception as e:
                # Continue with other reports even if one fails; an error that
                # holds for every type aborts (see ``_skip_failed_report``).
                self._skip_failed_report(e, case, report_type)
                continue

        if not reports:
            raise ValidationException(
                "report_generation_failed", "Failed to generate any reports"
            )

        # Calculate remaining regenerations from the persisted row count
        # AFTER this call's writes. Reported per-report-type would be
        # more accurate, but the response carries a single integer — use
        # the MAX (rosiest) remaining across the types we just wrote, so
        # we don't falsely zero out the UI affordance when there are
        # still slots on another type.
        remaining = self.MAX_REGENERATIONS
        if self.case_repository:
            type_remainings = []
            for report in reports:
                count = await self.case_repository.count_reports(
                    case.case_id, report.report_type
                )
                type_remainings.append(max(0, self.MAX_REGENERATIONS - count))
            if type_remainings:
                remaining = max(type_remainings)

        return ReportGenerationResponse(
            case_id=case.case_id, reports=reports, remaining_regenerations=remaining
        )

    async def _generate_single_report(
        self, case: Case, report_type: ReportType, *, pending: int = 0
    ) -> CaseReport:
        """Generate a single report by routing to the type-specific generator.

        Both RESOLUTION_SUMMARY and CLOSURE_SUMMARY are produced
        deterministically from case fields (markdown templated by Python),
        not via an LLM call. PII redaction runs over the rendered content
        if a redactor is configured.
        """
        start_time = time.time()

        # Extract case context
        context = self._extract_case_context(case)

        # Generate report content based on type
        auto_generated = False
        if report_type == ReportType.RESOLUTION_SUMMARY:
            content = await self._generate_resolution_summary(case, context)
            title = f"Resolution Summary: {case.title}"
            auto_generated = True
        elif report_type == ReportType.CLOSURE_SUMMARY:
            content = await self._generate_closure_summary(case, context)
            title = f"Closure Summary: {case.title}"
            auto_generated = True
        else:
            # Unreachable via ``generate_reports``, which screens against
            # PERSISTED_REPORT_TYPES up front. Kept as defence in depth for a
            # future member of that set that arrives without a generator — and
            # deliberately NOT the place the RUNBOOK refusal happens, because
            # the caller of this method swallows exceptions per type.
            raise ValidationException(
                "invalid_report_type", f"Unknown report type: {report_type}"
            )

        # Sanitize PII if redactor available
        if self.pii_redactor:
            content = await self.pii_redactor.redact(content)

        generation_time_ms = int((time.time() - start_time) * 1000)

        # Version = (existing-row count for this type) + the rows of this type
        # rendered but not yet committed (``pending``) + 1. Each regeneration
        # writes a new row, so this naturally increments 1 → 2 → 3 → ... up to
        # MAX_REGENERATIONS. Without a repo (test paths) only ``pending``
        # counts.
        version = pending + 1
        if self.case_repository:
            existing_count = await self.case_repository.count_reports(
                case.case_id, report_type
            )
            version = existing_count + pending + 1

        now = datetime.now(timezone.utc)
        generated_at_str = to_json_compatible(now)
        return CaseReport(
            case_id=case.case_id,
            report_type=report_type,
            title=title,
            content=content,
            format="markdown",
            generation_status=ReportStatus.COMPLETED,
            generated_at=generated_at_str,
            updated_at=None,  # Will be set by repository.add_report to generated_at (for new reports)
            generation_time_ms=generation_time_ms,
            is_current=True,
            version=version,
            linked_to_closure=False,
            auto_generated=auto_generated,
            metadata=None,
        )

    # ============================================================
    # Shared formatters
    # ============================================================

    @staticmethod
    def _problem_statement_section(
        case: Case, record: Optional[CaseOutcome]
    ) -> List[str]:
        """The Problem Statement section: the statement in force, for a
        verified problem its last observation on the record directly under it
        (#3299), and — when the evidence revised it — the one originally
        reported."""
        description = case.description or "No description provided."
        lines = ["## Problem Statement\n", f"{description}\n"]
        pv = getattr(case, "problem_verification", None)
        original = pv.original_statement(case.description or "") if pv else None
        tail = [f"Originally reported as: {original}\n"] if original else []
        if record is None or record.problem.status != ProblemStatus.VERIFIED:
            return lines + tail
        if record.shape < _OBSERVATION_SHAPE:
            ReportGenerationService._unread(
                case, "an older record's problem last observation"
            )
            return lines + tail
        p = record.problem
        turn, gone, present = (
            p.last_observed_turn,
            p.last_observed_gone_row_id,
            p.last_observed_present_row_id,
        )
        if turn is None:
            seen = "The record binds no observation to this problem."
        elif gone and present:
            seen = (
                f"Last observed at turn {turn}: that turn's data shows the problem "
                f"both present (`{present}`) and no longer present (`{gone}`)."
            )
        elif gone:
            seen = f"Last observed at turn {turn}: no longer present (`{gone}`)."
        else:
            seen = f"Last observed at turn {turn}: present (`{present}`)."
        return [*lines, f"{seen}\n", *tail]

    def _false_alarm_finding_block(self, case: Case) -> List[str]:
        """What showed the reported problem was never present, cited."""
        pv = getattr(case, "problem_verification", None)
        invalidation = getattr(pv, "invalidation", None)
        block = ["## Finding — The Reported Problem Was Not Present\n"]
        if invalidation is None:
            block.append("The evidence showed the reported symptom was not present.\n")
            return block
        block.append(f"{invalidation.rationale}\n")
        cited = [
            e
            for e in (case.evidence or [])
            if e.evidence_id in set(invalidation.evidence_ids)
        ]
        for ev in cited:
            block.append(f"- {ev.summary} (`{ev.evidence_id}`)")
        if cited:
            block.append("")
        return block

    @staticmethod
    def _format_closure_reason_label(reason: Optional[ClosureReason]) -> str:
        """Map a closure_reason to its label (``CLOSURE_REASON_LABELS``)."""
        if reason is None:
            return "Not specified"
        return CLOSURE_REASON_LABELS[reason]

    @staticmethod
    def _bound_closure_reason(
        case: Case, record: Optional[CaseOutcome], column: Optional[ClosureReason]
    ) -> Optional[ClosureReason]:
        """The one closure reason a Closure Summary reads (#3140 S4c-1): the
        record's ``closure.reason``, else the stored ``column``, the record's
        input. A record with no reason is logged and counted (``_unread``);
        no record, by ``_terminal_record``."""
        if record is None:
            return column
        if record.closure.reason is None:
            ReportGenerationService._unread(case, "no closure reason on the record")
            return column
        return record.closure.reason

    @staticmethod
    def _changed_then_gone(
        record: Optional[CaseOutcome], reason: Optional[ClosureReason]
    ) -> Optional[Any]:
        """#3382's shape on the record (``replies.changed_then_gone``), its
        ``ChangedThenGone``: typed loosely, as the import is function-local."""
        # Function-local import: the _mitigation_status precedent.
        from faultmaven.core.investigation.narration.replies import (
            changed_then_gone,
        )

        if record is None:
            return None
        return changed_then_gone(reason, record)

    @staticmethod
    def _identified_unconfirmed(
        record: Optional[CaseOutcome], reason: Optional[ClosureReason]
    ) -> bool:
        """#2419's shape on the record (``replies.identified_unconfirmed``)."""
        # Function-local import: the _mitigation_status precedent.
        from faultmaven.core.investigation.narration.replies import (
            identified_unconfirmed,
        )

        return record is not None and identified_unconfirmed(
            reason, record.cause.identification_leg, record.attempts
        )

    def _restatement_held_boundary_block(
        self, case: Case, hypotheses: List[Any]
    ) -> List[str]:
        """Render the capture for a close on the §7.1 restatement hold (#1195).

        The peer of ``_insufficient_evidence_boundary_block`` and its exact
        inverse: that block records what the case could not GATHER, this one
        records what it gathered and could not STATE. Using the sibling block
        here would head the one artifact the user keeps "Why This Remains
        Unresolved — ... stalled before a single cause could be grounded from
        the data gathered so far" over a case whose data DID ground one, which
        is the contradiction #1195 removes from the turn channel.

        Claims nothing about obtainability on its own: on the plain shape there
        is no missing observation to name, and naming one would re-import the
        evidence framing through the back door. But a case CAN carry both this
        hold and a model-declared data wall (#1195 review), and that case closes
        here — the hold is the more specific finding and the more actionable
        one. Dropping the wall from the record would then lose the honest
        partial the sibling block exists to capture, so it is named when it is
        actually present, as an additional fact rather than as the explanation.
        """
        outstanding_unobtainable = [
            n
            for n in (case.evidence_needs or [])
            if n.purpose == NeedPurpose.CAUSAL_VERIFICATION
            and n.is_outstanding
            and n.obtainability == NeedObtainability.UNOBTAINABLE
        ]

        block: List[str] = ["## Cause Boundary — Why This Remains Unresolved\n"]
        block.append(
            "The evidence gathered supported a cause, but its statement never "
            "added anything beyond the problem already described — so the "
            "investigation could not promote it as an explanation. The gap was "
            "a specific mechanism (what was misconfigured, exhausted, or "
            "failing), not more data.\n"
        )
        if outstanding_unobtainable:
            block.append(
                "Separately, discriminating data the investigation asked for "
                "was reported as unobtainable — so the remaining candidates "
                "could not be told apart either.\n"
            )
            block.append("**Discriminating data declared unobtainable:**")
            for n in outstanding_unobtainable:
                block.append(f"- {n.request_text}")
                block.append("")
        residual = [
            h
            for h in hypotheses
            if getattr(h, "state", None) not in TERMINAL_HYPOTHESIS_STATES
        ]
        if residual:
            residual.sort(key=lambda h: getattr(h, "likelihood", 0), reverse=True)
            block.append("**Candidates still in play:**")
            for h in residual[:5]:
                block.append(
                    f"- {h.statement} (confidence: {getattr(h, 'likelihood', 0):.0%})"
                )
            block.append("")
        return block

    def _insufficient_evidence_boundary_block(
        self, case: Case, hypotheses: List[Any], *, identified: bool = False
    ) -> List[str]:
        """Render the data-boundary capture for an insufficient-evidence close.

        The two durable signals — surfaced from persisted case state:

        - **Residual candidates** — hypotheses still in play (state not REFUTED
          or RETIRED): the causes that remain plausible but could not be
          distinguished.
        - **Unmet discriminating data** — the outstanding ``causal_verification``
          evidence needs, flagging any the model declared *unobtainable* (the
          data wall). This is the "why" — the specific data whose absence
          blocked grounding.

        Empty-safe: if either list is empty the corresponding line is omitted;
        the header still records that the case hit a data boundary.

        The wording distinguishes the two ways the case reached
        INSUFFICIENT_EVIDENCE: a **declared data wall** (some discriminator was
        declared unobtainable) vs a **time-stall** (the investigation stalled
        with data that was never declared unavailable). Overstating a wall that
        was never asserted would be a false honesty claim.

        ``identified`` (#2419's shape): the record holds an identified cause,
        so the block says that alone, with no candidates or outstanding data.
        """
        heading = "## Data Boundary — Why This Remains Unresolved\n"
        if identified:
            return [heading, f"{_IDENTIFIED_UNCONFIRMED}\n"]
        outstanding = [
            n
            for n in (case.evidence_needs or [])
            if n.purpose == NeedPurpose.CAUSAL_VERIFICATION and n.is_outstanding
        ]
        has_declared_wall = any(
            n.obtainability == NeedObtainability.UNOBTAINABLE for n in outstanding
        )

        # What this block may CLAIM depends on what actually happened. The
        # "did enough work to rule things out" phrasing was licensed by the old
        # derivation, which only reached this reason from the
        # INSUFFICIENT_EVIDENCE cell — i.e. behind work_gate_passed (>=2
        # hypotheses across >=2 categories). This reason is now the default for
        # any close that established nothing, so a turn-2 close with no
        # candidates lands here too, and the sentence would assert an
        # elimination pass that never ran.
        #
        # Ruling things OUT requires having had candidates, so that is the
        # discriminator; the symptom flag only refines the no-candidates case.
        ruled_things_out = bool(getattr(case, "hypotheses", None))
        symptom_verified = bool(
            case.progress and getattr(case.progress, "symptom_verified", False)
        )

        block: List[str] = [heading]
        if not ruled_things_out:
            block.append(
                "The reported problem was never established from the data "
                "available, so no cause was pursued.\n"
                if not symptom_verified
                else "The problem was verified, but the case closed before any "
                "candidate causes were put forward.\n"
            )
        elif has_declared_wall:
            block.append(
                "The investigation did enough work to rule things out but could "
                "not ground a single cause: the discriminating data needed to "
                "decide between the remaining candidates could not be obtained.\n"
            )
        else:
            block.append(
                "The investigation did enough work to rule things out but "
                "stalled before a single cause could be grounded from the data "
                "gathered so far.\n"
            )

        residual = [
            h
            for h in hypotheses
            if getattr(h, "state", None) not in TERMINAL_HYPOTHESIS_STATES
        ]
        if residual:
            residual.sort(key=lambda h: getattr(h, "likelihood", 0), reverse=True)
            block.append("**Candidates still in play:**")
            for h in residual[:5]:
                block.append(
                    f"- {h.statement} (confidence: {getattr(h, 'likelihood', 0):.0%})"
                )
            block.append("")

        if outstanding:
            block.append("**Outstanding discriminating data:**")
            for n in outstanding:
                wall = (
                    " — declared unobtainable"
                    if n.obtainability == NeedObtainability.UNOBTAINABLE
                    else ""
                )
                block.append(f"- {n.request_text}{wall}")
            block.append("")

        if has_declared_wall:
            block.append(
                "_If the missing data later becomes available, reopening or a "
                "fresh investigation can resolve this._\n"
            )
        else:
            block.append(
                "_Resuming the investigation with additional data or a fresh "
                "angle can resolve this._\n"
            )
        return block

    def _list_hypotheses(self, case: Case) -> List[Any]:
        """case.hypotheses is Dict[str, Hypothesis] — iterate values, not keys."""
        if isinstance(case.hypotheses, dict):
            return list(case.hypotheses.values())
        return list(case.hypotheses or [])

    def _evidence_citation_line(self, case: Case, ev: Any) -> str:
        """Format a single Evidence row as a citation bullet.

        ``category``, ``summary``, and ``source_type`` are required fields
        on the Pydantic Evidence model, so direct attribute access is
        safe. ``source_file_id`` is Optional (NULL for an engine inference)
        and ``case.find_uploaded_file`` is None-safe by design.

        The citation names the source by ``display_name``: the report is
        read by the person who filed the case, and a minted
        ``pasted-content-<ts>.txt`` cites a file they never had (#666).
        """
        category_label = ev.category.value.replace("_", " ")
        summary = ev.summary
        file_meta = case.find_uploaded_file(ev.source_file_id)
        if file_meta is not None:
            source = f" — _{file_meta.display_name}_"
        else:
            source = f" — _{ev.source_type.value}_"
        return f"- **[{category_label}]** {summary}{source}"

    @staticmethod
    def _fix_entries(
        case: Case, record: Optional[CaseOutcome]
    ) -> Optional[_FixEntries]:
        """The fixes the report lists (#3140 S4b-2, S4c-2b, #2410), or None
        when nothing records which fix ran: no terminal record, or no
        ProposedAction (``_unattributed``). The report's one read of
        ``proposed_actions``, a declared source.

        ``applied`` holds one ``(action, solution)`` per fix: the actions
        that ran (``executed_actions``: the record's attempts and its accepted
        mitigations, ``accepted_mitigation_ids``), ordered by acceptance (an
        undated one last), the first of each content (``action_content_key``)
        kept. Its ``solution`` is the first content-matched ``Solution``
        (``solution_content_key``), else None. One executed fix is one entry,
        however many rows or actions restate it.

        ``proposed`` holds, in ``case.solutions`` order, the first matched
        ``Solution`` of each pending SOLUTION's content, unless an applied
        action has that content, and each ``Solution`` no action matches
        (ruling R2), the first of each content (every one with none).
        ``mitigations`` holds one ``(action, solution)`` per pending
        MITIGATION, in action order, with its matched ``Solution`` or None,
        de-duplicated by Mitigation Status, not here. A pending DIAGNOSTIC
        was refused as a fix: it is in none of these lists, and its content
        still counts as matched (Q3). A superseded or rejected proposal never
        ran, and an accepted DIAGNOSTIC was refused, so none holds them.

        Two lists hold what those leave out (#3653), each as what it is:
        ``reported``, the changes the user reported carrying out that
        registered as no fix (``unregistered_reported_changes``, INV-49), and
        ``held``, the pending fixes refused because their cause was not
        established (an M5 downgrade), of content no other list has.

        ``permanent``: an attempted SOLUTION ran, counted before the content
        de-duplication (it may restate an applied mitigation), so a pending
        proposal restates the executed fix rather than the one still
        outstanding beside an executed stop-gap (fm#1091). ``mitigated``: an
        accepted MITIGATION ran, counted the same way. A record that holds no
        mitigation ids (None: no shape-11 fold wrote them) lists the attempts
        alone, logged and counted (``_unread``).
        """
        actions = list(case.proposed_actions or []) if record is not None else []
        if not actions:
            return None
        if record.accepted_mitigation_ids is None:
            ReportGenerationService._unread(case, "no accepted mitigation ids")
        solutions = list(case.solutions or [])
        ran = in_acceptance_order(executed_actions(record, actions))
        seen: set = set()

        def first(of: list) -> list:
            """``of``, less each action whose content one before it had."""
            kept = []
            for action in of:
                if action_content_key(action) not in seen:
                    seen.add(action_content_key(action))
                    kept.append(action)
            return kept

        def matched(action: Any) -> Any:
            key = action_content_key(action)
            return next((s for s in solutions if solution_content_key(s) == key), None)

        def pending(kind: InvestigationActionType) -> list:
            return [
                a for a in actions if a.state == "pending" and a.action_type == kind
            ]

        applied = first(ran)
        acted = {action_content_key(a) for a in actions}
        fixes = {
            id(matched(a)) for a in first(pending(InvestigationActionType.SOLUTION))
        }
        stop_gaps = pending(InvestigationActionType.MITIGATION)
        listed, stated = [], set()
        for sol in solutions:
            key = solution_content_key(sol)
            if id(sol) in fixes:
                listed.append(sol)
            elif key not in acted and (key is None or key not in stated):
                stated.add(key)
                listed.append(sol)
        reported = first(unregistered_reported_changes(case))
        seen.update(
            action_content_key(a)
            for a in [*pending(InvestigationActionType.SOLUTION), *stop_gaps]
        )
        held = first(
            [
                a
                for a in pending(InvestigationActionType.DIAGNOSTIC)
                if a.downgrade_reason and not is_workaround_downgrade(a)
            ]
        )
        return _FixEntries(
            [(a, matched(a)) for a in applied],
            listed,
            [(a, matched(a)) for a in stop_gaps],
            any(a.action_type == InvestigationActionType.SOLUTION for a in ran),
            any(a.action_type == InvestigationActionType.MITIGATION for a in ran),
            [sol for sol in listed if id(sol) in fixes],
            [(a, matched(a)) for a in reported],
            [(a, matched(a)) for a in held],
        )

    def _unattributed(self, case: Case, record: Optional[CaseOutcome]) -> List[str]:
        """The case's solutions under "Solutions Proposed", saying why
        nothing records which fix ran: no terminal record (that note wins),
        or no ProposedAction, beside a mitigation on the record or not."""
        if not case.solutions:
            return []
        if record is None:
            note = _NO_RECORD_NOTE
        elif record.mitigation is not None:
            note = _NO_MITIGATION_ACTION_NOTE
        else:
            note = _NO_ACTION_NOTE
        parts = ["## Solutions Proposed\n", note]
        for i, sol in enumerate(case.solutions, 1):
            parts.extend(self._format_solution_block(sol, i))
        return parts

    def _entry_block(self, action: Any, sol: Any, index: int) -> List[str]:
        """An applied or pending entry: its matched ``Solution``'s block, else
        the action's description."""
        if sol is not None:
            return self._format_solution_block(sol, index)
        return [f"**{index}.**\n", f"{action.description}\n"]

    def _format_solution_block(self, sol: Any, index: int) -> List[str]:
        """Render a single Solution as a list of paragraph-level lines.

        Each returned string is intended to become its own paragraph
        when the surrounding ``"\\n".join`` produces ``\\n\\n`` between
        them (every string ends with ``\\n``). Used by both the
        resolution summary's "Solution Applied" section and the closure
        summary's "Mitigation Status" section — the rendering is
        identical; only the surrounding heading differs. A title the engine
        made shows as the type's label alone: it excerpts the text below it.
        """
        sol_title = sol.title
        if not sol_title or titled_by_type(sol):
            sol_title = solution_type_label(sol.solution_type)
        sol_desc = getattr(sol, "longterm_fix", None) or getattr(
            sol, "immediate_action", None
        )
        lines = [f"**{index}. {sol_title}**\n"]
        if sol_desc:
            lines.append(f"{sol_desc}\n")
        if getattr(sol, "verification_method", None):
            lines.append(f"_Verified by: {sol.verification_method}_\n")
        return lines

    @staticmethod
    def _assurance_note(case: Case, record: Optional[CaseOutcome]) -> Optional[str]:
        """A lower-assurance qualifier under the Root Cause heading, from the
        cause's assurance grade (M2 confirmation ladder) on the terminal record
        (``cause.grade``, #3216 S6b). A counterfactually CONFIRMED cause needs
        no note; anything less is labeled so the report never presents an
        unconfirmed conclusion at full certainty (#572). With no terminal
        record (``_terminal_record`` counts it), or a record that holds no
        grade (logged and counted here), the note says the grade was not
        recorded: neither discredits the cause nor states it at full certainty.
        """
        grade = None if record is None else record.cause.grade
        if grade is None:
            if record is not None:
                ReportGenerationService._unread(case, "no cause grade")
            return _NO_GRADE_NOTE
        if grade == CauseAssuranceGrade.MECHANISTIC:
            return (
                "_Assurance: identified from the investigation's evidence, but "
                "not counterfactually confirmed — removing this cause was never "
                "explicitly tied to the problem disappearing._\n"
            )
        if grade == CauseAssuranceGrade.NO_ROOT:
            return (
                "_Assurance: stated by the assistant; this conclusion was not "
                "validated in the causal analysis._\n"
            )
        return None

    def _causal_map_block(self, case: Case, record: Optional[CaseOutcome]) -> List[str]:
        """The engine-derived causal map section, or nothing.

        Rendering, gating, and the legend are owned by
        ``core.investigation.causal_map`` (see its docstrings), gated on the
        record's grade (none without one). Fail-closed
        here: any error — the import included — omits the section rather
        than blocking report generation.
        """
        try:
            from faultmaven.core.investigation.causal_map import (
                CAUSAL_MAP_LEGEND,
                render_causal_map,
            )

            fenced = render_causal_map(
                case, None if record is None else record.cause.grade
            )
        except Exception:
            logger.warning(
                "Causal map rendering failed; omitting section",
                extra={"case_id": case.case_id},
                exc_info=True,
            )
            return []
        if not fenced:
            return []
        return [
            "## Causal Map\n",
            f"{CAUSAL_MAP_LEGEND}\n",
            f"{fenced}\n",
        ]

    async def _generate_resolution_summary(
        self, case: Case, context: Dict[str, Any]
    ) -> str:
        """Generate resolution summary for RESOLVED cases.

        Content structure per investigation-lifecycle-logic.md §4.5.0:
        - The H1 and the case's title, then the Problem Statement, with its
          status at close (``_problem_statement_section``)
        - Root Cause (with mechanism if available)
        - Causal Map (gated — established cause, non-trivial graph, no
          validated/refuted contradiction)
        - Solution Applied (the executed fix; "Proposed Solution" when none
          was executed)
        - Confirming Evidence (citation list, not a count)
        - Hypotheses Considered (grouped by status)
        - Timeline

        Milestone listing is intentionally omitted — the Issue tab
        already displays milestone chips with the same data, so the
        report should narrate rather than re-enumerate.
        """
        title = case.title or "Untitled Case"
        created = to_json_compatible(case.created_at) if case.created_at else "Unknown"
        resolved = (
            to_json_compatible(case.resolved_at) if case.resolved_at else "Unknown"
        )
        duration = context.get("duration", "Unknown")
        hypotheses = self._list_hypotheses(case)

        record = self._terminal_record(case)
        parts = [
            "# Resolution Summary\n",
            f"**Case:** {title}\n",
            *self._problem_statement_section(case, record),
        ]

        # Root Cause — prefer the authoritative root_cause_conclusion,
        # fall back to validated hypotheses only when no conclusion exists.
        rcc = case.root_cause_conclusion
        if rcc and rcc.root_cause:
            root_cause_stated = True
            parts.append("## Root Cause\n")
            parts.append(f"{rcc.root_cause}\n")
            assurance_note = self._assurance_note(case, record)
            if assurance_note:
                parts.append(assurance_note)
            # Provenance (#987): when the engine PROMOTED this cause from the
            # user's confirmation plus a cited absence row rather than from
            # chain validation alone, say so. The assurance note above grades
            # how strongly the cause is held; this says how it came to be held.
            # Recorded and rendered together — a provenance field nothing reads
            # is not provenance, it is a comment in a database column.
            # Normalized for display (#1097): terminal cases never recompute,
            # so a case resolved before the audit/prose split still carries the
            # id-bearing audit line in this field. Both normalizers come from
            # the case contracts at module scope — they live beside the model
            # whose fields they describe, so this carries no import-cycle
            # constraint.
            established_by = established_by_for_display(
                getattr(rcc, "established_by", None)
            )
            if established_by:
                # LOAD-BEARING WORDING. This label and the mechanism one below
                # are what `normalize_stored_report_content` anchors on to
                # repair reports written before #1097 — stored summaries are
                # served as-is, never re-rendered. Changing either string
                # silently stops those rows being normalized, with nothing
                # failing to say so. Change both together, or accept that
                # pre-#1097 reports go back to showing engine notation.
                parts.append(f"_Established by: {established_by}._\n")
            mechanism = mechanism_for_display(getattr(rcc, "mechanism", None))
            if mechanism:
                parts.append(f"**How it produced the symptom:** {mechanism}\n")
            if getattr(rcc, "contributing_factors", None):
                # The cause's co-necessary conjuncts (#1096) — engine-derived
                # from the graph's AND-sets, so the heading states co-necessity
                # rather than the weaker "contributed to". Without this the
                # report renders a cause the investigation established as a
                # conjunction as its first conjunct alone, and a runbook
                # harvested from it inherits the same half-cause.
                #
                # The heading attributes the requirement to PRODUCING THE
                # PROBLEM, not to the root cause: an AND-set can sit on any rung
                # of the mirrored chain, and a conjunct co-necessary with an
                # intermediate is a condition of that mechanism step rather than
                # of the cause. This wording is what the graph proves at every
                # depth.
                # Trailing \n on the bold label so the join produces a
                # blank line before the list — CommonMark requires this
                # for the bullets to render as a proper list.
                parts.append("**Producing the problem also required:**\n")
                for cf in rcc.contributing_factors:
                    parts.append(f"- {cf}")
                parts.append("")
        else:
            validated_hyps = [
                h
                for h in hypotheses
                if hasattr(h, "state")
                and hasattr(h.state, "value")
                and h.state.value == "validated"
            ]
            if validated_hyps:
                parts.append("## Root Cause\n")
                parts.append("_Identified via validated hypothesis._\n")
                for h in validated_hyps:
                    parts.append(f"**{h.statement}**\n")
                    if getattr(h, "rationale", None):
                        parts.append(f"{h.rationale}\n")
                # Last line already ends with \n; no extra separator needed.
            root_cause_stated = bool(validated_hyps)

        # Causal Map — after the cause is stated, before the fix. Renders
        # only for an established cause over a non-trivial graph, and only
        # under a stated Root Cause section: the assurance grade can pass
        # on graph state alone (validated root, no RootCauseConclusion, no
        # validated Hypothesis row), and a map with no named cause above it
        # would be an unexplained picture.
        if root_cause_stated:
            parts.extend(self._causal_map_block(case, record))

        # A closed case can be rendered as this summary too: a declined
        # close's record still takes the older-shape guard.
        declined = (
            record is not None
            and record.closure.reason == ClosureReason.RESOLUTION_DECLINED
        )
        parts.extend(
            self._fix_and_confirming_evidence(
                case, record, ended="resolved", declined=declined
            )
        )

        # Hypotheses Considered — what the prior section was actually showing,
        # now correctly named. Group by status so the reader sees the
        # validate/refute reasoning at a glance.
        if hypotheses:
            parts.append("## Hypotheses Considered\n")
            buckets: Dict[str, List[Any]] = {
                "validated": [],
                "refuted": [],
                "inconclusive": [],
                "retired": [],
                "other": [],
            }
            for h in hypotheses:
                status = h.state.value if hasattr(h.state, "value") else str(h.state)
                if status in buckets:
                    buckets[status].append(h)
                else:
                    buckets["other"].append(h)

            # RETIRED is its own bucket rather than falling into "Other". A
            # retired hypothesis was set aside, not disproven, and most of them
            # were never linked to any evidence — listing those unlabelled,
            # beside validated and refuted ones and carrying a confidence
            # percentage, reads as a candidate the investigation considered and
            # dispatched. It states more than the record supports.
            bucket_order = [
                ("validated", "Validated"),
                ("refuted", "Refuted"),
                ("inconclusive", "Inconclusive"),
                ("retired", "Set aside without a verdict"),
                ("other", "Other"),
            ]
            for key, label in bucket_order:
                if not buckets[key]:
                    continue
                # Trailing \n on the bold label so the join produces a
                # blank line before the list (required by CommonMark for
                # the bullets to render as a list).
                parts.append(f"**{label}:**\n")
                for h in buckets[key]:
                    # No confidence figure on a hypothesis set aside without a
                    # verdict. Anti-anchoring retirement never touches
                    # likelihood, so the number is the decayed prior — it
                    # reports no evidence, and printing it beside validated and
                    # refuted entries is the overclaim this section exists to
                    # avoid.
                    if key == "retired":
                        line = f"- {h.statement}"
                    else:
                        confidence = getattr(h, "likelihood", 0)
                        line = f"- {h.statement} _(confidence: {confidence:.0%})_"
                    if key == "refuted" and getattr(h, "refutation_reason", None):
                        # Two trailing spaces before \n produce a hard
                        # line break within the same list item.
                        line += f"  \n  Refuted by: {_one_line(h.refutation_reason)}"
                    elif key == "retired" and getattr(h, "retirement_reason", None):
                        line += f"  \n  Set aside: {_one_line(h.retirement_reason)}"
                    parts.append(line)
                parts.append("")
            # Trailing empty already appended per-group; no extra needed here.

        # Timeline
        parts.append("## Timeline\n")
        parts.append(f"- **Created:** {created}")
        parts.append(f"- **Resolved:** {resolved}")
        parts.append(f"- **Duration:** {duration}")
        parts.append(f"- **Turns:** {getattr(case, 'current_turn', 0)}\n")

        return "\n".join(parts)

    @staticmethod
    def _terminal_record(case: Case) -> Optional[CaseOutcome]:
        """The record a terminal write folded, which the report renders the
        case's outcome from (#3140 S4b-1). None when the case has none or no
        terminal write folded it (a fold that raised), logged and counted
        (``_unread``). No derivation stands in for it (ruling Q6)."""
        record = case.progress.outcome
        if record is not None and record.folded_under.is_terminal:
            return record
        ReportGenerationService._unread(case, "no terminal outcome record")
        return None

    @staticmethod
    def _confirmed_rows(
        case: Case, record: Optional[CaseOutcome], declined: bool
    ) -> set:
        """The rows the record holds confirmed; none, logged and counted, for
        a resolution_declined close whose record predates the shape that holds
        them (the release window before ``fm-backfill-case-outcome`` runs).
        ``declined``: the closure summary's bound reason
        (``_bound_closure_reason``, which reads the column only as its
        fallback when the record has no reason), or the resolution summary's
        ``record.closure.reason``."""
        if record is None:
            return set()
        if declined and record.shape < _DECLINED_CONFIRMATION_SHAPE:
            ReportGenerationService._unread(case, "a declined close's older record")
            return set()
        return set(record.resolution.confirmed_row_ids)

    @staticmethod
    def _unread(case: Case, what: str) -> None:
        """Log with the case id, and count on ``{at="read"}``, a report that
        meets ``what`` instead of the record it reads."""
        logger.warning(f"Case {case.case_id}: {what} to report from")
        try:
            from faultmaven.core.investigation.lifecycle_metrics import (
                case_outcome_write_failures_total,
            )

            case_outcome_write_failures_total.labels(at=WritePoint.READ).inc()
        except Exception:  # noqa: BLE001 — a metrics error never fails a report
            logger.exception("case_outcome_write_failures_total not counted")

    def _fix_section(
        self,
        case: Case,
        record: Optional[CaseOutcome],
        ended: str,
        *,
        outstanding: bool = False,
        ran_only: bool = False,
    ) -> List[str]:
        """Solution Applied, the fixes the user executed (``_fix_entries``),
        and Proposed Solution, the standing proposal, rendered only while the
        permanent fix is outstanding: beside an executed SOLUTION it
        restates it. ``outstanding``: the case closed unresolved, so an
        executed SOLUTION did not settle it, and a fix on offer beside it is
        stated too (#3653); a ``Solution`` no action matches may restate the
        executed one in other words (fm#1091), and is not. ``ran_only``: no
        proposal is stated."""
        entries = self._fix_entries(case, record)
        if entries is None:
            return [] if ran_only else self._unattributed(case, record)
        applied, proposed, permanent = (
            entries.applied,
            entries.proposed,
            entries.permanent,
        )
        if permanent:
            proposed = entries.offered if outstanding else []
        parts: List[str] = []
        if applied:
            parts.append("## Solution Applied\n")
            for i, (action, sol) in enumerate(applied, 1):
                parts.extend(self._entry_block(action, sol, i))
        if proposed and not ran_only:
            parts.append("## Proposed Solution\n")
            parts.append(
                "_The permanent fix below was proposed but not recorded as "
                "executed._\n"
                if applied
                else self._standing_note(record, ended)
            )
            for i, sol in enumerate(proposed, 1):
                parts.extend(self._format_solution_block(sol, i))
        return parts

    @staticmethod
    def _standing_note(record: CaseOutcome, ended: str) -> str:
        """The note on a standing proposal when no fix ran: beside a window-0
        attempt seen to succeed or relapse, what was seen before any fix, in
        the ruled window copy (#3140 S4c-2b, Q4)."""
        w = next((a.window for a in record.attempts if a.action_id is None), None)
        seen = {
            FixWindowState.SUCCEEDED: "the cause and the problem were both seen gone",
            FixWindowState.FAILED: "the problem was seen gone, then seen again "
            f"(turn {getattr(w, 'failure_turn', None)})",
        }.get(getattr(w, "state", None))
        if seen is None:
            return (
                "_No fix was recorded as executed; this was the standing "
                f"proposal when the case {ended}._\n"
            )
        return (
            "_No proposed fix was recorded as executed; before any fix was "
            f"carried out in the case, {seen}. This was the standing proposal "
            f"when the case {ended}._\n"
        )

    def _mitigation_status(
        self, case: Case, record: Optional[CaseOutcome], reason: Optional[str]
    ) -> List[str]:
        """Mitigation Status, when a mitigation was accepted (the "stop the
        bleeding" move) or one is pending (#3140 S4c-2b, Q1/Q2): what the
        record holds about it, composed from its ``mitigation``
        (``mitigation_line``, #2100, #3140 S4c-2a: its current disposition,
        not its relief and persistence history, #3119), or, with none
        accepted, that none was recorded as executed; then the fixes applied
        and, under one label, the pending mitigations and the fixes still
        proposed (``_fix_entries``), each content once. A false alarm's
        problem was not present, so its section names no relief. With no
        record, or no ProposedAction, the solutions as proposed
        (``_unattributed``). A resolution_declined close rendered its fixes
        above. ``reason``: the summary's closure reason
        (``_bound_closure_reason``)."""
        # Function-local import, as the report's other core.investigation
        # reads (``_unread``'s metrics) are.
        from faultmaven.core.investigation.narration.offers import (
            mitigation_line,
            mitigation_sentence,
        )

        if reason == ClosureReason.RESOLUTION_DECLINED:
            return []
        entries = self._fix_entries(case, record)
        was_mitigated = record is not None and record.mitigation is not None
        parts: List[str] = []
        stop_gap = entries is not None and (entries.mitigated or entries.mitigations)
        if was_mitigated or stop_gap:
            false_alarm = reason == ClosureReason.CLOSED_FALSE_ALARM
            found = entries or _FixEntries([], [], [], False, False)
            applied, mitigated = found.applied, found.mitigated
            # A false alarm's problem was never present: nothing is left to
            # propose, so it states what ran alone (#3653).
            proposed = [] if false_alarm else found.proposed
            mitigations = [] if false_alarm else found.mitigations
            line = (
                mitigation_line(record.mitigation)
                if was_mitigated and not false_alarm
                else None
            )
            listed = {action_content_key(a) for a, _ in applied}
            pending = []
            for action, sol in [*mitigations, *((None, s) for s in proposed)]:
                key = (
                    solution_content_key(sol)
                    if action is None
                    else action_content_key(action)
                )
                if key is None or key not in listed:
                    listed.add(key)
                    pending.append((action, sol))
            if line or applied or pending:
                parts.append("## Mitigation Status\n")
            if parts and not was_mitigated and not mitigated:
                parts.append("No mitigation was recorded as executed.\n")
            if line:
                parts.append(f"{mitigation_sentence(line)}\n")
            for i, (action, sol) in enumerate(applied, 1):
                parts.extend(self._entry_block(action, sol, i))
            if pending:
                parts.append("**Proposed, not recorded as executed:**\n")
            for i, (action, sol) in enumerate(pending, 1):
                parts.extend(self._entry_block(action, sol, i))
        if (
            entries is None
            and (was_mitigated or record is None)
            and reason != ClosureReason.CLOSED_FALSE_ALARM
        ):
            parts.extend(self._unattributed(case, record))
        return parts

    def _unregistered_fixes(
        self, case: Case, record: Optional[CaseOutcome], *, ran_only: bool
    ) -> List[str]:
        """What the fix sections leave out because it registered as no fix
        (#3653): the changes the user reported carrying out, and, unless
        ``ran_only``, the fixes suggested before their cause was established.
        On an insufficient-evidence close they are usually the only fix the
        case has."""
        entries = self._fix_entries(case, record)
        if entries is None:
            return []
        parts: List[str] = []
        if entries.reported:
            parts.append("## Changes Reported\n")
            parts.append(
                "_The user reported carrying these out. They were not registered "
                "as a fix or a mitigation._\n"
            )
            for i, (action, sol) in enumerate(entries.reported, 1):
                parts.extend(self._entry_block(action, sol, i))
                parts.append(f"_Reported at turn {action.reported_done_in_turn}._\n")
        if entries.held and not ran_only:
            parts.append("## Fixes Suggested, Cause Not Established\n")
            parts.append(
                "_These were not recorded as executed. Their root cause was not "
                "established when they were suggested._\n"
            )
            for i, (action, sol) in enumerate(entries.held, 1):
                parts.extend(self._entry_block(action, sol, i))
        return parts

    def _fix_and_confirming_evidence(
        self,
        case: Case,
        record: Optional[CaseOutcome],
        *,
        ended: str,
        declined: bool,
    ) -> List[str]:
        """The fix and the evidence that confirmed it: the resolution summary's
        Solution Applied (or Proposed Solution) and Confirming Evidence
        sections. Also rendered for a close the user chose over a confirmed
        resolution (``resolution_declined``, #2360), so that report names the
        fix it says was confirmed. ``record``: the case's terminal record
        (``_terminal_record``). ``ended`` is the terminal state's verb.
        ``declined``, required: a resolution_declined close, from the closure
        summary's bound reason (``_bound_closure_reason``) or the resolution
        summary's ``record.closure.reason``.
        """
        rcc = case.root_cause_conclusion
        evidence_items = case.evidence or []
        parts = self._fix_section(case, record, ended)

        # Confirming Evidence — cite the evidence that grounded the conclusion,
        # not a bare count. Prefer the explicit evidence_basis on the
        # root cause conclusion; otherwise show evidence tagged with the
        # claim-anchored categories that prove cause or solution.
        cited_ids: List[str] = []
        if rcc and getattr(rcc, "evidence_basis", None):
            cited_ids = list(rcc.evidence_basis)

        # INV-30 polarity guard on BOTH branches (the evidence_basis list is
        # LLM-authored and can cite anything): an absence row renders as
        # "confirming" only when the record holds it confirmed
        # (``resolution.confirmed_row_ids``, #3140 S4b-1): the cause leg
        # beside a problem leg, and the rows the confirm-stamp recorded, as
        # the resolution, or the close that declined it, minted them.
        # Engine-authored M6 rows are failed-fix DISCONFIRMATIONS and are
        # never on it. With no record, or a declined close's record older
        # than the shape that holds its rows, no absence row qualifies.
        qualified_absence_ids = self._confirmed_rows(case, record, declined)

        def _confirming_polarity(ev) -> bool:
            if getattr(getattr(ev, "category", None), "value", None) != (
                "causal_absence_evidence"
            ):
                return True
            return getattr(ev, "evidence_id", None) in qualified_absence_ids

        cited: List = []
        if cited_ids:
            ev_by_id = {getattr(ev, "evidence_id", ""): ev for ev in evidence_items}
            cited = [
                ev_by_id[i]
                for i in cited_ids
                if i in ev_by_id and _confirming_polarity(ev_by_id[i])
            ]
        if not cited:
            # Category fallback — also taken when the polarity filter emptied
            # the cited list (an LLM-authored evidence_basis can cite ONLY
            # disqualified absence rows; the section must then fall back to
            # the tagged rows rather than silently vanish).
            cited = [
                ev
                for ev in evidence_items
                if hasattr(getattr(ev, "category", None), "value")
                # Confirming evidence = the cause (causal_evidence) plus the
                # "fix worked at the cause level" signal (causal_absence_evidence,
                # which supersedes the removed legacy ``solution_evidence``).
                and ev.category.value in ("causal_evidence", "causal_absence_evidence")
                and _confirming_polarity(ev)
            ]

        if cited:
            parts.append("## Confirming Evidence\n")
            for ev in cited:
                parts.append(self._evidence_citation_line(case, ev))
            # Note any remaining evidence not cited here.
            remaining = max(0, len(evidence_items) - len(cited))
            if remaining > 0:
                parts.append(
                    f"\n_{remaining} additional evidence item"
                    f"{'s' if remaining != 1 else ''} collected during "
                    f"investigation (see the Evidence tab)._"
                )
            parts.append("")

        return parts

    async def _generate_closure_summary(
        self, case: Case, context: Dict[str, Any]
    ) -> str:
        """Generate closure summary for CLOSED cases.

        Content structure per investigation-lifecycle-logic.md §4.5.0:
        - The H1 and the case's title, then the Problem Statement, with its
          status at close (``_problem_statement_section``)
        - Investigation State (milestone/evidence/hypothesis counts)
        - Closure Reason (with human label)
        - Solution Applied and Confirming Evidence (resolution_declined: the
          confirmed fix, rendered as the resolution summary renders it)
        - Leading Hypotheses (top 5 by confidence)
        - Mitigation Status (when a mitigation was accepted, or one is
          pending): the line composed from the record's ``mitigation`` (with
          none accepted, "No mitigation was recorded as executed."), then the
          fixes applied, and the pending mitigations and the fixes proposed
          (``_fix_entries``)
        - Solution Applied and Proposed Solution (with no Mitigation Status,
          whatever the reason, #3653): the fixes that ran and the one still
          proposed, marked as not recorded as executed; for a false alarm only
          those that ran (``_fix_section``)
        - Changes Reported and Fixes Suggested, Cause Not Established (not for
          a declined close): what registered as no fix (``_unregistered_fixes``)
        - Timeline
        - Recommendation (closed_insufficient_evidence: where to restart;
          closed_restatement_held: name the mechanism, do not gather more)

        The milestones and the mitigation (whether one was accepted, and its
        line) are read from the terminal record (``_terminal_record``, #3140 S4b-1); the
        closure reason from it too, else from its column, the record's input
        (``_bound_closure_reason``, S4c-1), for every section. A
        closed_insufficient_evidence close whose record identified a cause
        (#2419) says so in its Data Boundary and Recommendation. With no record, or
        no ProposedAction, the summary lists the solutions as proposed
        (``_unattributed``; a declined close, under its fix).

        No Causal Map here — the map is a resolution-summary section only
        (product decision): a closed case's graph reads as a conclusion
        the case never reached.
        """
        title = case.title or "Untitled Case"
        created = to_json_compatible(case.created_at) if case.created_at else "Unknown"
        closed = to_json_compatible(case.closed_at) if case.closed_at else "Unknown"
        duration = context.get("duration", "Unknown")
        closure_reason_raw = getattr(case, "closure_reason", None)

        hypotheses = self._list_hypotheses(case)
        evidence_items = case.evidence or []
        record = self._terminal_record(case)
        reason = self._bound_closure_reason(case, record, closure_reason_raw)
        declined = reason == ClosureReason.RESOLUTION_DECLINED
        identified = self._identified_unconfirmed(record, reason)
        gone = self._changed_then_gone(record, reason)
        # The list the close prompt counts (#2100), as the record holds it.
        milestones = list(record.milestones_shown) if record is not None else []

        parts = [
            "# Closure Summary\n",
            f"**Case:** {title}\n",
            *self._problem_statement_section(case, record),
        ]

        # Investigation State — how far diagnosis progressed
        parts.append("## Investigation State\n")
        if record is None:
            parts.append(
                "The case's outcome record was unavailable when this summary "
                "was written, so the milestones the case reached, if any, are "
                "not listed."
            )
        elif milestones:
            parts.append(
                f"{len(milestones)} milestone"
                f"{'s' if len(milestones) != 1 else ''} reached: "
                + ", ".join(m.replace("_", " ") for m in milestones)
                + "."
            )
        else:
            parts.append("No investigation milestones were reached.")
        evidence_noun = "item" if len(evidence_items) == 1 else "items"
        hypothesis_noun = "hypothesis" if len(hypotheses) == 1 else "hypotheses"
        parts.append(
            f"\n{len(evidence_items)} evidence {evidence_noun} collected. "
            f"{len(hypotheses)} {hypothesis_noun} explored.\n"
        )

        # Closure Reason — human label, not raw enum
        parts.append("## Closure Reason\n")
        parts.append(f"{self._format_closure_reason_label(reason)}\n")

        # Data Boundary — the durable capture for insufficient-evidence closes.
        # The residual candidates + the specific unmet (unobtainable) need are the
        # honest partial: what could NOT be resolved, and why. This is the
        # flywheel/calibration signal (§5.4); it is rendered from persisted case
        # state, so no separate snapshot column is needed.
        if reason == ClosureReason.CLOSED_FALSE_ALARM:
            parts.extend(self._false_alarm_finding_block(case))
        elif reason == ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE and gone:
            # #3382: an action was reported carried out and the problem went;
            # not "resuming can resolve this".
            from faultmaven.core.investigation.narration.replies import (
                changed_then_gone_text,
            )

            parts.extend(
                [
                    "## Data Boundary — Why This Remains Unresolved\n",
                    f"{changed_then_gone_text(gone)}\n",
                ]
            )
        elif reason == ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE:
            parts.extend(
                self._insufficient_evidence_boundary_block(
                    case, hypotheses, identified=identified
                )
            )
        # #1195: the same capture obligation, the opposite finding. Without its
        # own block a restatement-held close would render no boundary section at
        # all — silent where the case it replaced was merely wrong, which is the
        # failure mode this whole fix exists to avoid.
        elif reason == ClosureReason.CLOSED_RESTATEMENT_HELD:
            parts.extend(self._restatement_held_boundary_block(case, hypotheses))
        # #2360: the report says the fix was confirmed, so it names the fix and
        # what confirmed it.
        elif declined:
            parts.extend(
                self._fix_and_confirming_evidence(
                    case, record, ended="closed", declined=True
                )
            )

        # Leading Hypotheses — top hypotheses at time of closure
        if hypotheses:
            parts.append("## Leading Hypotheses\n")
            sorted_hyps = sorted(
                hypotheses,
                key=lambda h: getattr(h, "likelihood", 0),
                reverse=True,
            )
            for h in sorted_hyps[:5]:
                status_str = (
                    h.state.value if hasattr(h.state, "value") else str(h.state)
                )
                # Same rule as "Hypotheses Considered": a retired hypothesis
                # carries a decayed prior, not a measured confidence.
                if status_str == "retired":
                    # Carry the reason here too. CLOSED cases are where most
                    # retirements land, and this is their only hypothesis
                    # section — without it the never-grounded / stalled /
                    # undetermined distinction is invisible in exactly the
                    # report that matters most.
                    line = f"- **{h.statement}** — set aside without a verdict"
                    if getattr(h, "retirement_reason", None):
                        line += f"  \n  Set aside: {_one_line(h.retirement_reason)}"
                    parts.append(line)
                else:
                    parts.append(
                        f"- **{h.statement}** — {status_str} "
                        f"(confidence: {getattr(h, 'likelihood', 0):.0%})"
                    )
            parts.append("")

        # What the record holds decides, not the reason the case closed on
        # (#3653): a fix that ran or was proposed is stated on every close.
        # Mitigation Status lists the fixes too, so the fix section stands in
        # for it, never beside it; a declined close rendered its fixes above.
        # The problem of a false alarm was never present, so nothing is left to
        # fix: it states what ran alone.
        ran_only = reason == ClosureReason.CLOSED_FALSE_ALARM
        fixes = self._mitigation_status(case, record, reason)
        if not fixes and not declined:
            fixes = self._fix_section(
                case, record, "closed", outstanding=True, ran_only=ran_only
            )
        parts.extend(fixes)
        if not declined:
            parts.extend(self._unregistered_fixes(case, record, ran_only=ran_only))

        # Timeline
        parts.append("## Timeline\n")
        parts.append(f"- **Created:** {created}")
        parts.append(f"- **Closed:** {closed}")
        parts.append(f"- **Duration:** {duration}")
        parts.append(f"- **Turns:** {getattr(case, 'current_turn', 0)}\n")

        # Recommendation — fires when investigation ran but didn't conclude.
        # The prior "escalated"/"abandoned" guard was dead code: those
        # values are not closure reasons.
        # Two closes leave an open lead worth naming, and they need OPPOSITE
        # advice: insufficient-evidence has a lead worth resuming from, while a
        # restatement-held close has the lead already and needs it STATED (#1195
        # — pointing that follow-up at "start from the most promising lead"
        # repeats the move that did not work). A deferred fix, an unreachable
        # cause, and a sufficient mitigation each already carry their own next
        # step, so a "start here next time" block would misdescribe them.
        if reason == ClosureReason.CLOSED_FALSE_ALARM:
            parts.append("## Recommendation\n")
            parts.append(
                "Review the signal that raised this report — the alert "
                "threshold, the dashboard query, or the system it was read "
                "from — so it does not raise the same false alarm again.\n"
            )
        elif reason == ClosureReason.CLOSED_RESTATEMENT_HELD:
            # #1195: the lead is not in doubt here — its WORDING is. Pointing a
            # follow-up at "start from the most promising lead" would repeat the
            # move that did not work.
            parts.append("## Recommendation\n")
            parts.append(
                "A follow-up should begin by naming the mechanism behind the "
                "leading explanation — what specifically was misconfigured, "
                "exhausted, or failing — rather than by gathering more data.\n"
            )
        elif identified:
            # #2419: the cause is on record; what is missing is a confirmed fix.
            parts.append("## Recommendation\n")
            parts.append(f"{_IDENTIFIED_FOLLOW_UP}\n")
        elif gone:
            # #3382: the problem went after the change; what is open is how
            # the state came to be.
            parts.append("## Recommendation\n")
            parts.append(f"{_CHANGED_THEN_GONE_FOLLOW_UP}\n")
        elif reason == ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE:
            parts.append("## Recommendation\n")
            # Only a hypothesis still in play can be a lead. REFUTED ones are
            # disproven and RETIRED ones were set aside without a verdict —
            # most of those were never linked to any evidence, so naming one as
            # "the most promising lead" would send a follow-up to a candidate
            # this investigation never tested. Same population as
            # ``_insufficient_evidence_boundary_block``'s residual candidates.
            live = [
                h
                for h in hypotheses
                if (h.state.value if hasattr(h.state, "value") else str(h.state))
                not in ("refuted", "retired")
            ]
            if live:
                top_hyp = max(live, key=lambda h: getattr(h, "likelihood", 0))
                parts.append(
                    f"The most promising lead at time of closure was: "
                    f"**{top_hyp.statement}**. A follow-up investigation "
                    f"should start there.\n"
                )
            elif hypotheses:
                parts.append(
                    "Every hypothesis raised was either disproven or set aside "
                    "without a verdict, so no lead survives to resume from. A "
                    "follow-up should start from the evidence, not from these "
                    "candidates.\n"
                )
            else:
                parts.append(
                    "No hypotheses were formulated. A fresh investigation "
                    "may be needed.\n"
                )

        return "\n".join(parts)

    def _extract_case_context(self, case: Case) -> Dict[str, Any]:
        """Extract relevant context from case for report generation."""
        context = {
            "title": case.title,
            "description": case.description,
            "status": case.state.value,
            "created_at": (
                to_json_compatible(case.created_at) if case.created_at else None
            ),
            "resolved_at": (
                to_json_compatible(case.resolved_at) if case.resolved_at else None
            ),
            "duration": self._calculate_duration(case),
            "message_count": case.message_count,
        }

        return context

    def _calculate_duration(self, case: Case) -> str:
        """Calculate case duration in human-readable format."""
        end_time = case.resolved_at or case.closed_at
        if end_time and case.created_at:
            duration = (end_time - case.created_at).total_seconds()
            hours = duration / 3600
            if hours < 1:
                return f"{int(hours * 60)} minutes"
            elif hours < 24:
                return f"{hours:.1f} hours"
            else:
                days = hours / 24
                return f"{days:.1f} days"
        return "Unknown"

    def _validate_case_for_report_generation(self, case: Case) -> None:
        """Validate case is in valid state for report generation."""
        valid_states = [CaseState.RESOLVED, CaseState.CLOSED]

        if case.state not in valid_states:
            raise ValidationException(
                "invalid_case_state",
                f"Cannot generate reports from {case.state.value} state. Case must be resolved or closed first.",
            )
