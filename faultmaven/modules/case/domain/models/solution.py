from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, List, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from .causal import InterventionQuadrant

if TYPE_CHECKING:
    from .case import Case
    from .outcome import CaseOutcome

# ============================================================
# Solution Models (Section 7)
# ============================================================


class SolutionType(str, Enum):
    """Type of solution/mitigation"""

    ROLLBACK = "rollback"
    """Revert to previous version/state"""

    CONFIG_CHANGE = "config_change"
    """Modify configuration settings"""

    RESTART = "restart"
    """Restart service/component"""

    SCALING = "scaling"
    """Scale resources (increase/decrease)"""

    CODE_FIX = "code_fix"
    """Fix code bug (requires deployment)"""

    WORKAROUND = "workaround"
    """Temporary workaround (not root fix)"""

    INFRASTRUCTURE = "infrastructure"
    """Infrastructure changes (servers, networking, etc.)"""

    DATA_FIX = "data_fix"
    """Fix data corruption or inconsistency"""

    OTHER = "other"
    """Does not fit above categories"""


class Solution(BaseModel):
    """
    Proposed or applied solution/mitigation.
    """

    solution_id: str = Field(
        default_factory=lambda: f"sol_{uuid4().hex[:12]}",
        description="Unique solution identifier",
        pattern=r"^sol_[a-f0-9]{12}$",
    )

    # ============================================================
    # Solution Type
    # ============================================================
    solution_type: SolutionType = Field(description="Type of solution")

    # ============================================================
    # Causal-graph linkage (Two-Dimensional Hypothesis Methodology §7.4, §9.1)
    # ------------------------------------------------------------
    # Which causal node this intervention acts on, and which intervention
    # quadrant it occupies. Phase 1 adds these additively; the engine sets and
    # enforces them in Phase 2 (M5: a REMEDIATION solution requires its node's
    # root to be validated; mitigation/defensive interceptions are exempt).
    # ============================================================
    node_id: Optional[str] = Field(
        default=None,
        description="Causal node this solution remediates or intercepts",
    )

    quadrant: Optional[InterventionQuadrant] = Field(
        default=None,
        description=(
            "Intervention quadrant (§7.4): remediation (perm@root) / "
            "defensive_fix (perm@intermediate) / mitigation (temp@intermediate) "
            "/ loop_break."
        ),
    )

    # ============================================================
    # Solution Details
    # ============================================================
    title: str = Field(description="Short solution title", min_length=1, max_length=200)

    immediate_action: Optional[str] = Field(
        default=None,
        description="Quick fix or mitigation (temporary)",
        max_length=2000,
    )

    longterm_fix: Optional[str] = Field(
        default=None, description="Permanent solution (comprehensive)", max_length=2000
    )

    # ============================================================
    # Implementation
    # ============================================================
    implementation_steps: List[str] = Field(
        default_factory=list, description="Step-by-step implementation instructions"
    )

    commands: List[str] = Field(
        default_factory=list, description="Specific commands to execute"
    )

    risks: List[str] = Field(
        default_factory=list, description="Risks or side effects of this solution"
    )

    # ============================================================
    # Lifecycle
    # ============================================================
    proposed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="When solution was proposed",
    )

    proposed_by: str = Field(
        default="agent", description="Who proposed: 'agent' or user_id"
    )

    applied_at: Optional[datetime] = Field(
        default=None, description="When solution was applied"
    )

    applied_by: Optional[str] = Field(
        default=None, description="Who applied the solution"
    )

    verified_at: Optional[datetime] = Field(
        default=None, description="When solution effectiveness was verified"
    )

    # ============================================================
    # Verification
    # ============================================================
    verification_method: Optional[str] = Field(
        default=None, description="How effectiveness was verified", max_length=500
    )

    verification_evidence_id: Optional[str] = Field(
        default=None, description="Evidence ID proving solution worked"
    )

    effectiveness: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="How well solution worked (0.0 = failed, 1.0 = perfect)",
    )

    # ============================================================
    # Validation
    # ============================================================
    @model_validator(mode="after")
    def solution_content_required(self):
        """Ensure solution has actionable content"""
        immediate = self.immediate_action
        longterm = self.longterm_fix
        steps = self.implementation_steps
        commands = self.commands

        if not any([immediate, longterm, steps, commands]):
            raise ValueError(
                "Solution must have at least one of: immediate_action, longterm_fix, implementation_steps, or commands"
            )

        return self

    @model_validator(mode="after")
    def verification_consistency(self):
        """Ensure verification fields are consistent"""
        verified_at = self.verified_at
        effectiveness = self.effectiveness

        if verified_at and effectiveness is None:
            raise ValueError("verified_at requires effectiveness score")

        if effectiveness is not None and not verified_at:
            raise ValueError("effectiveness requires verified_at")

        return self


# ============================================================
# Proposed Action Models (Evidence-Driven Framework)
# ============================================================


class InvestigationActionType(str, Enum):
    """Type of action proposed during investigation."""

    MITIGATION = "mitigation"
    """Temporary fix to stop the bleeding."""

    SOLUTION = "solution"
    """Permanent fix based on root cause analysis."""

    DIAGNOSTIC = "diagnostic"
    """Data collection or investigation action (does not trigger stage-gate milestones)."""


class ProposedAction(BaseModel):
    """
    A concrete action proposed by the agent for the user to execute.

    ProposedActions are the mechanism by which the agent communicates
    actionable next steps. User compliance with a proposed action
    triggers stage-gate milestone transitions via compliance detection.
    """

    action_id: str = Field(
        default_factory=lambda: f"act_{uuid4().hex[:12]}",
        description="Unique action identifier",
    )

    case_id: str = Field(description="Case this action belongs to")

    action_type: InvestigationActionType = Field(
        description="Whether this is a mitigation or solution action"
    )

    description: str = Field(
        description="Human-readable description of the proposed action",
        max_length=2000,
    )

    commands: List[str] = Field(
        default_factory=list,
        description="Specific commands for the user to execute",
    )

    proposed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="When the action was proposed",
    )

    proposed_in_turn: int = Field(
        description="Turn number when this action was proposed"
    )

    state: str = Field(
        default="pending",
        description=(
            "pending | accepted | rejected | superseded; rejected only by the "
            "stage gate's relief decline, of a relief offer (#3332)"
        ),
    )

    accepted_in_turn: Optional[int] = Field(
        default=None,
        description=(
            "Turn the user carried this action out AND it registered as the "
            "fix (state='accepted'): the turn "
            "the acceptance registered in, or the previous one when the model "
            "declared the user reported it in their previous message (#2427), "
            "so it can precede ``proposed_in_turn``. Distinct from "
            "``proposed_in_turn``, which is when the action was OFFERED — the "
            "user executes it a "
            "turn later in the ordinary flow (#987). Anything reasoning about "
            "what happened *after the fix* must key on this, not on the "
            "proposal turn, or pre-execution evidence from the offering turn "
            "reads as a post-fix outcome. None while pending/superseded, and "
            "on actions accepted before this field existed. A change the user "
            "carried out that did not register is ``reported_done_in_turn``."
        ),
    )

    reported_done_in_turn: Optional[int] = Field(
        default=None,
        description=(
            "Turn the user reported carrying this action out, when that report "
            "did NOT register it as a fix: an M5/3D-downgraded DIAGNOSTIC the "
            "gate refused (INV-49, #3039). A fact of the case, written once "
            "(the first report wins) and never cleared, kept when the action "
            "later registers by name (#3039 R2). It registers nothing: no "
            "gate, fix window or liveness consults it; ``accepted``/"
            "``accepted_in_turn`` remain the only record of a registered fix. "
            "Read by ``<pending_action>`` (which skips it), ``<user_changes>``, "
            "the closure line, the deferral refusal, an attempt's "
            "``reported_in_turn`` and one decision: an "
            "``accepted_fix_reported_in`` previous_message is not applied "
            "over a report older than the previous turn (INV-49)."
        ),
    )

    registered_in_turn: Optional[int] = Field(
        default=None,
        description=(
            "Turn the acceptance registered in, set only when it is later than "
            "``accepted_in_turn``: the model declared that the user reported "
            "carrying the fix out in their previous message (#2427). A cause "
            "posited by then can still have been the one the fix addressed."
        ),
    )

    # #2036 D2.3: what a SOLUTION acts on, settled once per turn after chain
    # emission (``response_application._settle_fix_attempts``).
    target_ids: List[str] = Field(
        default_factory=list,
        description=(
            "SOLUTION only: the causal nodes the fix acts on. A named "
            "``node_ref`` once it resolves, which nothing changes after; else, "
            "when the user runs it, the roots identified or count-held at the "
            "start of that turn; with none, the licence's cause, read from the "
            "turn's record and ``licence_ids``. A node off the graph is "
            "dropped here once the fix is kinded, when it is kinded or when "
            "pruned after; its kind stands."
        ),
    )
    target_named: bool = Field(
        default=False,
        description="SOLUTION only: ``target_ids`` came from the model's node_ref.",
    )
    licence_ids: Optional[List[str]] = Field(
        default=None,
        description=(
            "SOLUTION only: the root(s) of what M5 licensed the fix on when it "
            "was proposed, resolved after that apply's chain emission; never "
            "changed (a restatement keeps it), save that pruning a node drops "
            "it. None: not recorded (proposed before #2036 D2.3)."
        ),
    )
    licence_in_words: bool = Field(
        default=False,
        description=(
            "SOLUTION only: when proposed, its licence was a conclusion naming "
            "its cause in words only."
        ),
    )
    fix_kind: Optional[Literal["remediation", "interception"]] = Field(
        default=None,
        description=(
            "SOLUTION only, set once in the turn the user runs it and never "
            "recomputed, from records: 'remediation' when its targets meet the "
            "cause pool recorded at the start of the turn it ran in "
            "(``TurnProgress.cause_at_start``) or a ROOT in its ``licence_ids``, "
            "else 'interception', which relieves but never confirms a "
            "resolution. None before it runs, when that turn has no record, "
            "for an unnamed fix with no recorded licence and no root then "
            "(both from before #2036 D2.3), and with no target under a "
            "conclusion naming its cause in words: read as a remediation."
        ),
    )

    superseded_in_turn: Optional[int] = Field(
        default=None,
        description=(
            "Turn in which this action was superseded (state='superseded'). "
            "None while the action is live or if it left liveness another way."
        ),
    )

    declined_in_turn: Optional[int] = Field(
        default=None,
        description="Turn the user declined this relief offer (state='rejected').",
    )

    superseded_reason: Optional[
        Literal["reproposal", "license_lost", "stale_pending"]
    ] = Field(
        default=None,
        description=(
            "Why the engine superseded this action: 'reproposal' (a newer "
            "SOLUTION offer replaced it) or 'license_lost' (the established-"
            "cause license that admitted the offer fell — demotion, "
            "retraction, MECE hold, or proxy decay) — both SOLUTION-only and "
            "feeding the solution_offer_superseded_total metric label; or "
            "'stale_pending' (a shadowed DIAGNOSTIC ask retired when a "
            "SOLUTION it predated left pending state — withdrawn or accepted — "
            "so it cannot resurface in <pending_action>; feeds "
            "pending_action_superseded_stale_total instead; MITIGATION is "
            "cause-independent and never retired this way). Closed "
            "vocabulary keeps metric-label cardinality bounded. Forensic "
            "field; <pending_action> renders only pending actions."
        ),
    )

    downgrade_reason: Optional[str] = Field(
        default=None,
        description=(
            "If the engine downgraded action_type from the LLM's intent "
            "(e.g. MITIGATION → DIAGNOSTIC because no SYMPTOM_EVIDENCE "
            "existed yet), this carries the explanation. Rendered to the "
            "LLM via context_builder on the next turn so the agent can "
            "recover (gather the missing evidence and re-propose). None "
            "when no downgrade occurred."
        ),
        max_length=500,
    )

    @field_validator("state")
    @classmethod
    def valid_action_state(cls, v):
        allowed = ["pending", "accepted", "rejected", "superseded"]
        if v not in allowed:
            raise ValueError(f"state must be one of: {allowed}")
        return v


class ActionAttempt(BaseModel):
    """
    Records a user's attempt to execute a ProposedAction.

    When the user submits results after executing (or attempting to execute)
    a proposed action, an ActionAttempt is created. Compliance detection
    analyzes the attempt to determine if stage-gate milestones should be set.
    """

    attempt_id: str = Field(
        default_factory=lambda: f"att_{uuid4().hex[:12]}",
        description="Unique attempt identifier",
    )

    action_id: str = Field(description="ProposedAction this attempt relates to")

    user_message: str = Field(
        description="The user's message containing attempt results",
        max_length=10000,
    )

    submitted_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="When the attempt was submitted",
    )

    compliance_detected: bool = Field(
        default=False,
        description="Whether the user appears to have executed the proposed action",
    )

    compliance_confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Confidence that user complied with the proposed action",
    )


class SolutionOutcome(str, Enum):
    """Outcome of a proposed ``Solution``, derived from the compliance chain.

    The engine never stamps ``applied_at``/``verified_at``/``effectiveness`` on a
    ``Solution`` — those per-solution fields carry no signal. The live signal is the
    ``ProposedAction`` a solution is co-created with (same proposal, identical
    ``description``/``commands``): its ``state`` and ``action_type`` record whether
    the user *executed* the fix. Used at the runbook-conversion boundary so a
    never-run or engine-refused fix's commands don't reach a runbook's remediation
    slot.

    Note the deliberate limit: ``accepted`` means the user *executed* the fix, not
    that it *worked* (that is ``solution_verified`` / the resolution, which is
    case-level, not per-action). The engine records no per-fix success signal, and
    an executed fix that failed is indistinguishable from one step of a compound
    remediation (both are ``accepted``, neither is superseded). So this enum
    distinguishes **executed** from **never-executed/refused** — it does not, and
    cannot, single out which executed fix was decisive.
    """

    APPLIED = "applied"
    """The user executed this fix — an accepted actionable action
    (SOLUTION/MITIGATION, not a downgraded DIAGNOSTIC). Surfaced as remediation
    material; makes no claim that this specific fix alone resolved the case."""

    FAILED = "failed"
    """Never registered as an executed fix: the action was superseded/rejected
    (replaced while pending) OR the engine downgraded it to DIAGNOSTIC (refused as
    a fix). The user may still have carried it out (``reported_done_in_turn``,
    INV-49); it is not remediation the case confirmed. Its commands must not
    become reusable knowledge."""

    PROPOSED = "proposed"
    """No resolved matching action (still pending or uncorrelated) — surfaced, but
    flagged as unconfirmed rather than as an executed fix."""


def _action_type_value(action) -> Optional[str]:
    """The action's ``InvestigationActionType`` value (``"solution"`` /
    ``"mitigation"`` / ``"diagnostic"``), or None if absent. Enum or raw string or
    missing all read the same, so stub actions without an ``action_type`` are
    treated as un-typed (neither solution nor diagnostic)."""
    at = getattr(action, "action_type", None)
    return getattr(at, "value", at)


def action_content_key(action) -> tuple[Optional[str], tuple[str, ...]]:
    """The content a ``ProposedAction`` shares with the ``Solution`` minted
    beside it: its ``description`` and ``commands``. With
    ``solution_content_key``, the one correlation key (#3140 S4b-2)."""
    return getattr(action, "description", None), tuple(
        getattr(action, "commands", None) or ()
    )


def solution_content_key(solution) -> Optional[tuple[Optional[str], tuple[str, ...]]]:
    """A ``Solution``'s ``immediate_action`` and ``commands``, equal to its
    action's ``action_content_key``; None when it has neither, so it matches
    no action."""
    key = getattr(solution, "immediate_action", None), tuple(
        getattr(solution, "commands", None) or ()
    )
    return key if any(key) else None


def fix_identity(description: Optional[str]) -> str:
    """A fix's identity (#2105): its description, whitespace-collapsed and
    case-folded. A reworded fix is a new one (#1136)."""
    return " ".join((description or "").split()).casefold()


#: The 3D downgrade's reason (a WORKAROUND with no SYMPTOM_EVIDENCE on the
#: case): the marker that a DIAGNOSTIC was a workaround, which a report of
#: carrying it out names through ``mitigation_accepted`` (INV-49).
NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON = (
    "Your previous MITIGATION proposal was downgraded to "
    "DIAGNOSTIC because no SYMPTOM_EVIDENCE existed on "
    "the case. A mitigation must target an observed "
    "failure, not an unverified user claim. Inspect the "
    "case data (pod logs / status / metrics / config "
    "snapshot), file SYMPTOM_EVIDENCE for what you find, "
    "then re-propose the mitigation grounded in that "
    "evidence."
)


def is_workaround_downgrade(action: "ProposedAction") -> bool:
    """The action is a WORKAROUND 3D downgraded to DIAGNOSTIC."""
    return action.downgrade_reason == NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON


def unregistered_reported_changes(case: "Case") -> list:
    """The changes the user reported carrying out that registered as no fix
    (INV-49): stamped, not accepted, and not since registered under the same
    fix identity. Read from the field, never the state, so a recorded
    DIAGNOSTIC later superseded still counts."""
    registered = {
        fix_identity(a.description)
        for a in case.proposed_actions or []
        if a.state == "accepted"
    }
    return [
        a
        for a in case.proposed_actions or []
        if a.reported_done_in_turn is not None
        and a.state != "accepted"
        and fix_identity(a.description) not in registered
    ]


#: At most this many withdrawn fixes are named, newest first (#3382); each
#: description collapsed and cut, as ``<user_changes>`` does.
WITHDRAWN_FIXES_MAX = 3
WITHDRAWN_FIX_DESCRIPTION_CHARS = 300


def withdrawn_for_licence(case: "Case") -> list:
    """The fixes withdrawn before their cause was established that have no
    record elsewhere (#3382): a fix (``fix_identity``) is named while every
    action bearing it is a SOLUTION superseded ``license_lost`` or by a
    re-proposal, and at least one was withdrawn ``license_lost``. Any other
    bearer, at any position, means the fix lives elsewhere: pending or
    retired ``stale_pending`` (``<pending_action>``), accepted (registered),
    rejected (the user declined it), or reported carried out
    (``<user_changes>``). Nothing renders the rest, so while M5's licence
    holds each is named by its ACTION_ID with its re-proposal route (Run A: a
    fix offered at T3, withdrawn the same turn, was carried out at T9 with
    nothing to name). One per fix, its newest withdrawal, in withdrawal order.
    The caller decides whether the licence holds."""
    bearers: dict = {}
    for action in case.proposed_actions or []:
        bearers.setdefault(fix_identity(action.description), []).append(action)
    named = []
    for actions in bearers.values():
        withdrawn = [
            a
            for a in actions
            if a.action_type == InvestigationActionType.SOLUTION
            and a.state == "superseded"
            and a.superseded_reason == "license_lost"
        ]
        if withdrawn and all(
            a.action_type == InvestigationActionType.SOLUTION
            and a.state == "superseded"
            and a.superseded_reason in ("license_lost", "reproposal")
            and a.reported_done_in_turn is None
            for a in actions
        ):
            named.append(withdrawn[-1])
    return sorted(named, key=lambda a: a.superseded_in_turn or 0)


def withdrawn_fix_route(actions: list) -> str:
    """The sentence naming ``actions`` (``withdrawn_for_licence``, the newest
    ``WITHDRAWN_FIXES_MAX``) and how one is offered or registered again: a ref
    to it never registers it (ruled 2026-10-21), a re-proposal does, dated to
    the user's report when it was their previous message. It claims nothing
    about the cause: the caller names it only while M5's licence holds."""
    shown = actions[-WITHDRAWN_FIXES_MAX:]

    def described(action) -> str:
        text = " ".join((action.description or "").split())
        if len(text) > WITHDRAWN_FIX_DESCRIPTION_CHARS:
            text = text[: WITHDRAWN_FIX_DESCRIPTION_CHARS - 3] + "..."
        return f"{action.action_id} (proposed turn {action.proposed_in_turn}: {text})"

    named = "; ".join(described(a) for a in shown)
    omitted = len(actions) - len(shown)
    more = f" (and {omitted} earlier)" if omitted else ""
    return (
        f"Withdrawn while the root cause was not established: {named}{more}. If "
        "one is the fix, re-propose it, with its description unchanged, as a "
        "SolutionToAdd; if the user reports carrying it out, also set "
        "solution_accepted with accepted_action_ref new_index_N naming the "
        "re-proposal, and accepted_fix_reported_in previous_message when the "
        "report was in their previous message."
    )


def reported_change_turns(case: "Case") -> list[int]:
    """The report turns of ``unregistered_reported_changes``: the record's
    ``CaseOutcome.reported_change_turns``, derived on every fold (#3140)."""
    return [a.reported_done_in_turn for a in unregistered_reported_changes(case)]


def executed_actions(record: Optional["CaseOutcome"], actions: list) -> list:
    """The actions that ran (#3140 S4c-2b): each accepted one whose
    ``action_id`` the record's attempts hold (every accepted SOLUTION), and
    each accepted MITIGATION, which the record does not hold. With no
    record, none: nothing records which fix ran."""
    if record is None:
        return []
    tried = {a.action_id for a in record.attempts if a.action_id is not None}
    return [
        a
        for a in actions or []
        if getattr(a, "state", None) == "accepted"
        and (
            getattr(a, "action_id", None) in tried
            or _action_type_value(a) == InvestigationActionType.MITIGATION.value
        )
    ]


def in_acceptance_order(actions: list) -> list:
    """``actions`` in the order the readers of what ran list them (#3140
    S4c-3): by acceptance turn, an undated one last, then proposal turn,
    then action id."""
    return sorted(
        actions,
        key=lambda a: (
            a.accepted_in_turn is None,
            a.accepted_in_turn or 0,
            a.proposed_in_turn,
            a.action_id,
        ),
    )


def solution_outcome(
    solution: "Solution",
    proposed_actions: List["ProposedAction"],
    record: Optional["CaseOutcome"],
) -> SolutionOutcome:
    """A proposed ``Solution``'s outcome, read off the actions of its content.

    A ``Solution`` and its ``ProposedAction`` are created together from one LLM
    proposal, so they carry the same ``description`` (``Solution.immediate_action``)
    and ``commands``. We correlate on that content rather than on the Solution's own
    lifecycle fields, which the engine never populates.

    - ``APPLIED``  — a matching action ran (``executed_actions``: the record's
      attempts and the accepted mitigations). Any executed match wins, even
      beside a superseded same-content sibling.
    - ``FAILED``   — no matching action was accepted as a fix, and one was
      superseded/rejected (never run) or accepted as an engine-downgraded
      DIAGNOSTIC.
    - ``PROPOSED`` — otherwise (pending, uncorrelated, or accepted but not on
      an absent or stale record); the safe default, surfaced, not dropped.

    We deliberately do NOT demote an earlier executed fix just because a later
    SOLUTION exists: an accepted fix that failed is indistinguishable from one step
    of a compound remediation, so inferring failure from ordering would wrongly drop
    real remediation (and could block a legitimate conversion). Excluding only the
    unambiguous never-executed/refused cases keeps the guarantee one-directional —
    we never launder a never-run fix in, and never drop a fix the user actually ran.
    """
    key = solution_content_key(solution)
    # Nothing to correlate on — treat as an unconfirmed proposal (surfaced).
    if key is None:
        return SolutionOutcome.PROPOSED
    matched = [a for a in proposed_actions or [] if action_content_key(a) == key]
    if executed_actions(record, matched):
        return SolutionOutcome.APPLIED
    accepted_fix = refused = False
    for action in matched:
        state = getattr(action, "state", None)
        diagnostic = (
            _action_type_value(action) == InvestigationActionType.DIAGNOSTIC.value
        )
        accepted_fix |= state == "accepted" and not diagnostic
        refused |= state in ("superseded", "rejected") or (
            state == "accepted" and diagnostic
        )
    return (
        SolutionOutcome.FAILED
        if refused and not accepted_fix
        else SolutionOutcome.PROPOSED
    )
