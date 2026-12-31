import re
from collections import Counter
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Dict, List, Literal, Optional, Sequence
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
# Solution titles (#3285)
# ============================================================

#: How much of a solution's text its title quotes.
SOLUTION_EXCERPT_CHARS = 80

#: A stored title that names the enum member instead of its label.
_MEMBER_TITLE = re.compile(r"Solution: SolutionType\.[A-Z_]+")
#: A code fence, with the list and quote markers before it.
_CODE_FENCE = re.compile(
    r"((?:(?:#{1,6}|[-+*]|\d{1,3}[.)]) |> ?)*)(?:`{3,}|~{3,})\s*[\w+.-]*"
)
#: The ``*`` of a cron line in digits stays, and so does a ``>`` before a path that
#: starts with ``/``, ``~``, ``$`` or ``.``; any other ``> `` is a quote.
_LINE_MARKERS = re.compile(
    r"^(?:(?:#{1,6}|[-+]|\*(?!(?: [\d*/,-]+){3} \S+(?: |$))|>(?! [/~$.])"
    r"|\d{1,3}[.)]) )+"
)
#: A code span, kept as written, or a ``**bold**`` run that no glob spells: other
#: emphasis stays, since ``*old*`` and ``_id`` are names.
_BOLD = re.compile(
    r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|(?<![^\s(\[])\*\*(?=[^\s*/.])"
    r"((?:`[^`*]*`|[^`*])+)(?<=[^\s*/])\*\*(?=[.,;:!?)\]]*(?:\s|$))"
)


def _excerpt(text: Optional[str]) -> str:
    """The first line of ``text`` that says something, less its Markdown, or as
    written in a code block less the quote marks around the block; cut at
    ``SOLUTION_EXCERPT_CHARS``. No pattern reads more than five times that."""
    size, quotes = SOLUTION_EXCERPT_CHARS, None
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())[: size * 5]
        if fence := _CODE_FENCE.fullmatch(line):
            quotes = fence[1].count(">") if quotes is None else None
            continue
        if quotes is None:
            line = _BOLD.sub(lambda m: m[2] or m[0], _LINE_MARKERS.sub("", line))
            line = line.replace("`", "").strip()
        else:
            line = re.sub(r"^(?:> ?){0,%d}" % quotes, "", line)
        if len(line) > size:
            line = line[:size].rstrip(" ,;:") + "…"
        if re.search(r"\w", line):
            return line
    return ""


def solution_type_label(solution_type: SolutionType) -> str:
    """The type as a reader sees it: "Config change"."""
    return solution_type.value.replace("_", " ").capitalize()


def solution_title(solution_type: SolutionType, text: Optional[str]) -> str:
    """``<Label>: <excerpt>``, or the label alone with no text to quote."""
    label, excerpt = solution_type_label(solution_type), _excerpt(text)
    return f"{label}: {excerpt}" if excerpt else label


def titled_by_type(solution: Solution) -> bool:
    """Whether the stored title is the engine's, which says no more than the
    row's type and text: the label, with an excerpt or not, or the enum member."""
    title, label = solution.title or "", solution_type_label(solution.solution_type)
    return (
        title == label
        or title.startswith(f"{label}: ")
        or _MEMBER_TITLE.fullmatch(title) is not None
    )


def solution_display_title(solution: Solution) -> Optional[str]:
    """The title a reader sees: the stored one, rebuilt from the row's own type
    and text when it names the enum member."""
    if solution.title and _MEMBER_TITLE.fullmatch(solution.title):
        return solution_title(solution.solution_type, solution.immediate_action)
    return solution.title


def solution_display_titles(solutions: Sequence[Solution]) -> List[str]:
    """Each solution's display title, told apart: solutions of one type and
    text are listed once, a title that still repeats is numbered after its
    label, and an untitled row is "Solution N" by its position."""
    listed: Dict[tuple, str] = {}
    for i, s in enumerate(solutions, 1):
        text = fix_identity(s.immediate_action)
        title = solution_display_title(s) or f"Solution {i}"
        listed.setdefault((s.solution_type, text or i), title)
    repeats, seen, titles = Counter(listed.values()), Counter(), []
    for (solution_type, _), title in listed.items():
        if repeats[title] > 1:
            seen[title] += 1
            label = solution_type_label(solution_type)
            head = label if title.startswith(label) else title
            title = f"{head} {seen[title]}{title[len(head):]}"
        titles.append(title)
    return titles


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
            "``reported_in_turn`` and one decision: a report quoted from the "
            "previous message (``accepted_fix_report_quote``) dates no fix "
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
            "A SOLUTION, or an M5-downgraded copy of one: the causal nodes "
            "the fix acts on. A named ``node_ref`` of its own send once it "
            "resolves, never another action's, which nothing changes after "
            "(an upgrade drops it once off the graph); else, "
            "when the user runs it, the roots identified or count-held at the "
            "start of that turn; with none, the licence's cause, read from the "
            "turn's record and ``licence_ids``. A node off the graph is "
            "dropped here once the fix is kinded, when it is kinded or when "
            "pruned after; its kind stands."
        ),
    )
    target_named: bool = Field(
        default=False,
        description=(
            "A SOLUTION, or an M5-downgraded copy of one: ``target_ids`` came "
            "from its own send's node_ref."
        ),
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

    unavailable_in_turn: Optional[int] = Field(
        default=None,
        description=(
            "Turn the user said this relief offer cannot be carried out "
            "(state='rejected'): not a decline (#3425)."
        ),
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


def reported_change_turns(case: "Case") -> list[int]:
    """The report turns of ``unregistered_reported_changes``: the record's
    ``CaseOutcome.reported_change_turns``, derived on every fold (#3140)."""
    return [a.reported_done_in_turn for a in unregistered_reported_changes(case)]


def executed_actions(record: Optional["CaseOutcome"], actions: list) -> list:
    """The actions that ran (#3140 S4c-2b, #3216 S6b): each accepted one
    whose ``action_id`` the record's attempts hold (every accepted SOLUTION)
    or its ``accepted_mitigation_ids`` hold (every accepted MITIGATION).
    Ids None (no shape-11 fold wrote them): no mitigation ran, and the
    attempts still do. With no record, none: nothing records which fix ran."""
    if record is None:
        return []
    ran = {a.action_id for a in record.attempts if a.action_id is not None}
    ran.update(record.accepted_mitigation_ids or ())
    return [
        a
        for a in actions or []
        if getattr(a, "state", None) == "accepted"
        and getattr(a, "action_id", None) in ran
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
      attempts and its accepted mitigations). Any executed match wins, even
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
