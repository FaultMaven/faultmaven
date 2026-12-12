"""Progress Monitor for Investigation Engine

Tracks investigation progress per stage and surfaces milestone dependencies
to the user when progress stalls.

Design Philosophy:
- The agent follows behavioral rules every turn. It should not be the reason
  for stalled investigations.
- When progress stalls, make the situation visible: what milestone is pending,
  what evidence would advance it, and (from the agent) what that means for
  this specific case.
- Influence the user through visibility, not steering. Like a light: it draws
  attention and lets you see what's there.
- Never detect or judge user behavior. The user controls the conversation.

Two Modes:
- Silent (default): progress tracked internally, nothing extra surfaced.
- Transparent: activated after N investigative turns without a milestone
  completing. The agent provides case-specific guidance on what's needed.

Agent State Repair Patterns (checked while in transparent mode):
1. HYPOTHESIS_ANCHORING - Same hypothesis category tested repeatedly
2. HYPOTHESIS_DEADLOCK - All hypotheses inconclusive
3. EXHAUSTED - Broad diagnostic coverage, no convergence
4. FIX_FAILURE_CYCLE - Multiple fix attempts applied and failed
5. ACTION_LOOP - Agent repeating identical execution paths

Design Reference:
- docs/architecture/investigation-engine/progress-transparency.md
- docs/architecture/investigation-engine/agent-behavioral-rules.md

Usage:
    monitor = ProgressMonitor()
    result = monitor.check_progress(case)
    if result:
        # result.prompt_injection -> inject into system_feedback
        # result.repair_type -> specific repair pattern detected (if any)
"""

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional

from faultmaven.core.investigation.causal_graph.projection import (
    origin_declared_root_ids,
    standing_hypotheses,
)
from faultmaven.core.investigation.causal_graph.queries import is_chain_root_validated
from faultmaven.core.investigation.cause_assurance import (
    FIX_FAILED,
    FIX_SUCCEEDED,
    SUBJECT_PROBLEM,
    carried_fix_windows,
    origin_open_pool_root_ids,
    subject_index,
)
from faultmaven.core.investigation.exhaustion_thresholds import (
    EXHAUSTION_MIN_REFUTED,
    EXHAUSTION_MIN_TURNS,
    EXHAUSTION_STALL_THRESHOLD,
    WORK_GATE_MIN_CATEGORIES,
    WORK_GATE_MIN_EVIDENCE,
)
from faultmaven.modules.case.contracts import (
    NON_INVESTIGATIVE_OUTCOMES,
    Case,
    CaseState,
    EvidenceCategory,
    HypothesisState,
    InvestigationActionType,
    InvestigationStage,
    is_workaround_downgrade,
)

logger = logging.getLogger(__name__)


#: The held-open note for a root whose origin is declared unknown (#3382):
#: never asked for provenance again, and how to withdraw the declaration.
ORIGIN_DECLARED_LINE = (
    "A validated root's origin is declared unknown (root_origin_why "
    "origin_unknown): do not ask how its state came to be again. The root "
    "cause stays unidentified; if a row later shows a mechanism that produces "
    "it again, re-root onto that mechanism or send root_origin_why "
    "mechanism_shown"
)
#: Appended while the confirmation pool is that root's leg.
ORIGIN_OPEN_CLAUSE = (
    ". A fix of it is confirmed by re-checking one of its own state rows after "
    "the fix"
)


def _changed_then_problem_gone(case: Case, root: Any) -> bool:
    """A fix of ``root`` is on record as carried out, and the reported
    problem's latest reading since is gone (#3382). A fix: a SOLUTION, or a
    fix M5 downgraded to a DIAGNOSTIC (not a workaround), proposed since the
    root was posited, accepted or reported done, targeting it or naming no
    target. A read, a mitigation, or a change before the root existed is no
    fix of it; a problem seen again after the fix is no problem gone."""
    turns = [
        min(t for t in (a.accepted_in_turn, a.reported_done_in_turn) if t is not None)
        for a in case.proposed_actions or []
        if (a.accepted_in_turn is not None or a.reported_done_in_turn is not None)
        and (
            a.action_type == InvestigationActionType.SOLUTION
            or (
                a.action_type == InvestigationActionType.DIAGNOSTIC
                and a.downgrade_reason
                and not is_workaround_downgrade(a)
            )
        )
        and a.proposed_in_turn >= root.root_first_attached_turn
        and (not a.target_ids or root.node_id in a.target_ids)
    ]
    if not turns:
        return False
    subjects = subject_index(case)
    readings = [
        e
        for e in case.evidence or []
        if subjects.subject(e) == SUBJECT_PROBLEM and subjects.observed(e) >= min(turns)
    ]
    if not readings:
        return False
    # Gone only if nothing at the latest observed turn shows it present.
    last = max(subjects.observed(e) for e in readings)
    return all(
        e.category == EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
        for e in readings
        if subjects.observed(e) == last
    )


def _failed_attempts(windows) -> int:
    """The FAILED windows of recorded fixes: window 0 (no dated fix) is not
    one (#2501)."""
    return sum(
        1
        for window in windows
        if window.fix_turn is not None and window.state == FIX_FAILED
    )


# Hypothesis states that count as a "spent" theory — one that was pursued and is
# no longer standing — for exhaustion/anchoring work-gates. RETIRED is included
# alongside REFUTED/INCONCLUSIVE (#695 Defect A): removing the flat-likelihood
# REFUTED transition means a decaying disproven theory now retires at
# ``likelihood < 0.3`` (``check_state_transition``) before it could ever land
# REFUTED, so a spent theory that used to be counted here as REFUTED now lands
# RETIRED. Counting RETIRED keeps the exhaustion/anchoring tallies whole.
# Single-sourced here so every consumer shares one definition, as the standing
# states are in ``cause_assurance.STANDING_HYP_STATES``. NOT the deadlock
# signal, which is specifically "all still INCONCLUSIVE" (untouched).
_SPENT_HYP_STATES = (
    HypothesisState.REFUTED,
    HypothesisState.INCONCLUSIVE,
    HypothesisState.RETIRED,
)


# =============================================================================
# Stage-Gate Milestones (trigger stage transitions)
# =============================================================================
#
# These milestones drive stage transitions (per
# docs/architecture/investigation-engine/evidence-driven-investigation-framework.md §3).
# When any of them fires in a turn, the stage changes. Because they are also
# included in TurnProgress.milestones_completed, the investigative-turn counter
# resets on stage transitions through the general milestone-reset path — the
# counter is effectively "turns since the last milestone OR stage change,"
# matching progress-transparency.md §Transitions.
STAGE_GATE_MILESTONES: frozenset[str] = frozenset(
    {
        "mitigation_accepted",
        "mitigation_verified",
        # A disposition leaves MITIGATION too (#2100).
        "mitigation_disposed",
        "solution_accepted",
        "solution_verified",
    }
)


# =============================================================================
# Milestone Dependency Map (static)
# =============================================================================

MILESTONE_DEPENDENCIES: Dict[str, Dict[str, str]] = {
    "symptom_verified": {
        "stage": "DIAGNOSIS",
        "description": "Verify the reported symptoms with evidence",
        "needs": "Evidence showing error patterns, symptoms, or anomalies (logs, error reports, metrics)",
    },
    "root_cause_identified": {
        "stage": "DIAGNOSIS",
        "description": "Validate a hypothesis with supporting causal evidence",
        "needs": "Validated hypothesis with supporting causal evidence",
    },
    "solution_proposed": {
        "stage": "DIAGNOSIS",
        "description": "Propose a concrete fix based on identified root cause",
        "needs": "Sufficient confidence in root cause to propose a concrete fix",
    },
    "mitigation_verified": {
        "stage": "MITIGATION",
        "description": (
            "The problem observed relieved after the temporary fix, or the user "
            "declares it stable"
        ),
        "needs": (
            "A post-mitigation re-check bound to the problem (rechecks), or the "
            "user's declaration (mitigation_disposition)"
        ),
    },
    "solution_verified": {
        "stage": "TREATMENT",
        "description": "Verify that the permanent fix resolved the issue",
        "needs": "User confirmation that permanent fix resolved the issue",
    },
}


# =============================================================================
# Enums and Data Classes
# =============================================================================


class RepairType(str, Enum):
    """Agent state repair patterns detected during transparent mode."""

    HYPOTHESIS_ANCHORING = "hypothesis_anchoring"
    HYPOTHESIS_DEADLOCK = "hypothesis_deadlock"
    EXHAUSTED = "exhausted"
    FIX_FAILURE_CYCLE = "fix_failure_cycle"
    ACTION_LOOP = "action_loop"


@dataclass
class ProgressCheckResult:
    """Result of a progress check.

    Returned by ProgressMonitor.check_progress() when the investigation
    needs attention (transparent mode activated or repair pattern detected).
    Returns None when progress is normal (silent mode).
    """

    transparent_mode: bool
    pending_milestone: Optional[str] = None
    milestone_description: Optional[str] = None
    milestone_needs: Optional[str] = None
    repair_type: Optional[RepairType] = None
    repair_action: Optional[str] = None
    repair_message: Optional[str] = None
    prompt_injection: Optional[str] = None


@dataclass
class RepairAction:
    """Structural action taken to repair agent state."""

    repair_type: RepairType
    action: str
    message: str
    prompt_injection: str


# =============================================================================
# Progress Monitor
# =============================================================================


class ProgressMonitor:
    """
    Tracks investigation progress per stage and surfaces milestone
    dependencies when progress stalls.

    Two responsibilities:
    1. Progress transparency: detect when investigative turns pass without
       milestone advancement and build case-aware prompt injection.
    2. Agent state repair: detect specific internal failure patterns
       (deadlock, anchoring, etc.) and take structural action.
    """

    def __init__(
        self,
        transparency_threshold: int = 5,
        category_anchoring_threshold: int = 4,
        action_loop_threshold: int = 5,
        exhaustion_min_turns: int = EXHAUSTION_MIN_TURNS,
        exhaustion_stall_threshold: int = EXHAUSTION_STALL_THRESHOLD,
        fix_failure_threshold: int = 2,
    ):
        """
        Initialize progress monitor with thresholds.

        Args:
            transparency_threshold: Investigative turns without milestone
                progress before transparent mode activates (default 5)
            category_anchoring_threshold: Failed hypotheses in same category
                before ANCHORING fires (default 4)
            action_loop_threshold: Turns with identical structural output
                before ACTION_LOOP fires (default 5)
            exhaustion_min_turns: Minimum total turns before EXHAUSTED
                can fire (default 8)
            exhaustion_stall_threshold: Turns without progress needed for
                exhaustion (default 5)
            fix_failure_threshold: Failed fix windows (SOLUTION), or
                accepted-but-unverified mitigations, before FIX_FAILURE_CYCLE
                fires (default 2)
        """
        self.transparency_threshold = transparency_threshold
        self.category_anchoring_threshold = category_anchoring_threshold
        self.action_loop_threshold = action_loop_threshold
        self.exhaustion_min_turns = exhaustion_min_turns
        self.exhaustion_stall_threshold = exhaustion_stall_threshold
        self.fix_failure_threshold = fix_failure_threshold

    # =========================================================================
    # Main Entry Point
    # =========================================================================

    def check_progress(self, case: Case) -> Optional[ProgressCheckResult]:
        """
        Check investigation progress and determine if transparency is needed.

        Called after each turn is processed. Returns None if progress is
        normal (silent mode). Returns a ProgressCheckResult if transparent
        mode should activate.

        Args:
            case: Current investigation case

        Returns:
            ProgressCheckResult if transparent mode should activate, None otherwise
        """
        # Only during active investigation
        if case.state != CaseState.INVESTIGATING:
            return None

        # Compute transparency state from turn history (stateless — no
        # persistence needed, fully reconstructable each turn)
        investigative_turns = self._count_investigative_turns_since_milestone(case)

        if investigative_turns < self.transparency_threshold:
            return None

        # Transparent mode — find pending milestone and check for repair patterns
        stage = case.current_stage or InvestigationStage.DIAGNOSIS
        pending = self._find_pending_milestone(case, stage)

        if not pending:
            return None

        milestone_name, milestone_info = pending

        # Check for repair patterns (only in transparent mode)
        repair = self._check_repair_patterns(case, stage)

        # Build the prompt injection
        prompt_injection = self._build_prompt_injection(
            stage=stage,
            milestone_name=milestone_name,
            milestone_info=milestone_info,
            investigative_turns=investigative_turns,
            repair=repair,
            pending_text=self._held_open_pending_text(case, milestone_name),
        )

        result = ProgressCheckResult(
            transparent_mode=True,
            pending_milestone=milestone_name,
            milestone_description=milestone_info["description"],
            milestone_needs=milestone_info["needs"],
            prompt_injection=prompt_injection,
        )

        if repair:
            result.repair_type = repair.repair_type
            result.repair_action = repair.action
            result.repair_message = repair.message

        return result

    # =========================================================================
    # Investigative Turn Counter
    # =========================================================================

    def _count_investigative_turns_since_milestone(self, case: Case) -> int:
        """
        Count investigative turns since the last milestone was completed.

        An investigative turn is one where:
        - The user submitted data (evidence was added), OR
        - The agent executed diagnostic tools (outcome is not 'conversation')

        Conversational turns (questions, off-topic chat) are excluded.

        **Stage-scoping:** The counter resets on any entry in
        ``milestones_completed``. This includes both progress milestones (e.g.,
        ``symptom_verified``) AND stage-gate milestones
        (``STAGE_GATE_MILESTONES``: ``mitigation_accepted``,
        ``mitigation_verified``, ``mitigation_disposed``, ``solution_accepted``,
        ``solution_verified``).
        Since stage transitions are always driven by a stage-gate milestone in
        the same turn, a stage transition always resets the counter. This
        matches progress-transparency.md §Transitions ("A stage transition
        resets the counter. A milestone completion in the current stage turns
        the light off") — the two clauses describe the same mechanism from
        different angles.

        Args:
            case: Current investigation case

        Returns:
            Number of investigative turns since last milestone completion
        """
        if not case.turn_history:
            return 0

        count = 0
        for turn in reversed(case.turn_history):
            # Reset on any milestone — progress OR stage-gate. Stage
            # transitions come through here because STAGE_GATE_MILESTONES
            # are recorded in turn.milestones_completed when they fire.
            if turn.milestones_completed:
                break

            # Count as investigative if evidence was added or agent did
            # diagnostic work (anything other than pure conversation). SKIPPED
            # is a synthetic recovery placeholder, not real work — never count it.
            is_investigative = not turn.is_skipped and (
                bool(turn.evidence_added)
                or (
                    turn.outcome
                    and turn.outcome.value not in NON_INVESTIGATIVE_OUTCOMES
                )
            )

            if is_investigative:
                count += 1

        return count

    # =========================================================================
    # Pending Milestone Detection
    # =========================================================================

    def _find_pending_milestone(
        self, case: Case, stage: InvestigationStage
    ) -> Optional[tuple]:
        """
        Find the next pending milestone for the current stage.

        Returns the first milestone in the dependency map that:
        - Belongs to the current stage
        - Has not been completed

        Args:
            case: Current investigation case
            stage: Current investigation stage

        Returns:
            Tuple of (milestone_name, milestone_info) or None
        """
        if not case.progress:
            return None

        stage_name = stage.value.upper()

        # Completion is read from the canonical ``completed_milestones`` property,
        # NOT ``getattr(progress, milestone_name)``. INV-35 removed the
        # ``root_cause_identified`` boolean (identification is engine-derived from
        # ``cause_state``) and ``mitigation_verified`` lives on the mitigation
        # record — so a plain getattr returns None for those and reports them
        # perpetually pending, stalling post-symptom / post-mitigation guidance
        # (#675). ``completed_milestones`` maps every milestone name to its real
        # signal (cause_state, the mitigation record, the bool indicators).
        completed = set(case.progress.completed_milestones)

        for milestone_name, info in MILESTONE_DEPENDENCIES.items():
            if info["stage"] != stage_name:
                continue

            if milestone_name not in completed:
                return (milestone_name, info)

        return None

    # =========================================================================
    # Prompt Injection Builder
    # =========================================================================

    @staticmethod
    def _held_open_pending_text(case: Case, milestone_name: str) -> Optional[str]:
        """What ``root_cause_identified`` is waiting on while a validated root
        is held open (#3048), not another validation: a validated root marked
        ``False`` (a row shows a mechanism, or none yet shows how its state
        came to be: clause b) is offered both routes, a validated root with no
        verdict is asked for one, and a set holding both gets both lines. None for every other case (an unvalidated held
        root included), so the generic description stands. Once a change of
        each such root is carried out and the problem re-checked gone since
        (``_changed_then_problem_gone``), the verdict's why is asked for
        instead: re-root onto a mechanism a row shows, or declare the origin
        unknown (#3382). A root whose origin is declared unknown is told what
        that leaves."""
        if milestone_name != "root_cause_identified":
            return None
        if not getattr(case.progress, "cause_identification_held_open", False):
            return None
        # The flag also holds for an unvalidated root the model marked
        # ``False``: that case keeps the generic text.
        validated = [
            case.causal_nodes[h.root_node_id]
            for h in standing_hypotheses(case)
            if is_chain_root_validated(h, case.causal_nodes)
        ]
        if not validated:
            return None
        # The declaration (#3382): a root whose origin is declared unknown is
        # never asked how its state came to be; while the pool is its leg, the
        # line also says how its fix is confirmed.
        declared = origin_declared_root_ids(case)
        lines = []
        if any(node.node_id in declared for node in validated):
            lines.append(
                ORIGIN_DECLARED_LINE
                + (ORIGIN_OPEN_CLAUSE if origin_open_pool_root_ids(case) else "")
            )
        validated = [node for node in validated if node.node_id not in declared]
        if not validated:
            return "; ".join(lines)
        # A change carried out and the problem re-checked gone since (#3382):
        # asking again for how the state came to be is a push the user may have
        # no answer to, so ask for the verdict's why instead.
        if all(_changed_then_problem_gone(case, n) for n in validated):
            return "; ".join(
                lines
                + [
                    (
                        "A validated root stands, a change was carried out and the "
                        "problem was re-checked gone since: if a row shows a mechanism "
                        "that produces the root's state again, re-root the hypothesis "
                        "onto it; if how the state came to be was asked for and no row "
                        "shows it, send root_is_terminal false with root_origin_why "
                        "origin_unknown, so the fix can be confirmed by re-checking the "
                        "root's state, with the origin stated open"
                    )
                ]
            )
        if any(node.root_terminal is False for node in validated):
            # False has two meanings: a row shows a mechanism, or none yet
            # shows how the state came to be.
            lines.append(
                "A validated root stands and its why-stopping verdict is "
                "false (ROOT-CAUSE TEST, clause b): re-root the hypothesis onto "
                "a mechanism a row shows, or re-send root_is_terminal true "
                "citing the causal_evidence row, recorded since the root was "
                "posited, that shows how its state came to be"
            )
        if any(node.root_terminal is not False for node in validated):
            lines.append(
                "A validated root stands and its why-stopping verdict is "
                "pending: set root_is_terminal true citing the causal_evidence "
                "row, recorded since the root was posited, that shows how its "
                "state came to be, or re-root the hypothesis onto the mechanism "
                "above it"
            )
        return "; ".join(lines)

    def _build_prompt_injection(
        self,
        stage: InvestigationStage,
        milestone_name: str,
        milestone_info: dict,
        investigative_turns: int,
        repair: Optional[RepairAction],
        pending_text: Optional[str] = None,
    ) -> str:
        """
        Build the prompt injection text for transparent mode.

        Combines the progress transparency message with any repair
        pattern prompt injection.

        Args:
            stage: Current investigation stage
            milestone_name: Name of the pending milestone
            milestone_info: Milestone dependency info
            investigative_turns: Number of investigative turns since last milestone
            repair: Repair action if a pattern was detected
            pending_text: What the pending milestone needs, when it differs
                from the milestone's generic description

        Returns:
            Prompt injection text
        """
        parts = []

        # Progress transparency injection
        parts.append(
            f"PROGRESS TRANSPARENCY: The investigation has been in "
            f"{stage.value.upper()} for {investigative_turns} investigative turns "
            f"without reaching the next milestone.\n"
            f"Pending milestone: {milestone_name} — {pending_text or milestone_info['description']}.\n"
            f"In your response, provide case-specific guidance on what evidence "
            f"would advance this milestone. Be concrete: name specific files, "
            f"services, time ranges, or commands based on what you know about "
            f"this case."
        )

        # Repair pattern injection (if detected)
        if repair:
            parts.append(repair.prompt_injection)

        return "\n\n".join(parts)

    # =========================================================================
    # Agent State Repair Patterns
    # =========================================================================

    def _check_repair_patterns(
        self, case: Case, stage: InvestigationStage
    ) -> Optional[RepairAction]:
        """
        Check for agent-internal failure patterns that require structural
        intervention. Only checked while in transparent mode.

        Args:
            case: Current investigation case
            stage: Current investigation stage

        Returns:
            RepairAction if a pattern is detected, None otherwise
        """
        if stage == InvestigationStage.DIAGNOSIS:
            return self._check_diagnosis_repairs(case)
        elif stage == InvestigationStage.MITIGATION:
            return self._check_mitigation_repairs(case)
        elif stage == InvestigationStage.TREATMENT:
            return self._check_treatment_repairs(case)
        return None

    def _check_diagnosis_repairs(self, case: Case) -> Optional[RepairAction]:
        """Check repair patterns relevant to DIAGNOSIS stage."""
        if self._detect_category_anchoring(case):
            return self._repair_anchoring(case)

        if self._detect_hypothesis_deadlock(case):
            return self._repair_deadlock(case)

        if self._detect_exhaustion(case):
            return self._repair_exhaustion(case)

        if self._detect_action_loop(case):
            return self._repair_action_loop(case)

        return None

    def _check_mitigation_repairs(self, case: Case) -> Optional[RepairAction]:
        """Check repair patterns relevant to MITIGATION stage."""
        if self._detect_fix_failure_cycle(case, action_type="mitigation"):
            return self._repair_fix_failure_cycle(case, "mitigation")

        if self._detect_action_loop(case):
            return self._repair_action_loop(case)

        return None

    def _check_treatment_repairs(self, case: Case) -> Optional[RepairAction]:
        """Check repair patterns relevant to TREATMENT stage."""
        if self._detect_fix_failure_cycle(case, action_type="solution"):
            return self._repair_fix_failure_cycle(case, "solution")

        if self._detect_category_anchoring(case):
            return self._repair_anchoring(case)

        if self._detect_hypothesis_deadlock(case):
            return self._repair_deadlock(case)

        if self._detect_action_loop(case):
            return self._repair_action_loop(case)

        return None

    # =========================================================================
    # Detection Methods
    # =========================================================================

    def _detect_category_anchoring(self, case: Case) -> bool:
        """
        Detect if agent is stuck testing same hypothesis category.

        Triggers if 4+ hypotheses in same category are spent (REFUTED,
        INCONCLUSIVE, or RETIRED — see ``_SPENT_HYP_STATES``).
        """
        category_counts: dict[str, int] = {}

        for hypothesis in case.hypotheses.values():
            if hypothesis.state in _SPENT_HYP_STATES:
                cat = (
                    hypothesis.category.value
                    if hasattr(hypothesis.category, "value")
                    else str(hypothesis.category)
                )
                category_counts[cat] = category_counts.get(cat, 0) + 1

        for category, count in category_counts.items():
            if count >= self.category_anchoring_threshold:
                logger.warning(
                    f"Category anchoring detected: {count} failed hypotheses "
                    f"in '{category}'"
                )
                return True

        return False

    def _detect_hypothesis_deadlock(self, case: Case) -> bool:
        """
        Detect if all hypotheses are inconclusive.

        Triggers when 3+ hypotheses exist and all are INCONCLUSIVE.
        """
        if not case.hypotheses or len(case.hypotheses) < 3:
            return False

        all_inconclusive = all(
            h.state == HypothesisState.INCONCLUSIVE for h in case.hypotheses.values()
        )

        if all_inconclusive:
            logger.warning(
                f"Hypothesis deadlock detected: all {len(case.hypotheses)} "
                f"hypotheses inconclusive"
            )
            return True

        return False

    def _detect_action_loop(self, case: Case) -> bool:
        """
        Detect if agent is repeating identical execution paths.

        Triggers if identical structural output across N consecutive turns.
        """
        # Exclude SKIPPED recovery placeholders: several identical-by-design
        # backfilled turns would otherwise trip the "identical output" detector.
        real_turns = [t for t in case.turn_history if not t.is_skipped]
        if len(real_turns) < self.action_loop_threshold:
            return False

        recent_turns = real_turns[-self.action_loop_threshold :]

        fingerprints = []
        for turn in recent_turns:
            fp = (
                tuple(sorted(turn.milestones_completed)),
                tuple(sorted(turn.evidence_added)),
                tuple(sorted(turn.hypotheses_generated)),
                tuple(sorted(turn.hypotheses_validated)),
                turn.outcome.value if turn.outcome else "none",
            )
            fingerprints.append(fp)

        if len(set(fingerprints)) == 1:
            logger.warning(
                f"Action loop detected: identical structural output "
                f"in last {self.action_loop_threshold} turns"
            )
            return True

        return False

    def _detect_exhaustion(self, case: Case) -> bool:
        """
        Detect genuine dead end: broad diagnostic coverage, no convergence.

        The agent has done substantive work but can't reach a validated
        root cause.
        """
        if case.current_turn < self.exhaustion_min_turns:
            return False

        if case.turns_without_progress < self.exhaustion_stall_threshold:
            return False

        categories_explored = set()
        refuted_count = 0
        for h in case.hypotheses.values():
            cat = h.category.value if hasattr(h.category, "value") else str(h.category)
            categories_explored.add(cat)
            if h.state in _SPENT_HYP_STATES:
                refuted_count += 1

        evidence_count = len(case.evidence)

        if (
            len(categories_explored) >= WORK_GATE_MIN_CATEGORIES
            and refuted_count >= EXHAUSTION_MIN_REFUTED
            and evidence_count >= WORK_GATE_MIN_EVIDENCE
            and not any(
                h.state == HypothesisState.VALIDATED for h in case.hypotheses.values()
            )
        ):
            logger.info(
                f"Investigation exhaustion detected: {len(categories_explored)} "
                f"categories explored, {refuted_count} hypotheses refuted, "
                f"{evidence_count} evidence items, no validated hypothesis "
                f"after {case.current_turn} turns"
            )
            return True

        return False

    def _detect_fix_failure_cycle(self, case: Case, action_type: str) -> bool:
        """
        Detect repeated fix attempts that don't work.

        A remediation is a record with its own fix window (#2105); an
        interception opens none, so it neither counts nor lifts it (#2036
        D2.3). For ``solution`` this triggers on N+ FAILED dated windows
        (``carried_fix_windows``), unless the latest window SUCCEEDED: a fix that
        worked after the failed ones is no failure cycle. A relapsed window 0
        is no recorded attempt,
        and a late-registered fix can fail both it and its own window (#2501).
        A latest window not yet observed (UNKNOWN) does not lift it — that
        fix's outcome is still to be seen. A mitigation keeps the older
        reading: N+ accepted MITIGATION actions with the record not verified.
        """
        if action_type == "solution":
            windows = carried_fix_windows(case)
            if windows[-1].state == FIX_SUCCEEDED:
                return False
            failed = _failed_attempts(windows)
            if failed < self.fix_failure_threshold:
                return False
            logger.warning(f"Fix failure cycle detected: {failed} fix windows failed")
            return True

        if not case.proposed_actions:
            return False

        accepted_count = sum(
            1
            for action in case.proposed_actions
            if action.state == "accepted"
            and action.action_type.value.lower() == action_type
        )

        if accepted_count < self.fix_failure_threshold:
            return False

        if not case.progress:
            return False

        if action_type == "mitigation":
            # Post-redesign the mitigation verify gate lives on the
            # mitigation record, not a progress boolean. A disposition
            # settles it as well (#2100): the record's one rule (#3053 Q2).
            _stab = case.progress.mitigation
            verified = _stab is not None and _stab.settled
        else:
            return False

        if not verified:
            logger.warning(
                f"Fix failure cycle detected: {accepted_count} {action_type} "
                f"attempts accepted but {action_type}_verified not set"
            )
            return True

        return False

    # =========================================================================
    # Repair Actions
    # =========================================================================

    # All hypothesis categories for suggesting alternatives
    ALL_CATEGORIES: List[str] = [
        "code",
        "config",
        "environment",
        "network",
        "data",
        "database",
        "hardware",
        "security",
        "external",
        "human",
        "other",
    ]

    def _repair_anchoring(self, case: Case) -> RepairAction:
        """
        Repair hypothesis category anchoring.

        Structural action: adds a category ban the LLM doesn't have.
        """
        anchored = self._find_anchored_category(case)
        alternatives = [c for c in self.ALL_CATEGORIES if c.lower() != anchored.lower()]
        alt_str = ", ".join(alternatives[:4])

        return RepairAction(
            repair_type=RepairType.HYPOTHESIS_ANCHORING,
            action="force_alternative_category",
            message=f"Category anchoring on '{anchored}'. Exploring: {alt_str}.",
            prompt_injection=(
                f"IMPORTANT: Do NOT propose hypotheses in '{anchored}' category. "
                f"This category has been explored extensively without success. "
                f"Try different categories like: {alt_str}"
            ),
        )

    def _repair_deadlock(self, case: Case) -> RepairAction:
        """
        Repair hypothesis deadlock.

        Structural action: retires all inconclusive hypotheses.
        """
        retired_count = 0
        for hypothesis in case.hypotheses.values():
            if hypothesis.state == HypothesisState.INCONCLUSIVE:
                hypothesis.state = HypothesisState.RETIRED
                retired_count += 1

        return RepairAction(
            repair_type=RepairType.HYPOTHESIS_DEADLOCK,
            action="reset_hypotheses",
            message=f"All hypotheses inconclusive. Retired {retired_count}.",
            prompt_injection=(
                "All previous hypotheses were inconclusive and have been retired. "
                "Generate new hypotheses grounded in specific evidence already "
                "collected. Each new hypothesis must cite specific findings from "
                "the evidence. Consider exploring different root cause categories."
            ),
        )

    def _repair_exhaustion(self, case: Case) -> RepairAction:
        """
        Handle genuine investigation exhaustion.

        Not a behavioral correction — the agent has done good work but
        evidence is insufficient.
        """
        categories_explored = set()
        refuted_count = 0
        for h in case.hypotheses.values():
            cat = h.category.value if hasattr(h.category, "value") else str(h.category)
            categories_explored.add(cat)
            if h.state in _SPENT_HYP_STATES:
                refuted_count += 1

        return RepairAction(
            repair_type=RepairType.EXHAUSTED,
            action="structured_handoff",
            message=(
                f"Investigation exhausted: {len(categories_explored)} categories "
                f"explored, {refuted_count} hypotheses refuted."
            ),
            prompt_injection=(
                "You have explored multiple diagnostic angles without reaching a "
                "definitive root cause. This is not a failure — produce a structured "
                "handoff: (1) Summarize what is established — the problem, scope, "
                "and key findings. (2) State what remains uncertain and why. "
                "(3) Present the user with options: specific data that would resolve "
                "the ambiguity, alternative diagnostic angles, escalation to a "
                "specialist, or pausing to resume later."
            ),
        )

    def _repair_fix_failure_cycle(self, case: Case, action_type: str) -> RepairAction:
        """
        Handle repeated fix attempts that don't work. A solution's count is its
        FAILED dated fix windows, as the detector reads them (#2105).
        """
        stage = case.current_stage
        stage_name = stage.value if stage else "current"

        failed_count = (
            _failed_attempts(carried_fix_windows(case))
            if action_type == "solution"
            else sum(1 for a in case.proposed_actions if a.state == "accepted")
        )

        return RepairAction(
            repair_type=RepairType.FIX_FAILURE_CYCLE,
            action="structured_handoff",
            message=f"Fix failure cycle: {failed_count} attempts in {stage_name}.",
            prompt_injection=(
                f"Multiple {stage_name} attempts have been applied without success. "
                "Do not propose another fix of the same kind without new evidence. "
                "Produce a structured summary: (1) What was tried and what happened. "
                "(2) What these failures tell us about the root cause. "
                "(3) Options: different approach, additional diagnostic data needed, "
                "or escalation to a specialist."
            ),
        )

    def _repair_action_loop(self, case: Case) -> RepairAction:
        """
        Handle agent repeating identical execution paths.

        Current: prompt injection. Future: tool blocking.
        """

        return RepairAction(
            repair_type=RepairType.ACTION_LOOP,
            action="break_action_loop",
            message="Agent stuck in execution loop.",
            prompt_injection=(
                "You have produced identical output for multiple consecutive turns. "
                "Your reasoning may be stuck in a loop. Take a different approach: "
                "try a different tool, examine different evidence, or state what "
                "is blocking you."
            ),
        )

    # =========================================================================
    # Helpers
    # =========================================================================

    def _find_anchored_category(self, case: Case) -> str:
        """Find the category with most failed hypotheses."""
        category_counts: dict[str, int] = {}

        for hypothesis in case.hypotheses.values():
            if hypothesis.state in _SPENT_HYP_STATES:
                cat = (
                    hypothesis.category.value
                    if hasattr(hypothesis.category, "value")
                    else str(hypothesis.category)
                )
                category_counts[cat] = category_counts.get(cat, 0) + 1

        if not category_counts:
            return "unknown"

        return max(category_counts, key=category_counts.get)
