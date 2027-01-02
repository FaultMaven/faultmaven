# Investigation Data Models

This document defines the core data models used in FaultMaven's evidence-driven investigation framework.

**Related Documents**:

- [Evidence-Driven Investigation Framework](./evidence-driven-investigation-framework.md) - Overview and philosophy
- [Investigation Lifecycle Logic](./investigation-lifecycle-logic.md) - State transitions and path routing

---

## Table of Contents

- [Field Naming Conventions](#field-naming-conventions)
- [Core Data Models](#1-core-data-models)
- [Evidence Model](#2-evidence-model)
- [Hypothesis Workflow](#3-hypothesis-workflow)

---

## Field Naming Conventions

To ensure consistency across the codebase, use these standard field names:

### Probability/Confidence Fields

| Field Name | Type | Range | Used For |
|------------|------|-------|----------|
| `likelihood` | `float` | 0.0-1.0 | Numeric probability score (primary field) |
| `confidence_level` | `ConfidenceLevel` | enum | Categorical confidence (derived from `likelihood`) |

**Conversion Rules** (implemented in `ConfidenceLevel.from_score()`):

- `likelihood < 0.5` → `SPECULATION`
- `likelihood 0.5-0.69` → `PROBABLE`
- `likelihood 0.7-0.89` → `CONFIDENT`
- `likelihood ≥ 0.9` → `VERIFIED`

### Where Applied

| Model | Primary Field | Derived Field |
|-------|---------------|---------------|
| `Hypothesis` | `likelihood: float` | - |
| `InvestigationProgress` | `root_cause_likelihood: float` | - |
| `RootCauseConclusion` | `likelihood: float` | `confidence_level: ConfidenceLevel` |
| `WorkingConclusion` | `likelihood: float` | - |
| `Evidence` (in hypothesis links) | `stance_confidence: float` | - |

### Deprecated Names (Do Not Use)

These field names are deprecated and should not be used in new code:

| Deprecated | Replace With |
|------------|--------------|
| `confidence` | `likelihood` |
| `confidence_score` | `likelihood` |
| `root_cause_confidence` | `root_cause_likelihood` |
| `completeness` | `stance_confidence` |

---

## 1. Core Data Models

### 1.1 CaseState

```python
class CaseState(str, Enum):
    """
    Case lifecycle status (4 values: 2 phases + 2 dispositions).
    Two dispositions: RESOLVED (with solution) and CLOSED (without solution).
    """

    INQUIRY = "inquiry"
    """
    PHASE: Pre-investigation exploration.
    User asking questions, agent providing quick guidance.
    No formal investigation commitment yet.
    """

    INVESTIGATING = "investigating"
    """
    PHASE: Active formal investigation.
    Working through verification, diagnosis, and resolution.
    Problem not yet fixed.
    """

    RESOLVED = "resolved"
    """
    DISPOSITION: Case closed WITH solution.
    Problem was fixed and verified.

    closure_reason = None  (resolution itself is the categorization)
    """

    CLOSED = "closed"
    """
    DISPOSITION: Case closed WITHOUT solution.
    Investigation completed without a verified fix, or inquiry-only.

    closure_reason = a ClosureReason (modules/case/domain/models/lifecycle.py),
    whose values and their meanings the API contract publishes.
    Engine-derived via derive_closure_reason(). Never authored by the LLM.
    Note: a mitigation verified by a bound re-check and still holding, or
    declared stable by the user with no bound relapse after the declaration,
    closes as "mitigation_sufficient"; the documented mitigation is preserved on
    the closed case, and the closure texts state its record
    (narration.offers.mitigation_line over the outcome record's mitigation,
    #2100, #3140 S4c-2a).
    """
```

**Key Points**:

- **RESOLVED** and **CLOSED** are both dispositions (terminal — no further case actions)
- **RESOLVED** = Problem fixed (has solution, solution_verified=True)
- **CLOSED** = Problem not fixed (no solution, or mitigation-only, or inquiry-only)
- Agent doesn't care about cases after they reach a disposition

### 1.2 InvestigationProgress

Under the unified opportunistic flow (see
[investigation-lifecycle-logic.md §2](./investigation-lifecycle-logic.md#2-mitigation-as-an-insert)), progress
tracking carries three kinds of state: **action-compliance gates** (did the user
accept/verify a proposed action), **progress indicators** (advisory, non-driving),
and **assessment variables** (engine-derived truth signals about what we know).
The path enum is gone; the mitigation gate is a single forward-only record.

```python
# Illustrative subset — see faultmaven/modules/case/domain/models/progress.py for the canonical
# InvestigationProgress (additionally exposes verification_completed_at,
# investigation_completed_at, resolution_completed_at timestamp fields).
class InvestigationProgress(BaseModel):
    """
    Evidence-driven progress tracking with three kinds of state:

    1. ACTION-COMPLIANCE GATES: Drive the derived stage label + resolution
       handshake. Materialized by the LLM's compliance signals (the user's
       action is the trigger; the LLM recognizes it). The mitigation gate
       is a single record, not booleans.
    2. PROGRESS INDICATORS: Provide LLM context and analytics. Non-driving.
    3. ASSESSMENT VARIABLES (engine-derived): Truth signals the engine
       recomputes every turn. NEVER path-stripped. Drive whether the
       diagnostic machinery runs.
    """

    # ============================================================
    # ACTION-COMPLIANCE GATES
    # ============================================================
    mitigation: Optional[MitigationRecord] = Field(
        default=None,
        description=(
            "Mitigation insert record. Materialized by the engine from the "
            "LLM's mitigation accept/verify gate signals (still EMITTED as "
            "`mitigation_accepted` / `mitigation_verified` in the schema) plus "
            "the workaround ProposedAction. Replaces the mitigation_* booleans "
            "and path_selection.mitigation_completed_at_turn. Its existence marks "
            "an accepted mitigation, not a relieved symptom."
        ),
    )
    relief_declined_in_turn: Optional[int] = None  # turn the user last declined relief, offered or
                                                   # not (#3332); written only by the stage gate
                                                   # (_record_relief_decline), rendered as RELIEF DECLINED

    solution_accepted: bool = Field(
        default=False,
        description=(
            "User acknowledges executing proposed solution. "
            "Drives the derived 'Resolving' stage label."
        )
    )

    solution_verified: bool = Field(
        default=False,
        description=(
            "Solution effectiveness verified via User-Agent Handshake. "
            "NOT directly settable by LLM — requires explicit user confirmation. "
            "Triggers TREATMENT → RESOLVED transition."
        )
    )

    # ============================================================
    # PROGRESS INDICATORS (LLM context, non-stage-driving)
    # ============================================================
    # One writer: core/investigation/problem_status.py. Cause work
    # (hypotheses, chains, root-cause conclusions) is accepted only when
    # VERIFIED. ``symptom_verified`` is a read-only property
    # (problem_status == VERIFIED), never stored.
    problem_status: ProblemStatus = Field(
        default=ProblemStatus.UNVERIFIED,   # UNVERIFIED | VERIFIED | REVISION_PENDING | INVALIDATED
        description="Where the confirmed problem statement stands against the evidence"
    )
    # ProblemVerification carries the statement's lifecycle beside it:
    # statement_history (confirmed / revised / edited / invalidated /
    # invalidation_withdrawn records) and invalidation (rationale, evidence,
    # turn, prior_status). A revision awaiting the user is an offer on the
    # case's offer record (Case.offer_record, #2379): its PendingRevision
    # (text, evidence, basis, prior_status, held_since_turn, wording_key,
    # staged cause work per turn, each turn's bundle carrying the fix
    # execution it reported as `held_fix`, a fix identity the replay registers
    # stamped at that turn, #2105). A declined revision wording and a
    # declined false-alarm close are answers on the same record.
    # investigation-lifecycle-logic.md §1.4.1.

    solution_proposed: bool = Field(
        default=False,
        description=(
            "Engine-derived at the assessment recompute (INV-32): True iff a "
            "LIVE ProposedAction with action_type=SOLUTION stands "
            "(state pending/accepted) or the gate ladder advanced "
            "(solution_accepted/solution_verified). Not set by LLM; not a "
            "write-once latch — a superseded or license-lost offer drops it."
        )
    )

    # ============================================================
    # ASSESSMENT VARIABLES (engine-derived knowledge state)
    # Truth signals, recomputed every turn, NEVER path-stripped.
    # ============================================================
    cause_state: CauseState = Field(
        default=CauseState.UNKNOWN,
        description=(
            "Engine-derived knowledge state of the root cause "
            "(UNKNOWN | CANDIDATES | IDENTIFIED). Replaces the boolean "
            "root_cause_identified. IDENTIFIED == the old True (grounded "
            "cause-known signal); CANDIDATES is derived from >=2 ACTIVE "
            "hypotheses. Drives whether the diagnostic machinery runs."
        ),
    )

    solution_state: SolutionState = Field(
        default=SolutionState.UNKNOWN,
        description=(
            "Knowledge state of the fix (UNKNOWN | SELECTED this round). "
            "CANDIDATES (multi-solution deliberation) is reserved for a follow-on."
        ),
    )

    solution_feasible: SolutionFeasible = Field(
        default=SolutionFeasible.NOW,
        description=(
            "Whether the SELECTED solution can be applied this session "
            "(NOW | DEFERRED). DEFERRED routes to CLOSE-with-documented-solution."
        ),
    )

    # ============================================================
    # Root Cause Metadata (populated when cause_state == IDENTIFIED)
    # ============================================================
    root_cause_likelihood: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Likelihood of root cause identification (0.0-1.0)"
    )

    root_cause_method: Optional[str] = Field(
        default=None,
        description="direct_analysis | hypothesis_validation | single_shot_validation | correlation | user_provided | other"
    )

    # ============================================================
    # Computed Properties
    # ============================================================
    @property
    def current_stage(self) -> InvestigationStage:
        """
        Compute investigation stage as a DERIVED UI VIEW (redesign R4).
        The stage no longer drives prompt dispatch — it is a pure display
        label over the action-compliance gates.

        Returns one of 3 InvestigationStage enum values:
        - MITIGATION: a mitigation is accepted but not yet verified
        - TREATMENT: solution accepted but not yet verified
        - DIAGNOSIS: everything else (default investigating view)
        """
        # MITIGATION: mitigation accepted but not yet verified.
        if (
            self.mitigation is not None
            and self.mitigation.accepted
            and not self.mitigation.verified
        ):
            return InvestigationStage.MITIGATION

        # TREATMENT: solution_accepted but not yet verified
        if self.solution_accepted and not self.solution_verified:
            return InvestigationStage.TREATMENT

        # Default: DIAGNOSIS. Sub-phase distinguished by symptom_verified /
        # cause_state, not by the stage enum.
        return InvestigationStage.DIAGNOSIS
```

**One stage vocabulary: the enum.** There is no backend-side display
mapping. `current_stage` returns the `InvestigationStage` enum; prompts
emit it (`CURRENT_STAGE: {enum}`) and the API serves it, and display
naming is owned by consumers — the Dashboard labels the raw value
client-side, the way it already labels `CaseState`.

A `stage_display_name` property used to sit here and rendered DIAGNOSIS as
`"Investigating"`, colliding with `CaseState.investigating` — a different
axis entirely (a case's lifecycle *state* vs its investigation *stage*).
It reached only prompt construction, never the wire, and it caused the
primary prompt to declare the stage twice under one tag name with two
different values. Deleted in #1075; see
`tests/unit/core/investigation/test_stage_vocabulary.py`, which pins the
single-declaration invariant.

**Assessment variables vs. the old boolean.** `cause_state` replaces the boolean
`root_cause_identified` cleanly (no compat shim). Read sites use
`cause_state == CauseState.IDENTIFIED`. The LLM still *emits* a grounded
"cause identified" signal; the engine computes the stored enum each turn via
`_recompute_assessment_state` — `IDENTIFIED` when the grounded signal is set (and
passes the self-naming-aware justification), else `CANDIDATES` when
`count_active_hypotheses(case) >= 2`, else `UNKNOWN`. The enum is never
path-stripped (the linchpin of the redesign).

#### Progress Milestone Evidence Expectations

The milestone engine validates evidence claims for **progress indicators** (non-stage-driving) using a category-count check:

| Progress / Assessment signal | Min Evidence | Expected Categories |
|-------------------|-------------|---------------------|
| `symptom_verified` | 1 | SYMPTOM |
| grounded cause signal (→ `cause_state = IDENTIFIED`) | 2 | CAUSAL (or a self-naming-error extract) |
| `solution_proposed` | 0 | (engine-derived from live SOLUTION ProposedActions, INV-32) |

**Gate milestones** are NOT evidence-validated — they are set by the LLM in structured output when it detects user compliance with a ProposedAction (Framework §4.2). The mitigation gate signals (still EMITTED as `mitigation_accepted` / `mitigation_verified`) materialize into `progress.mitigation` rather than booleans:

| Gate signal (LLM emission) | Materializes as | Trigger |
|---------------------|-----------------|---------|
| `mitigation_accepted` | `mitigation.accepted` | User acknowledges executing proposed mitigation (workaround); held while a revision is open, as `relief` below |
| `mitigation_verified` | `mitigation.verified` (+ `completed_at_turn`) | Derived (#2100): a problem-bound re-check shows the problem relieved at or after the mitigation's attempt; held while a revision is open, as `relief` below, then derived from the bound rows on record when it is decided, dated at its own turn: it matches the live turn when no bound row is recorded between the two (#3336) |
| `mitigation_disposition` | `mitigation.disposition` (+ `disposition_at_turn`; `declared_stable` also stamps `completed_at_turn`) | The user declares it stable (`declared_stable`) or chooses to go on without one (`proceed_unmitigated`); written once, never read as verified; held while a revision is open, as `relief` below |
| `relief` (`declined` \| `unavailable`) | `declined`: `relief_declined_in_turn`, and `rejected` + `declined_in_turn` on each relief offer awaiting an answer (pending, not reported carried out) before the response (#3332). `unavailable`: `rejected` + `unavailable_in_turn` on one such offer, the newest a response did not mint, a MITIGATION before a downgraded workaround (the one `<pending_action>` displays), and no decline (#3425) | Not a gate: the user declines relief, offered or not; or says the relief offered cannot be carried out, which is not a decline, so a different relief may be offered at once and `RELIEF UNAVAILABLE` names the offer so it is not offered again. Written by `_record_relief_answer` alone, stamped with its response's turn (`emission_turn`). A decline changes nothing beside an acceptance the same response registers, or on an accepted mitigation; `unavailable` changes nothing beside the same response's acceptance of an offer that awaited an answer, or when no relief offer awaits one, each with a line, and applies beside the acceptance of a relief the response minted and after an earlier acceptance. Of a decline and an unavailable answer the later governs: `RELIEF DECLINED` does not render after a later unavailable answer, and after a later decline `RELIEF UNAVAILABLE` gives no leave to offer a different relief. While a revision is open it is held in its turn's bundle, as the three mitigation signals are, bare or beside solutions: no hold turn writes the relief record. The replay decides them in bundle order through the same writers; a hold that ends without a replay (the revision declined, the menu close's intent, a REST close), or a bundle the replay drops, applies them through `apply_held_relief`. A mitigation answer held at or after a discarded WORKAROUND may name it and is discarded, by the helper and by the replay, as is a held `unavailable`, which answers one offer; a decline never is, nor, once a mitigation is accepted on record, a held `mitigation_verified` or `mitigation_disposition`: they are about that one, and the gate judges them against its record (#3734). On a problem found never present the mitigation answers are refused as on any turn (#3336). |
| `solution_accepted` (+ `accepted_action_ref`) | the named SOLUTION's `accepted_in_turn` + `ActionAttempt`, then, once chain emission has run, its `target_ids` and `fix_kind` (remediation or interception), read from two records: the cause pool at the start of the turn it ran in (`TurnProgress.cause_at_start`) and the licence M5 recorded on the fix when it was proposed (`licence_ids`), #2036 D2.3; `solution_accepted` stays True from the first | User acknowledges executing the proposed solution the ref names (an ACTION_ID, or `new_index_N`); each fix registers once, and after the first only when named (#2105) |
| `solution_verified` | `solution_verified` | User confirmed fix worked (User-Agent Handshake) |

**How progress milestone validation works** (`ResponseApplier` step 2b, `milestone_engine/response_application.py`). It reviews only the milestones the LLM claims (`llm_claimable_milestones`, `milestone_engine/stage_gates.py`); an engine-derived milestone (`ENGINE_DERIVED_MILESTONES`: `root_cause_identified`) is never reviewed here:

1. LLM sets progress milestone = True in structured output
2. System counts the current turn's evidence in the expected categories
3. Only when that falls short of the minimum does it add the evidence collected on the turns cited as turn references (`turn_N`) in `evidence_trail.evidence_analyzed`
4. If count < minimum: the claim is reverted — the milestone leaves the turn's completed milestones, and the symptom claim is withdrawn through `unverify_problem` — and a warning is logged and recorded in `milestone_validation_warnings`

For these claims validation is **blocking**: an unsupported claim is reverted, never set and flagged.

```python
class InvestigationStage(str, Enum):
    """
    Investigation stage within the Investigating Phase.

    2-stage model with mitigation detour:
    - DIAGNOSIS: Understand, diagnose, propose actions (core stage)
    - TREATMENT: Apply permanent fix, verify resolution (core stage)
    - MITIGATION: Apply and verify temporary fix (optional detour)

    Stage transitions are inference-based (user compliance).
    """
    DIAGNOSIS = "diagnosis"
    """Understand problem, diagnose root cause, propose actions."""

    MITIGATION = "mitigation"
    """Apply and verify temporary fix. Returns to DIAGNOSIS when verified."""

    TREATMENT = "treatment"
    """Apply permanent fix, verify resolution. Extended diagnosis if fix fails."""

class TemporalState(str, Enum):
    """Problem temporal state for routing decisions"""
    ONGOING = "ongoing"
    HISTORICAL = "historical"
```

### 1.3 TurnProgress

```python
class TurnProgress(BaseModel):
    """Record of what happened in one turn"""

    turn_number: int
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # The cause a fix run this turn acts on, taken at the turn's start (#2036 D2.3)
    cause_at_start: Optional[FixCause] = None

    # What advanced this turn
    milestones_completed: List[str] = Field(default_factory=list)
    evidence_added: List[str] = Field(default_factory=list)
    hypotheses_generated: List[str] = Field(default_factory=list)
    hypotheses_validated: List[str] = Field(default_factory=list)
    solutions_proposed: List[str] = Field(default_factory=list)

    # Progress assessment
    progress_made: bool

    # Outcome
    outcome: TurnOutcome

    # User interaction
    user_message_summary: Optional[str] = None
    agent_response_summary: Optional[str] = None

class TurnOutcome(str, Enum):
    """
    Turn outcome classification.

    NOTE: Outcomes are LLM-observable only (what happened this turn).
    Workflow control uses direct metrics (turns_without_progress, progress monitoring).
    """

    MILESTONE_COMPLETED = "milestone_completed"
    """One or more milestones completed"""

    DATA_PROVIDED = "data_provided"
    """User provided data/evidence this turn"""

    DATA_REQUESTED = "data_requested"
    """Agent requested data from user"""

    DATA_NOT_PROVIDED = "data_not_provided"
    """Agent requested data, user didn't provide (may follow up or pivot)"""

    HYPOTHESIS_TESTED = "hypothesis_tested"
    """Hypothesis validated or refuted"""

    CASE_RESOLVED = "case_resolved"
    """Solution verified, case can transition to RESOLVED status"""

    CONVERSATION = "conversation"
    """Normal Q&A, no data requests or milestones"""

    OTHER = "other"
    """Doesn't fit standard outcomes"""

    OUT_OF_BAND = "out_of_band"
    """An aside (small talk, trivia, a question about FaultMaven itself) answered briefly with no investigation work. Recorded by the out-of-band handler, not the LLM"""

    SKIPPED = "skipped"
    """Turn not recorded: a placeholder the engine inserts when recovering after an interrupted turn. Turn-history analyses exclude it (TurnProgress.is_skipped)"""

    # NOTE: No "BLOCKED" - investigation stalls naturally via turns_without_progress
    # Progress monitor activates transparent mode at 5+ investigative turns without progress (prompt hints, not mode changes)
```

### 1.4 Assessment Variables & the Mitigation Record

The path fork (`InvestigationPath` / `PathSelection`) is **removed**. The single
prospective fork conflated two independent questions — "do we know the cause?"
(certainty) and "is something hurting now we can't fully resolve this session?"
(mitigation gap). The redesign decouples them: **assessment variables** encode
certainty (engine-derived, never path-stripped), and a **mitigation record**
captures the optional inserted mitigation sub-activity. See
[investigation-lifecycle-logic.md §2](./investigation-lifecycle-logic.md#2-mitigation-as-an-insert) for the design
rationale.

```python
class CauseState(str, Enum):
    """Engine-derived knowledge state of the root cause (assessment variable).

    Replaces the boolean root_cause_identified. Recomputed every turn from the
    LLM's grounded cause-identification signal plus the active-hypothesis count.
    NEVER path-stripped — recording a cause the engine legitimately knows is a
    truth signal, not an earned process milestone. Drives whether the diagnostic
    machinery (hypothesis formulation + evidence-needs) runs this turn.
    """
    UNKNOWN = "unknown"        # No cause hypothesis yet. Diagnostic machinery active.
    CANDIDATES = "candidates"  # >=2 ACTIVE hypotheses. Diagnostic machinery active.
    IDENTIFIED = "identified"  # Single cause known (== old root_cause_identified True).


class SolutionState(str, Enum):
    """Engine-derived knowledge state of the fix (assessment variable).

    UNKNOWN | SELECTED only this round. CANDIDATES (multi-solution deliberation,
    redesign §6) is RESERVED for the follow-on that reuses the hypothesis
    machinery and is intentionally not produced yet.
    """
    UNKNOWN = "unknown"        # No solution chosen yet.
    CANDIDATES = "candidates"  # RESERVED — multi-solution deliberation; not produced this round.
    SELECTED = "selected"      # A single solution has been chosen.


class SolutionFeasible(str, Enum):
    """Whether the SELECTED solution can be applied within this session.

    LLM-settable, defaults NOW. DEFERRED routes to CLOSE-with-documented-solution.
    """
    NOW = "now"            # Implementable during this troubleshooting session.
    DEFERRED = "deferred"  # Known, but implementation takes time / happens out-of-band.


class MitigationRecord(BaseModel):
    """A single forward-only mitigation (the inserted "stop the bleeding" move).

    Replaces the path-coupled mitigation gates + path_selection.mitigation_completed_at_turn.
    The engine materializes this record from the LLM's accept/verify gate signals
    (still emitted under the names `mitigation_accepted` / `mitigation_verified`)
    plus the workaround ProposedAction. Single record per investigation for now;
    the flow stays open to user-led action so a non-mitigating insert is never a
    dead-end.
    """
    proposed_at_turn: Optional[int] = Field(
        default=None, description="Turn a workaround mitigation was first proposed"
    )
    accepted: bool = Field(
        default=False, description="User complied with the proposed mitigation"
    )
    verified: bool = Field(  # derived from a problem-bound re-check (#2100)
        default=False, description="A problem-bound re-check showed the problem relieved"
    )
    disposition: Optional[Literal["declared_stable", "proceed_unmitigated"]] = None
    disposition_at_turn: Optional[int] = None
    completed_at_turn: Optional[int] = Field(
        default=None,
        description="Turn whose response carried the `mitigation_verified` that "
                    "flipped `verified` True, a replayed one's hold turn (#2537) — "
                    "boundary for up-weighting pre-mitigation evidence in any later RCA",
    )

    @model_validator(mode="after")
    def _verified_requires_accepted(self) -> "MitigationRecord":
        # Forward-only: verified ⇒ accepted.
        if self.verified and not self.accepted:
            raise ValueError("mitigation.verified=True requires mitigation.accepted=True")
        return self
```

**Retrospective shape (derived, not stored).** A case is described after the fact
as **direct** (no mitigation) or **mitigated** (`mitigation is not None`).
There is no prospective path commit — the agent proposes a mitigation in-prompt
when an Axis-B (mitigation-gap) judgment fires, and the user accepts or declines.

### 1.5 Complete Case Model

> **Illustrative subset** — this snippet covers the investigation-engine-facing fields. The canonical model in `faultmaven/modules/case/domain/models/case.py` additionally exposes `description`, `archived_at`, `last_activity_at`, `offer_record` (the offer record, #2379: the one open offer, every answer, a remembered resolution request; rules in `core/investigation/offers.py`), `disposition_eligibility` (its projection), `last_suggestions`, `messages`, `message_count`, and `investigation_journal`.

```python
class Case(BaseModel):
    """Complete case model with evidence-driven investigation architecture"""

    # ============================================================
    # Core Identity
    # ============================================================
    case_id: str = Field(default_factory=lambda: f"case_{uuid4().hex[:12]}")
    user_id: Optional[str]          # The creator; cannot be deleted while any case names them (#1923)
    enterprise_id: str              # Isolation owner (ADR-017)
    organization_id: Optional[str]  # Billing attribution only (ADR-017)
    title: str

    # ============================================================
    # Status (PRIMARY - User-Facing Lifecycle)
    # ============================================================
    state: CaseState = Field(default=CaseState.INQUIRY)

    action_history: List[CaseAction] = Field(
        default_factory=list,
        description="Audit trail of case actions (phase transitions and disposition changes)"
    )

    closure_reason: Optional[ClosureReason] = Field(
        default=None,
        description="None for RESOLVED and non-terminal cases. Engine-derived via derive_closure_reason(); never set by the LLM."
    )

    # ============================================================
    # Investigation Progress (SECONDARY - Internal Detail)
    # ============================================================
    progress: InvestigationProgress = Field(default_factory=InvestigationProgress)

    # ============================================================
    # Turn Tracking
    # ============================================================
    current_turn: int = Field(default=0)
    turns_without_progress: int = Field(default=0)
    turn_history: List[TurnProgress] = Field(default_factory=list)

    # ============================================================
    # Problem Context
    # ============================================================
    inquiry: InquiryData = Field(default_factory=InquiryData)
    problem_verification: Optional[ProblemVerification] = None

    # ============================================================
    # Investigation Data
    # ============================================================
    uploaded_files: List[UploadedFile] = Field(
        default_factory=list,
        description="Raw file metadata (files uploaded in any phase)"
    )
    evidence: List[Evidence] = Field(default_factory=list)
    hypotheses: Dict[str, Hypothesis] = Field(default_factory=dict)
    solutions: List[Solution] = Field(default_factory=list)
    proposed_actions: List[ProposedAction] = Field(
        default_factory=list,
        description="Actions proposed by agent during DIAGNOSIS"
    )
    action_attempts: List[ActionAttempt] = Field(
        default_factory=list,
        description="History of all mitigation and solution attempts"
    )

    # ============================================================
    # Cross-Cutting State
    # ============================================================
    working_conclusion: Optional[WorkingConclusion] = None
    root_cause_conclusion: Optional[RootCauseConclusion] = None
    investigation_journal: List[JournalEntry] = Field(
        default_factory=list,
        description="Append-only log of key findings, decisions, and context. "
        "Rendered into the investigation prompt under a token budget "
        "(prompt-token-budget-allocation.md §5.2)."
    )

    # ============================================================
    # Special States
    # ============================================================
    escalation_state: Optional[EscalationState] = None

    # ============================================================
    # Documentation
    # ============================================================
    documentation: DocumentationData = Field(default_factory=DocumentationData)

    # ============================================================
    # Timestamps
    # ============================================================
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: Optional[datetime] = Field(
        default=None,
        description="When case reached RESOLVED status"
    )
    closed_at: Optional[datetime] = Field(
        default=None,
        description="When case reached a disposition (RESOLVED or CLOSED)"
    )

    # ============================================================
    # Computed Properties
    # ============================================================
    @property
    def current_stage(self) -> Optional[InvestigationStage]:
        """Investigation stage (only when INVESTIGATING)"""
        if self.state != CaseState.INVESTIGATING:
            return None
        return self.progress.current_stage

    # is_stuck removed — replaced by ProgressMonitor transparent mode
    # See: docs/architecture/investigation-engine/progress-transparency.md

    @property
    def is_terminal(self) -> bool:
        """Check if case has reached a disposition (terminal)"""
        return self.state in [CaseState.RESOLVED, CaseState.CLOSED]

    @property
    def time_to_resolution(self) -> Optional[timedelta]:
        """Time from creation to disposition"""
        if self.closed_at:
            return self.closed_at - self.created_at
        return None

class CaseAction(BaseModel):
    """Record of a case action (phase transition or disposition change)"""
    from_state: CaseState
    to_state: CaseState
    triggered_at: datetime
    triggered_by: str
    reason: str
```

### 1.5.1 Terminal Summary Report Types

When a case reaches terminal state, the system auto-generates a structured summary report.

```python
class ReportType(str, Enum):
    """Type of case documentation report"""

    # Auto-generated on terminal transition
    RESOLUTION_SUMMARY = "resolution_summary"  # RESOLVED cases (always generated)
    CLOSURE_SUMMARY = "closure_summary"        # CLOSED cases (subject to substance gate)

    # User-requested via ConversionService
    RUNBOOK = "runbook"                        # From RESOLVED cases only (requires root cause)


# Illustrative subset — see faultmaven/modules/case/domain/owned_models/report.py for the canonical model.
class CaseReport(BaseModel):
    """Case documentation report (stored in reports table)"""

    report_id: str
    case_id: str
    report_type: ReportType
    title: str = Field(min_length=10, max_length=200)
    content: str                    # Markdown
    format: Literal["markdown"]
    generation_status: ReportStatus
    generated_at: str               # ISO 8601
    updated_at: Optional[str] = None  # ISO 8601 — set on regeneration
    generation_time_ms: int = Field(ge=0, le=120000)  # 2-minute hard ceiling
    is_current: bool = True
    version: int = Field(default=1, ge=1, le=5)  # 5-version cap; drives remaining_regenerations
    linked_to_closure: bool = False
    auto_generated: bool = Field(
        default=False,
        description="True for terminal summaries (RESOLUTION_SUMMARY, CLOSURE_SUMMARY)."
    )
    metadata: Optional[RunbookMetadata] = None
```

**Key properties** (stored on `CaseReport`):

- `auto_generated=True` — distinguishes from user-requested reports
- `linked_to_closure=False` — auto-summaries do NOT freeze the case; only user-requested reports do
- `version=1` — no versioning for auto-summaries (generated once); the `version` field caps at 5 for user-requested reports
- The model has no `created_by` field; system vs user origin is inferred from `auto_generated`

The content-focus table (which fields each summary type covers), the substance gate (evidence / hypotheses / completed_milestones — see `should_generate_terminal_summary`), the set of terminal transition paths that synchronously generate, the chat-side rendering of the summary inline at the moment of generation, and the SYNTHESIS-capability generation path are canonical in:

See **[Investigation Lifecycle Logic §4.5.0](./investigation-lifecycle-logic.md#450-auto-generated-terminal-summary)** (full specification) and **[§1.7.3](./investigation-lifecycle-logic.md#173-auto-generated-terminal-summary)** (post-terminal lifecycle view).

### 1.5.2 Resolution & Runbook Readiness Models

Two validation checks gate the resolve and runbook generation flows. Both are in `terminal_transitions.py`.

**ResolutionReadiness** (`assess_resolution_readiness(case)`) — minimum bar for marking a case as RESOLVED.

`ResolutionReadiness` is a **constructed class** (not an enum), defined in `faultmaven/core/investigation/terminal_transitions.py`. Verdict strings:

```python
# Constructor: ResolutionReadiness(verdict, message, missing)
class ResolutionReadiness:
    # Verdict values:
    #   "ready"          — Root cause + solution present → open a RESOLVED offer
    #   "needs_info"     — One missing (e.g., root cause but no solution) → a request, no offer (#2408)
    #   "suggest_close"  — No root cause, no solution, no evidence → pivot to CLOSED (the LLM-emit path; RESOLVED is not a menu pick)
    verdict: str
    message: str        # Human-facing explanation
    missing: List[str]  # Field names that need to be filled before READY
```

Checks: `root_cause_conclusion` (or `working_conclusion` with likelihood ≥0.6), `solutions` list, `problem_verification`, `evidence` list.

For `NEEDS_INFO` on a model `resolved`, no offer opens and no chips show: the readiness ask goes below the reply and the offer record remembers what is missing (`OfferRecord.resolve_request`, #2408). The next turn's `check_automatic_transitions` re-evaluates readiness once: READY opens the resolve offer with its confirmation pair; still short opens the close offer.

For `SUGGEST_CLOSE`, the engine opens a CLOSE offer instead, immediately (the LLM-emit path; RESOLVED is not a menu pick). The user sees the close confirmation pair rather than a resolve prompt.

**RunbookReadiness** (`assess_runbook_readiness(case)`) — higher bar for quality runbook generation.

Constructed class (not an enum):

```python
# Constructor: RunbookReadiness(verdict, message, section_coverage)
class RunbookReadiness:
    # Verdict values:
    #   "ready"             — Problem + root cause + actionable solution (commands/steps)
    #   "needs_enrichment"  — Critical sections OK, 2+ enrichment gaps
    #   "not_suitable"      — Missing problem definition or root cause with fix
    verdict: str
    message: str                   # Human-facing explanation
    section_coverage: Dict[str, bool]  # Per-section presence map
```

Maps case data to the 7 canonical runbook sections:

| Runbook Section | Case Data Source | Required? |
|---|---|---|
| Problem Definition | `problem_verification.symptom_statement` | Critical |
| Root Cause Resolution | `root_cause_conclusion` + solution with commands/steps/longterm_fix | Critical |
| Diagnostic Steps | `evidence[].summary` + `hypotheses` | Enrichment |
| Mitigation | `action_attempts` (MITIGATION) or `solutions[].immediate_action` | Enrichment |
| Verification | `solutions[].verification_method` | Enrichment |
| Prevention | LLM-generated from context | Always available |
| Sources | Case ID reference | Always available |

**RunbookSuggestion** (`evaluate_runbook_suggestion(case, runbook_kb, scope_resolver)`) — evaluated when user accepts the suggestion (not at suggestion time):

1. Content readiness (RunbookReadiness check — no I/O)
2. Deduplication (ChromaDB vector search via `runbook_kb`, scoped to the case owner by `scope_resolver` — a ≥70% best-chunk match returns `SIMILAR_FOUND`: the turn names the candidate by title and score as overlap, never coverage, creates no draft, and a "Generate a new runbook anyway" affordance creates one only on explicit confirmation; there is no auto-suppressing "existing covers" verdict, fm#1030)

If eligible, `ConversionService.convert_from_case()` runs as a fire-and-forget background task. The draft appears in the Dashboard under Knowledge Base > Drafts.

**ClosureReadiness** (`assess_closure_readiness(case)`) — investigation summary for the CLOSED confirmation prompt.

Constructed class (not an enum):

```python
# Constructor: ClosureReadiness(verdict, message)
class ClosureReadiness:
    # Verdict values:
    #   "has_substance"  — Investigation produced meaningful work → show summary
    #   "trivial"        — Minimal data → warn user before closing
    verdict: str
    message: str  # Human-facing summary text
```

Summarizes what was accomplished: evidence count, hypotheses explored, milestones completed, root cause (if identified), and solutions (if any). Used by both the dropdown and NLP CLOSED paths to show a meaningful confirmation prompt before the user commits to an irreversible closure. The actual CLOSURE_SUMMARY report is generated only after the user confirms.

### 1.6 ProblemVerification

```python
class ProblemVerification(BaseModel):
    """
    The verified problem, as the investigation opened it (Gate 1) and as its
    statement has stood since. Created at INQUIRY → INVESTIGATING.

    Every value is read from what the case itself recorded. A field the record
    has no value for is None, never a default that looks like an assessment.
    """

    symptom_statement: str = Field(
        description="User's description of the problem"
    )

    severity: Optional[str] = Field(
        default=None,
        description=(
            "CRITICAL | HIGH | MEDIUM | LOW, from the user's problem "
            "confirmation (severity_guess). None when not assessed."
        ),
    )
    temporal_state: Optional[TemporalState] = Field(
        default=None,
        description="ONGOING | HISTORICAL, as reported at Gate 1"
    )

    urgency_level: UrgencyLevel = Field(
        default=UrgencyLevel.UNKNOWN,
        description="CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN, from the preliminary urgency"
    )

    # Diagnostic feasibility (advisory)
    rca_infeasible: bool = Field(
        default=False,
        description=(
            "Advisory signal: root cause analysis is infeasible for this problem. "
            "Set by the LLM during verification when the problem involves "
            "uncontrollable external dependencies, deprecated/EOL systems, "
            "or known intractable conditions where mitigation is the accepted strategy. "
            "Does NOT affect path selection — influences post-mitigation agent behavior only."
        ),
    )
    rca_infeasible_rationale: Optional[str] = Field(
        default=None,
        description=(
            "Why RCA is infeasible. Populated by the LLM when rca_infeasible=True. "
            "Examples: 'Black-box 3rd-party API with no internal telemetry', "
            "'System scheduled for decommission — user declined RCA', "
            "'Known transient network jitter — retry loop is accepted strategy'."
        ),
        max_length=500,
    )

    # Statement lifecycle — written only by core/investigation/problem_status:
    # statement_history and invalidation; a pending revision is the revision
    # offer on Case.offer_record, opened and answered only by problem_status
    # (see investigation-lifecycle-logic.md §1.4.1).
```

**Severity and urgency are different axes.** `severity` is the user's own
assessment from the problem confirmation and is null when none was given;
`urgency_level` is the business-impact urgency from the preliminary urgency.
Urgency never substitutes for severity: a case whose confirmation said
`severity_guess: "unknown"` has `severity = None` whatever its urgency, and an
explicit `"medium"` is kept as `MEDIUM`. The API serves both lowercase, null
when not assessed (`urgency_level` serves null for `UNKNOWN`).

**Fields the record does not carry.** Scope and timeline facts beyond Gate 1's
`temporal_state` (affected services, users and regions, user impact,
start/notice/resolve times, duration), change correlations (`recent_changes`, `correlations`,
`correlation_confidence`), `symptom_indicators`, `urgency_factors` and
`verified_at`/`verification_confidence` were once designed here and never had a
writer or a reader, so they were removed rather than left to be mistaken for
data. Old stored records that still carry those keys load unchanged (the model
ignores unknown keys). `affected_services` went last (#1880). It had two
readers, the KB rerank boost and case-to-runbook conversion, and both wanted a
runbook's `service`, the technology. The field meant the user's own service.
The user names that in INQUIRY, and it lives in the problem statement.
Conversion now infers the technology from the source material, and the rerank
boost's designed source is the copilot page context.

**Design Decision: `rca_infeasible` as Advisory Signal**

Root cause analysis is sometimes infeasible — uncontrollable external dependencies (black-box 3rd-party APIs), deprecated systems scheduled for decommission, or known intractable conditions where a retry loop is the accepted permanent strategy.

`rca_infeasible` is a **boolean + rationale** rather than a taxonomy enum (e.g., `UNCONTROLLABLE_EXTERNAL`, `DEPRECATED_LEGACY`). This avoids a growing taxonomy that requires prompt/test updates for each new category. The rationale string captures the "why" for context. A later reply clears both with `false` and a rationale; an answer without one (`false` alone, `true` alone) erases nothing that is stored (#3734).

**What it does:** After a mitigation is verified or declared stable, if `rca_infeasible=True` and the cause remains uncertain, the agent proposes closure instead of pushing further RCA, leading with the mitigation's record (#2100): *"The problem was observed relieved after the mitigation (turn 7). Since [rationale], shall we close this case?"*

**What it does NOT do:**

- Does not select an investigation path — there is no path fork (unified opportunistic flow)
- Does not force closure — user can still request RCA
- Does not skip hypothesis formulation — lightweight hypotheses still have diagnostic value
- Does not create a new terminal state — uses existing `CLOSED(closed_rca_infeasible)`

See [Investigation Lifecycle Logic §2](./investigation-lifecycle-logic.md#2-mitigation-as-an-insert) for behavioral specification.

```python
class UrgencyLevel(str, Enum):
    """Problem urgency level for routing decisions"""
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"
```

### 1.7 InquiryData

> **Illustrative subset** — the canonical `InquiryData` in `faultmaven/modules/case/domain/models/problem.py` additionally exposes `preliminary_urgency: Optional[PreliminaryUrgency]`.

```python
class InquiryData(BaseModel):
    """
    Pre-investigation inquiry phase data.
    Captures early problem exploration before formal investigation commitment.
    """

    # NOTE: initial_description REMOVED (v2.0)
    # Reason: Violates LLM/System-only principle (accumulated raw user input)
    # Instead: System provides conversation history in prompt,
    #          LLM creates proposed_problem_statement directly

    problem_confirmation: Optional[ProblemConfirmation] = Field(
        default=None,
        description="Agent's initial understanding of the problem"
    )

    # ============================================================
    # Problem Statement Confirmation Workflow
    # ============================================================
    proposed_problem_statement: Optional[str] = Field(
        default=None,
        description="""
        Agent's formalized problem statement - ITERATIVE REFINEMENT pattern.

        UI Display:
        - When None: Display "To be defined" or blank (no problem detected yet)
        - When set: Display the statement text

        LLM creates and revises based on conversation until user confirms without reservation.
        Becomes immutable once problem_statement_confirmed = True.
        See investigation-lifecycle-logic.md §1.2 for the iterative refinement pattern.
        """,
        max_length=1000
    )

    problem_statement_confirmed: bool = Field(
        default=False,
        description="User confirmed the formalized problem statement"
    )

    problem_statement_confirmed_at: Optional[datetime] = Field(
        default=None,
        description="When user confirmed the problem statement"
    )

    inquiry_turns: int = Field(
        default=0,
        description="Number of turns spent in inquiry phase"
    )

class ProblemConfirmation(BaseModel):
    """Agent's initial problem understanding during inquiry"""
    problem_type: str = Field(
        description="Category or type of problem"
    )
    severity_guess: str = Field(
        description=(
            "Initial severity assessment: critical | high | medium | low | unknown. "
            "NOTE: lowercase, 5 values. At INQUIRY → INVESTIGATING, 'unknown' "
            "maps to `ProblemVerification.severity = None` (not assessed); the "
            "other four are stored upper-case."
        )
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
```

### 1.8 Solution

```python
class Solution(BaseModel):
    """
    Proposed or applied solution to the problem.
    May be mitigation (quick fix) or root cause fix (permanent solution).
    """

    solution_id: str = Field(default_factory=lambda: f"sol_{uuid4().hex[:12]}")

    # ============================================================
    # Solution Type
    # ============================================================
    solution_type: SolutionType

    # ============================================================
    # Solution Details
    # ============================================================
    title: str = Field(
        description="Short solution title"
    )

    immediate_action: Optional[str] = Field(
        default=None,
        description="Quick fix or mitigation (for MITIGATION path)"
    )

    longterm_fix: Optional[str] = Field(
        default=None,
        description="Permanent solution (the durable fix, as opposed to a mitigation workaround)"
    )

    # ============================================================
    # Implementation
    # ============================================================
    implementation_steps: List[str] = Field(
        default_factory=list,
        description="Step-by-step implementation instructions"
    )

    commands: List[str] = Field(
        default_factory=list,
        description="Commands to execute (if applicable)"
    )

    risks: List[str] = Field(
        default_factory=list,
        description="Risks or side effects of this solution"
    )

    # ============================================================
    # Lifecycle
    # ============================================================
    proposed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    proposed_by: str = Field(
        default="agent",
        description="Who proposed: 'agent' or user_id"
    )

    applied_at: Optional[datetime] = Field(
        default=None,
        description="When solution was applied"
    )

    applied_by: Optional[str] = Field(
        default=None,
        description="Who applied the solution"
    )

    verified_at: Optional[datetime] = Field(
        default=None,
        description="When solution effectiveness was verified"
    )

    # Verification
    verification_method: Optional[str] = Field(
        default=None,
        description="How solution was verified: metrics | logs | manual_test | etc."
    )

    verification_evidence_id: Optional[str] = Field(
        default=None,
        description="Evidence ID that verified solution effectiveness"
    )

    effectiveness: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="How well solution worked (0.0-1.0)"
    )

class SolutionType(str, Enum):
    """Type of solution"""
    ROLLBACK = "rollback"              # Revert deployment or change
    CONFIG_CHANGE = "config_change"    # Update configuration
    RESTART = "restart"                # Restart service or component
    SCALING = "scaling"                # Scale resources up/down
    CODE_FIX = "code_fix"              # Fix code bug
    WORKAROUND = "workaround"          # Temporary workaround
    INFRASTRUCTURE = "infrastructure"  # Infrastructure change
    DATA_FIX = "data_fix"              # Fix data corruption or inconsistency
    OTHER = "other"                    # Other solution type
```

### 1.9 ProposedAction and ActionAttempt

```python
class InvestigationActionType(str, Enum):
    """Type of proposed action."""
    MITIGATION = "mitigation"   # Temp fix → compliance triggers DIAGNOSIS → MITIGATION
    SOLUTION = "solution"       # Permanent fix → compliance triggers DIAGNOSIS → TREATMENT
    DIAGNOSTIC = "diagnostic"   # Data collection → no stage transition on compliance

class ProposedAction(BaseModel):
    """
    A concrete action proposed by the agent for the user to execute.

    ProposedActions are created when the agent proposes a solution (via SolutionToAdd).
    User compliance with a proposed action triggers gate milestone
    transitions via compliance detection. The user's action IS acceptance —
    no explicit confirmation step required.
    """
    action_id: str = Field(default_factory=lambda: f"act_{uuid4().hex[:12]}")
    case_id: str = Field(description="Case this action belongs to")
    action_type: InvestigationActionType
    description: str = Field(description="Human-readable description of the proposed action", max_length=2000)
    commands: List[str] = Field(default_factory=list, description="Specific commands for the user to execute")
    proposed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    proposed_in_turn: int = Field(description="Turn number when this action was proposed")
    state: str = Field(default="pending", description="pending | accepted | rejected | superseded")
                                       # rejected: a relief offer the user declined, or said cannot be
                                       # carried out, written only by the stage gate's relief answer (#3332, #3425)
    declined_in_turn: Optional[int]    # the turn of that decline
    unavailable_in_turn: Optional[int] # the turn the user said it cannot be carried out (#3425)
    superseded_in_turn: Optional[int]  # turn the engine superseded this action (INV-32)
    superseded_reason: Optional[str]   # 'reproposal' | 'license_lost' (forensic; only pending actions render)
    reported_done_in_turn: Optional[int]  # INV-49 (#3039): the turn the user reported carrying it out when the
                                          # report registered no fix (a downgraded DIAGNOSTIC); registers nothing;
                                          # kept when the action registers by name (#3039 R2); read by the deferral
                                          # refusal, an attempt's reported_in_turn and the previous_message decision

class ActionAttempt(BaseModel):
    """
    Records a user's attempt to execute a ProposedAction.

    When the user submits results after executing (or attempting to execute)
    a proposed action, an ActionAttempt is created. Compliance detection
    analyzes the attempt to determine if gate milestones should be set.

    The compliance flags on InvestigationProgress represent the current cycle;
    the action_attempts list provides history. The mitigation gate is a
    single forward-only `MitigationRecord` (accepted/verified are never
    reset); the completed mitigation attempt remains in the list.
    """
    attempt_id: str = Field(default_factory=lambda: f"att_{uuid4().hex[:12]}")
    action_id: str = Field(description="ProposedAction this attempt relates to")
    user_message: str = Field(description="The user's message containing attempt results", max_length=10000)
    submitted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    compliance_detected: bool = Field(default=False, description="Whether user appears to have executed the proposed action")
    compliance_confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="Confidence that user complied")
```

### 1.10 WorkingConclusion

```python
class WorkingConclusion(BaseModel):
    """
    Agent's current best understanding of the problem.
    Updated iteratively as investigation progresses.
    Less authoritative than RootCauseConclusion.
    """

    statement: str = Field(
        description="Current conclusion statement"
    )

    likelihood: float = Field(
        ge=0.0,
        le=1.0,
        description="Likelihood of this conclusion (0.0-1.0)"
    )

    reasoning: str = Field(
        description="Why agent believes this conclusion"
    )

    supporting_evidence_ids: List[str] = Field(
        default_factory=list,
        description="Evidence IDs supporting this conclusion"
    )

    caveats: List[str] = Field(
        default_factory=list,
        description="Limitations or uncertainties"
    )

    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    supersedes_conclusion_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp of previous conclusion this replaces"
    )
```

### 1.11 RootCauseConclusion

```python
class RootCauseConclusion(BaseModel):
    """
    Final determination of root cause.
    More authoritative than WorkingConclusion.
    Created when cause_state becomes IDENTIFIED.
    """

    root_cause: str = Field(
        description="Definitive statement of root cause"
    )

    likelihood: float = Field(
        ge=0.0,
        le=1.0,
        description="Numeric confidence score (0.0-1.0)"
    )

    confidence_level: ConfidenceLevel = Field(
        description=(
            "Categorical confidence (stored field, not computed). "
            "Cross-validated against `likelihood` by a model_validator: callers must "
            "supply both, and the validator rejects mismatched pairs. Use "
            "ConfidenceLevel.from_score(likelihood) when constructing if you want "
            "the canonical mapping."
        )
    )

    mechanism: str = Field(
        description="How this root cause produced the symptom"
    )

    evidence_basis: List[str] = Field(
        default_factory=list,
        description="Evidence IDs supporting this conclusion"
    )

    validated_hypothesis_id: Optional[str] = Field(
        default=None,
        description="Hypothesis ID validated (if identified via hypothesis testing)"
    )

    contributing_factors: List[str] = Field(
        default_factory=list,
        # Engine-derived (#1096): the VALIDATED nodes co-necessary (M7 AND-set)
        # with the chain this conclusion mirrors. Never LLM-authored.
        description="The cause's co-necessary conditions, read from the graph"
    )

    determined_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    determined_by: str = Field(
        default="agent",
        description="Who determined: 'agent' or user_id"
    )

class ConfidenceLevel(str, Enum):
    """Confidence level in root cause determination"""
    SPECULATION = "speculation"     # < 0.5 confidence
    PROBABLE = "probable"           # 0.5-0.69 confidence
    CONFIDENT = "confident"         # 0.7-0.89 confidence
    VERIFIED = "verified"           # ≥ 0.9 confidence

    @staticmethod
    def from_score(score: float) -> 'ConfidenceLevel':
        """Convert numeric score to categorical level"""
        if score < 0.5:
            return ConfidenceLevel.SPECULATION
        elif score < 0.7:
            return ConfidenceLevel.PROBABLE
        elif score < 0.9:
            return ConfidenceLevel.CONFIDENT
        else:
            return ConfidenceLevel.VERIFIED
```

### 1.12 JournalEntry (Investigation Journal)

```python
class JournalEntry(BaseModel):
    """A single append-only entry in the investigation journal.

    Captures a distilled insight, decision, or context the agent needs
    to remember across the entire investigation. The prompt renders the
    journal under a token budget; how it is cut:
    ``prompt-token-budget-allocation.md`` §5.2.
    """

    turn: int
    entry_type: Literal[
        "finding", "decision", "user_context",
        "ruled_out", "blocker", "milestone"
    ]
    content: str  # max 200 chars
    evidence_id: Optional[str] = None
    hypothesis_id: Optional[str] = None
```

Stored on `Case.investigation_journal` (append-only list) and persisted in the metadata JSONB blob. Included in every investigating prompt: the standing entries (`blocker`, `user_context`) as a reserved `<standing_facts>` block, the narrative rest as an `<investigation_journal>` block cut under budget pressure by whole entries (#3413; `prompt-token-budget-allocation.md` §5.2).

See **[Investigation Journal](./investigation-journal.md)** for the canonical design: entry-type taxonomy with examples, creation rules, LLM-context injection format, and the Phase 2/3 implementation plan.

### 1.13 EscalationState

```python
class EscalationState(BaseModel):
    """
    Investigation escalated to human expert.
    Tracks escalation lifecycle and resolution.
    """

    escalation_type: EscalationType

    reason: str = Field(
        description="Why escalation was needed"
    )

    escalated_to: Optional[str] = Field(
        default=None,
        description="Team or person escalated to"
    )

    escalated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    # ============================================================
    # Context Transfer
    # ============================================================
    context_summary: str = Field(
        description="Summary of investigation so far for escalation recipient"
    )

    key_findings: List[str] = Field(
        default_factory=list,
        description="Key findings to communicate to expert"
    )

    # ============================================================
    # Resolution
    # ============================================================
    resolution: Optional[str] = Field(
        default=None,
        description="How escalation was resolved"
    )

    resolved_at: Optional[datetime] = Field(
        default=None,
        description="When escalation was resolved"
    )

    @property
    def is_active(self) -> bool:
        """Check if escalation is still active"""
        return self.resolved_at is None

class EscalationType(str, Enum):
    """Type of escalation"""
    EXPERTISE_REQUIRED = "expertise_required"      # Need domain expert
    PERMISSIONS_REQUIRED = "permissions_required"  # Need elevated permissions
    NO_PROGRESS = "no_progress"                    # Stuck, need help
    USER_REQUEST = "user_request"                  # User explicitly escalated
    CRITICAL_SEVERITY = "critical_severity"        # Too critical for agent-only
    OTHER = "other"                                # Other escalation reason
```

### 1.14 DocumentationData

```python
class DocumentationData(BaseModel):
    """
    Documentation generated when case closes.
    Captures lessons learned and knowledge for future reference.
    """

    documents_generated: List[GeneratedDocument] = Field(
        default_factory=list,
        description="Documents created from this case"
    )

    runbook_entry: Optional[str] = Field(
        default=None,
        description="Runbook entry created from this case"
    )

    lessons_learned: List[str] = Field(
        default_factory=list,
        description="Key takeaways from investigation"
    )

    what_went_well: List[str] = Field(
        default_factory=list,
        description="Positive aspects of investigation"
    )

    what_could_improve: List[str] = Field(
        default_factory=list,
        description="Areas for improvement"
    )

    preventive_measures: List[str] = Field(
        default_factory=list,
        description="How to prevent recurrence"
    )

    monitoring_recommendations: List[str] = Field(
        default_factory=list,
        description="Monitoring/alerts to add"
    )

    generated_at: Optional[datetime] = Field(
        default=None,
        description="When documentation was generated"
    )

    generated_by: str = Field(
        default="agent",
        description="Who generated: 'agent' or user_id"
    )

class GeneratedDocument(BaseModel):
    """A generated document from the case"""
    document_id: str = Field(
        default_factory=lambda: f"doc_{uuid4().hex[:12]}",
        description="Unique document identifier"
    )
    document_type: DocumentType
    title: str = Field(description="Document title")
    content_ref: str = Field(
        description="Reference to document content (S3 URI, file path, etc.)"
    )
    generated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    format: str = Field(
        default="markdown",
        description="Document format: markdown | pdf | html | json | other"
    )
    size_bytes: Optional[int] = Field(
        default=None,
        description="Document size in bytes"
    )

class DocumentType(str, Enum):
    """Type of generated document."""
    RUNBOOK = "runbook"
    CHAT_SUMMARY = "chat_summary"
    TIMELINE = "timeline"
    EVIDENCE_BUNDLE = "evidence_bundle"
    OTHER = "other"
```

---

## 2. Evidence Model

> **Evidence model — canonical references**
>
> - **Data model:** [evidence-driven-investigation-framework.md §5](./evidence-driven-investigation-framework.md#5-evidence-model)
> - **DB schema:** [data-and-storage/schemas/case-schema.md](../data-and-storage/schemas/case-schema.md) §"Evidence"
> - **Preprocessing pipeline:** [data-processing/data-preprocessing-design-specification.md](../data-processing/data-preprocessing-design-specification.md)
> - **Pipeline flows + sequence diagrams:** [data-processing/evidence-flow-architecture.md](../data-processing/evidence-flow-architecture.md)
>
> Categories: `symptom_evidence`, `causal_evidence`, `symptom_absence_evidence`, `causal_absence_evidence`. Source is expressed by `Evidence.source_type` + `Evidence.source_file_id`; the `evidence_source_invariant` DB CHECK requires `source_file_id IS NOT NULL OR source_type = 'engine_inference'` (the engine's own M6 row; chat messages are claims, never evidence — #1930).

### 2.1 Evidence Fields Used by Investigation Engine

The investigation engine primarily interacts with these `Evidence` fields:

```python
# Evidence fields the investigation engine reads/writes directly
evidence_id: str                 # Reference in LLM responses
category: EvidenceCategory       # Determines milestone advancement
summary: str                     # Brief description (<500 chars, NOT NULL)
extract: Optional[str]           # Verbatim quote that grounds the summary
analysis: Optional[str]          # LLM-written interpretation of the evidence
primary_purpose: Optional[str]   # What this evidence is intended to establish

# Source identification
source_type: EvidenceSourceType  # logs | metrics | configuration | code | text |
                                 # image | engine_inference
source_file_id: Optional[str]    # FK → UploadedFile (NULL only when
                                 # source_type='engine_inference')

# Hypothesis evaluation lives on HypothesisEvidenceLink, not on Evidence.
# See the table immediately below for the full move map.

# Milestone tracking
advances_milestones: List[str]   # System-inferred from category
collected_at_turn: int           # Turn this evidence was added
collected_at: datetime
collected_by: Optional[str]
is_primary: bool                 # Marked as a primary piece of evidence

# Processing metadata
processing_mode: Optional[str]
reliability_score: Optional[float]
vectorized: bool                 # Whether the source file has been vectorized
                                 # (gated by Evidence.source_file_id → UploadedFile)
```

**Fields previously listed here that live on other models:**

| Field | Where it actually lives | Why |
| ----- | ----------------------- | --- |
| `data_type` | `UploadedFile.data_type` | File-level classification produced by preprocessing; Evidence rows reference it via `source_file_id → UploadedFile`. |
| `original_filename` | `UploadedFile.filename` | Same: file-level attribute, accessed via the FK. |
| `content_ref` | `UploadedFile.storage_ref` | Storage pointer is on the file, not the per-extract Evidence row. |
| `tests_hypothesis_id` | `HypothesisEvidenceLink.hypothesis_id` | Hypothesis–evidence is many-to-many. The junction row carries the link. |
| `stance` | `HypothesisEvidenceLink.stance` | One Evidence can support hypothesis A and refute hypothesis B; stance is per-link, not per-evidence. |
| `stance_confidence` | `HypothesisEvidenceLink.stance_confidence` | Same: per-link. |

This split was finalized by [migration 010 (strict evidence-model redesign)](../data-and-storage/schemas/case-schema.md). Pipeline tools that need any of the above fields read them through `source_file_id` (for file-level data) or through `hypothesis.evidence_links` (for hypothesis-side data).

### 2.2 Evidence Stance

```python
class EvidenceStance(str, Enum):
    """
    Simplified 3-state stance for LLM consistency.

    Use stance_confidence (0.0-1.0) for granularity instead of
    STRONGLY_SUPPORTS vs SUPPORTS distinctions, which LLMs score inconsistently.

    NEUTRAL stance handling:
    NEUTRAL evidence links are stored for audit trail completeness but do NOT
    affect hypothesis confidence calculations. Only SUPPORTS and REFUTES stances
    modify the hypothesis likelihood score.
    """
    SUPPORTS = "supports"
    """Evidence supports the hypothesis. Increases likelihood by +0.15."""

    REFUTES = "refutes"
    """Evidence contradicts the hypothesis. Decreases likelihood by -0.20."""

    NEUTRAL = "neutral"
    """Evidence neither supports nor refutes. Stored for audit trail, no confidence effect."""
```

---

## 3. Hypothesis Workflow

### 3.1 Hypothesis Schema

```python
class Hypothesis(BaseModel):
    """Hypothesis for systematic root cause exploration"""

    hypothesis_id: str = Field(default_factory=lambda: f"hyp_{uuid4().hex[:12]}")
    statement: str
    category: HypothesisCategory
    state: HypothesisState
    likelihood: float = Field(ge=0.0, le=1.0)

    # Evidence relationships (many-to-many via HypothesisEvidenceLink)
    # Each list entry is a row from the hypothesis_evidence junction table
    # binding (hypothesis_id, evidence_id, stance, stance_confidence, reasoning).
    evidence_links: List[HypothesisEvidenceLink] = Field(default_factory=list)

    # Computed properties (filter evidence_links by stance)
    @property
    def supporting_evidence(self) -> List[str]:
        return [link.evidence_id for link in self.evidence_links
                if link.stance == EvidenceStance.SUPPORTS]

    @property
    def refuting_evidence(self) -> List[str]:
        return [link.evidence_id for link in self.evidence_links
                if link.stance == EvidenceStance.REFUTES]

    # Metadata
    generated_at_turn: int
    generation_mode: HypothesisGenerationMode
    rationale: str

    # Testing history
    tested_at: Optional[datetime] = None
    concluded_at: Optional[datetime] = None

class HypothesisCategory(str, Enum):
    """Hypothesis categories for anchoring detection"""
    CODE = "code"
    CONFIG = "config"
    ENVIRONMENT = "environment"
    NETWORK = "network"
    DATA = "data"  # Data quality, corruption, consistency
    DATABASE = "database"  # Database performance, queries, indexes
    HARDWARE = "hardware"
    SECURITY = "security"  # Security issues, authentication/authorization failures
    EXTERNAL = "external"
    HUMAN = "human"
    OTHER = "other"  # Doesn't fit above categories

class HypothesisState(str, Enum):
    ACTIVE = "active"           # Under active investigation — the state every hypothesis is formed in, and only on a verified problem
    VALIDATED = "validated"     # Derived from the chain ROOT node being VALIDATED (project_hypothesis_states_from_roots — sole producer); no flat likelihood threshold
    REFUTED = "refuted"         # Explicit refute (user/LLM via refute_hypothesis) or the M6 net-refuted machinery; no flat likelihood threshold
    INCONCLUSIVE = "inconclusive"  # likelihood 0.3–0.5 + stagnant 3+ turns (no evidence change)
    RETIRED = "retired"         # Abandoned without disproof — set by LLM, system thresholds, or user intent (see transition table)
```

**Hypothesis state transitions — LLM-driven, system-automated, and user-intent paths:**

`ACTIVE → RETIRED` is the one transition with multiple legitimate paths. The LLM picks RETIRED for "no disproof" cases (the `HypothesisUpdate` schema accepts this — see the schema's `refutation_reason` docstring; note the engine's LLM-update consumer, `_apply_hypothesis_updates`, currently applies only the REFUTED + likelihood slice — emitted RETIRED transitions are accepted by the schema but not yet engine-applied). The system auto-retires on low confidence, anchoring drift, and deadlock repair. The engine sets RETIRED when the user explicitly clicks a retire DECIDE suggestion. All five paths converge on the same final state; only the rationale and the actor differ.

| Status | Trigger | Who sets it |
|---|---|---|
| (formed) → `ACTIVE` | LLM `hypotheses_to_add`, accepted only once `problem_status` is VERIFIED — read at the status the turn ends with, so a turn that verifies the symptom can form its hypotheses; refused (not queued) before that | LLM (structured output); gate `problem_status.cause_work_accepted` |
| `ACTIVE` → `VALIDATED` | Chain ROOT node reaches VALIDATED (2+ independent causal supports, or counterfactual confirmation) | **Engine** — `project_hypothesis_states_from_roots` (sole VALIDATED producer; runs after node-state settling and at the terminal confirm-stamp) |
| `ACTIVE` (state unchanged) | User clicks a "validate" DECIDE suggestion (`hypothesis_action` intent) | **Engine** — records a strong prior (`likelihood = 1.0`) + feedback; VALIDATED still comes only from the chain root, so the belief is realized once evidence validates that root (the definitive user confirmation is the RESOLVED handshake) |
| `ACTIVE` → `REFUTED` | LLM structured output (`HypothesisUpdate.status = REFUTED` + `refutation_reason`), applied only when an evidence row on record is linked REFUTES (unhedged) to the hypothesis or its chain, this turn or earlier, or a failed fix of it is recorded; otherwise refused with feedback (INV-47, #1911). Or M6: the evidence on the hypothesis and its chain refutes it (confident REFUTES strictly outnumber SUPPORTS, rows on record, engine rows excluded, #2106), or the failed-fix machinery | LLM, gated by the **Engine** (`_apply_pending_refutations`, after the turn's link passes) / **Engine** (`cause_refuted_by_evidence`, `demote_disconfirmed_cause_via_evidence`) |
| `ACTIVE` → `REFUTED` | User clicks a "refute" DECIDE suggestion (`hypothesis_action` intent), under the same rule: the click is a claim, so it refutes only what the record already refutes | **Engine** (delegates to `hypothesis_manager.refute_hypothesis(...)` with `reason=user_message` and the refuting evidence ids) |
| `ACTIVE` → `INCONCLUSIVE` | likelihood 0.3–0.5 **and** `iterations_without_progress ≥ 3` | **System-automated** (`hypothesis_manager.py`) |
| `ACTIVE` → `RETIRED` | LLM judgment: abandoning without disproof (no `refutation_reason` required) | LLM (structured output via `HypothesisUpdate.status = RETIRED`) |
| `ACTIVE` → `RETIRED` | likelihood < 0.30 when a likelihood update lands (evidence link or model update) or a REFUTES link firms past the hedge bar at an unchanged stance (then only when the likelihood without its self-hedged refutes is also below 0.30); while a self-hedged REFUTES link stands, an evidence link, a model update that restates or raises it, or a REFUTES link crossing the hedge bar retires it only when the likelihood its other links give (hedged refutes left out) is also below 0.30, and a model update that lowers it by 0.05 or more retires as before (#2154) | **System-automated** (`hypothesis_manager.py`, `check_state_transition`) |
| `ACTIVE` → `RETIRED` | Anchoring prevention — fixation: 4+ hypotheses in one category, 2+ stalled for 3+ iterations, or the top hypothesis stalled for 3+ iterations below 0.70 | **System-automated** (`hypothesis_manager.py`, `force_alternative_generation`: retires every flagged hypothesis stalled for 2+ iterations, except one whose chain root is validated or count-held; stands down while recently requested evidence is outstanding, with a cooldown) |
| `ACTIVE` → `RETIRED` | Age-out — no standing causal support, stagnant for 3+ iterations, likelihood < 0.30 | **System-automated** (`hypothesis_manager.py`, `retire_if_aged_out`, from housekeeping; the same stand-down and root protections as anti-anchoring) |
| `INCONCLUSIVE` → `RETIRED` | Deadlock repair — all hypotheses inconclusive, repair retires them en masse to free the LLM to generate fresh ones | **System-automated** (`progress_monitor.py:691`) |
| `ACTIVE` → `RETIRED` | User clicks a "retire" DECIDE suggestion (`hypothesis_action` intent) | **Engine** (sets `retirement_reason = user_message`) |

The system-automated `INCONCLUSIVE` and low-confidence `RETIRED` transitions run after each likelihood update (`update_likelihood_from_evidence`, `update_hypothesis_likelihood`), the latter under the self-hedged REFUTES hold its table row states, except that a link landing on a hypothesis whose refutation is pending in the same emission holds them (`link_evidence(hold_state=True)`) until the refutation is judged (#1911). Stagnation decay does not run them: a hypothesis decayed below 0.30 stays ACTIVE until an update lands, and age alone retires only through the guarded paths — anti-anchoring, and the age-out once the full stagnation horizon has passed. Wiring the threshold check into decay would retire a 0.30 prior on its first decay step, bypassing those paths' horizon, stand-down and root-protection guards. They are mechanically applied thresholds, not LLM judgment calls — they prevent stale low-confidence hypotheses from consuming LLM context across turns when no new evidence is advancing them. The user-intent paths apply **before** LLM processing on the same turn so the agent's reply sees the updated hypothesis and can acknowledge it (retire applies the state change directly; refute applies it only when the record already refutes the hypothesis, INV-47; validate records a strong prior — `likelihood = 1.0` — since VALIDATED is derived solely from the chain root) — see [Choice-Response Resolution §5.2](./choice-response-resolution.md#52-state-transitions-applied-by-the-engine).

```python
class HypothesisGenerationMode(str, Enum):
    OPPORTUNISTIC = "opportunistic"
    SYSTEMATIC = "systematic"
    FORCED_ALTERNATIVE = "forced_alternative"
```

There is no per-hypothesis evidence-requirement model. The evidence an investigation needs is an `EvidenceNeed` in a flat pool on the case, not anchored to a hypothesis. See [Evidence Needs Design](./evidence-needs-design.md) §9.1, "`EvidenceNeed` over `EvidenceRequest`".

### 3.2 Anchoring Detection

**Level 1: Hypothesis Category Anchoring** — detect when the agent is stuck testing the same hypothesis category (4+ REFUTED or INCONCLUSIVE hypotheses in the same `category`). The threshold (`category_anchoring_threshold=4`), repair action (ban the anchored category), and detection-flow placement within `ProgressMonitor.check_progress()` are canonical in:

See **[Progress Transparency — Agent State Repair](./progress-transparency.md#agent-state-repair-exception-handling)** (HYPOTHESIS_ANCHORING row + threshold + repair-flow diagram).

**Level 2: Evidence Purpose Anchoring**

```python
def detect_evidence_anchoring(case: Case) -> Optional[str]:
    """Detect if agent stuck requesting same evidence category"""

    recent_turns = case.turn_history[-4:]
    recent_evidence = []
    for turn in recent_turns:
        recent_evidence.extend(turn.evidence_added)

    if len(recent_evidence) >= 4:
        categories = [e.category for e in case.evidence if e.evidence_id in recent_evidence]
        if len(set(categories)) == 1:
            cat = categories[0]
            if cat == EvidenceCategory.SYMPTOM_EVIDENCE:
                return "Requested symptom verification 4 times. Move to root cause investigation."

    return None
```

---
