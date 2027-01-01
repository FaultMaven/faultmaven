import logging
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

# ============================================================
# Turn Tracking Models (Section 8)
# ============================================================


class TurnOutcome(str, Enum):
    """
    Turn outcome classification.

    NOTE: Outcomes are LLM-observable only (what happened this turn).
    Workflow control uses direct metrics (turns_without_progress).
    Outcomes are for analytics and prompt context, not control flow.

    Each member carries an LLM-facing ``description`` accessible at
    runtime via ``TurnOutcome.MEMBER.description``. The prompt block in
    ``SCHEMA_INSTRUCTIONS`` is auto-generated from these descriptions so
    there is no second source of truth to drift against — adding a value
    here automatically extends the prompt.

    Maintainer-only notes (implementation details that should NOT reach
    the LLM) live as ``#`` comments next to the value, not in the
    description string.
    """

    description: str  # Type hint for the runtime attribute set in __new__.

    def __new__(cls, value: str, description: str) -> "TurnOutcome":
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.description = description
        return obj

    MILESTONE_COMPLETED = (
        "milestone_completed",
        "one or more milestones flipped True this turn.",
    )
    DATA_PROVIDED = (
        "data_provided",
        "user shared data/evidence (uploaded, pasted).",
    )
    DATA_REQUESTED = (
        "data_requested",
        "you asked the user for data; awaiting response.",
    )
    # Maintainer note: system tracks the data_not_provided pattern — 3+
    # consecutive turns triggers degraded mode (see progress_monitor.py).
    # Not exposed to the LLM in the description below.
    DATA_NOT_PROVIDED = (
        "data_not_provided",
        "you previously requested data and the user did not address the request this turn.",
    )
    HYPOTHESIS_TESTED = (
        "hypothesis_tested",
        "a hypothesis was validated or refuted this turn.",
    )
    CASE_RESOLVED = (
        "case_resolved",
        "solution verified; case is resolvable.",
    )
    CONVERSATION = (
        "conversation",
        "normal Q&A, no data requests or milestone changes.",
    )
    OTHER = (
        "other",
        "does not fit any of the above.",
    )
    # Maintainer note: synthesized by Case.reconcile_turn_sequence to backfill a
    # turn whose record was lost (e.g. an interrupted save). Not LLM-emitted.
    OUT_OF_BAND = (
        "out_of_band",
        "the message was an aside — small talk, trivia, or about FaultMaven "
        "itself — answered briefly with no investigation work.",
    )
    SKIPPED = (
        "skipped",
        "turn not recorded — recovered after an interrupted turn.",
    )


class InvestigationMomentum(str, Enum):
    """
    Investigation momentum indicator for progress tracking.

    Used to signal overall investigation health and guide agent behavior.
    Calculated from recent progress patterns (evidence collection, hypothesis updates).
    """

    HIGH = "high"
    """
    Evidence flowing, hypotheses being tested, confidence increasing.
    Investigation progressing well.
    """

    MODERATE = "moderate"
    """
    Some progress being made, investigation moving forward.
    Default state when enough data to assess.
    """

    LOW = "low"
    """
    Little progress recently, confidence plateaued.
    May need different approach or more data.
    """

    BLOCKED = "blocked"
    """
    Critical evidence unavailable, investigation stalled.
    Likely to enter degraded mode if continues.
    """


#: Outcomes that are NOT investigative work. Shared by every "investigative
#: turns since the last milestone" counter (``progress_monitor``,
#: ``case_ui_adapter``) and by ``Case.investigation_turn_count`` so the three
#: cannot disagree about which turns count. ``out_of_band`` joined in #1329:
#: an aside answered outside the investigation is not diagnostic effort.
NON_INVESTIGATIVE_OUTCOMES = frozenset({"conversation", "other", "out_of_band"})

#: How a user confirmed the terminal transition a turn executed (#1748): a
#: clicked intent (the DECIDE confirmation card; a dropdown re-pick of the
#: pending target re-shows the card instead, #1838), a typed bare explicit
#: token ("yes", "go ahead!"), or a typed bare weak token ("ok", "lgtm 👍").
#: Nothing else executes a terminal transition (#1783, ruling (a)):
#: a typed reply that says more than one token is re-asked, so the former
#: ``explicit_prefixed``, ``weak_prefixed`` and ``typed_other`` labels are gone,
#: and a stored one loads as None. The ONE copy of the label set:
#: ``TurnProgress`` stores it and the terminal-confirmation counters are
#: labelled by it.
TerminalConfirmedVia = Literal[
    "intent",
    "explicit_token",
    "weak_token",
]

#: Unknown channel values already warned about in this process (#1748): a stale
#: record is re-read on every load of its case, and one WARNING per distinct
#: value says everything a repeat would.
_WARNED_UNKNOWN_CHANNELS: set[str] = set()


class FixCause(BaseModel):
    """The cause a fix run in a turn acts on, recorded once at the start of
    that turn (``TurnProgress.cause_at_start``, #2036 D2.3); frozen, so never
    rewritten."""

    model_config = ConfigDict(frozen=True)

    root_ids: tuple[str, ...] = Field(
        default=(),
        description="The identified roots, else the count-held terminal roots.",
    )
    licence_ids: tuple[str, ...] = Field(
        default=(),
        description=(
            "With no root_ids, the cause M5's own leg licenses then: the root "
            "of the conclusion's standing hypothesis, else the node the "
            "conclusion names (a ROOT only when licensed; an intermediate as "
            "named), or the root of the hypothesis leading at M5's bar; else "
            "none."
        ),
    )
    reference_ids: tuple[str, ...] = Field(
        default=(),
        description=(
            "What a fix's targets must meet to be a remediation: every leg of "
            "the cause pool, plus the roots of the standing hypotheses when "
            "root_ids is empty."
        ),
    )
    in_words: bool = Field(
        default=False,
        description=(
            "With no root_ids, M5's leg is a conclusion naming its cause in "
            "words only (no node)."
        ),
    )
    held: bool = Field(
        default=False,
        description=(
            "The turn started while a revised statement awaited the user's "
            "re-confirmation, so cause work staged in the hold is not in this "
            "record."
        ),
    )
    deepened_ids: Optional[tuple[str, ...]] = Field(
        default=None,
        description=(
            "The roots a chain was deepened past at the start of the turn "
            "(#2060): rungs, so a ROOT a fix's own licence names among them "
            "makes it no remediation. None on a record from before they were "
            "recorded, read as none."
        ),
    )


#: Bounds on a turn's ``system_notices`` (#2499): at most this many notices,
#: and ``_create_turn_record`` cuts a single notice over this many characters
#: at its end, the one cut left in the channel (a notice that long is its
#: author's bug). Neither grows with how many backstops fire.
MAX_SYSTEM_NOTICES = 20
MAX_SYSTEM_NOTICE_CHARS = 4000
#: Appended to the head of a notice cut to a bound: the record's per-notice
#: one, or a prompt budget too small for even the first notice.
NOTICE_CUT_MARKER = "\n... [notice truncated]"


class PromptSectionCut(BaseModel):
    """A section the prompt build squeezed: its uncut size, its allotment,
    and whether its own cap or the target's budget cut it (#3411)."""

    natural: int
    allotted: int
    cause: str


class PromptAllocation(BaseModel):
    """How a turn's prompt fit its budget (#3411): the last build's sizes.
    On a fallback turn they are the prompt assembled before the fallback
    replaced it, which is what the target cut. Telemetry only: never rendered into a
    prompt and on no API schema. Plain types, no constraints: the record is
    rebuilt on every case load, where a rejection would make the case
    unloadable."""

    target_tokens: int
    hard_ceiling_tokens: Optional[int] = Field(
        default=None, description="None when the model's window is unknown"
    )
    used_tokens: int = Field(description="The assembled prompt")
    uncut_tokens: int = Field(
        description="The assembled prompt plus what the budget withheld"
    )
    fallback_reason: str = Field(
        default="none",
        description="none | starvation | overflow | context_length",
    )
    squeezed: str = Field(
        default="none",
        description="Over every build of the turn: none | cap | budget",
    )
    sections: Dict[str, PromptSectionCut] = Field(default_factory=dict)
    journal_entries: int = 0
    journal_omitted: Dict[str, int] = Field(
        default_factory=dict, description="Entries not shown whole, by entry_type"
    )


class TurnRunbooks(BaseModel):
    """What a turn's investigation did with runbooks: counts, never a title or
    an id (the reply's ``sources`` hold those). For comparing cases with and
    without them. Telemetry only: never rendered into a prompt and on no API
    schema. Plain types, as on ``PromptAllocation``."""

    use: str = Field(default="all", description="Case.runbook_use: all | own | none")
    withheld: str = Field(
        default="",
        description="Why there was nothing to search: off | empty | unread. "
        "Blank when there was, and on a turn recorded before it existed",
    )
    offered: bool = Field(default=False, description="The model was given kb_qa")
    engine_searched: bool = Field(
        default=False, description="The engine searched, for a turn without kb_qa"
    )
    searches: int = Field(default=0, description="The engine's search included")
    shown: int = Field(default=0, description="Sections in front of the reply")
    declared: int = Field(
        default=0,
        description="Sections the reply says it used; none when the engine wrote it",
    )
    refused: int = Field(default=0, description="Of those, not in front of it")
    pointers_listed: int = 0
    pointers_read: int = Field(
        default=0, description="Counted like searches: in an abandoned attempt too"
    )


class TurnProgress(BaseModel):
    """
    Record of what happened in one turn.
    Turn = one user message + one agent response.
    """

    turn_number: int = Field(ge=0, description="Sequential turn number")

    cause_at_start: Optional[FixCause] = Field(
        default=None,
        description=(
            "The cause a fix run in this turn acts on, taken once at the start "
            "of the turn's live apply, or as the record is written on a turn "
            "with none (#2036 D2.3). None on a turn recorded before it existed "
            "and on a SKIPPED placeholder: a fix run then stays unkinded."
        ),
    )

    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="When turn occurred",
    )

    # ============================================================
    # What Advanced This Turn
    # ============================================================
    milestones_completed: List[str] = Field(
        default_factory=list,
        description="Milestone names completed this turn (e.g., 'symptom_verified')",
    )

    evidence_added: List[str] = Field(
        default_factory=list, description="Evidence IDs added this turn"
    )

    hypotheses_generated: List[str] = Field(
        default_factory=list, description="Hypothesis IDs generated this turn"
    )

    hypotheses_validated: List[str] = Field(
        default_factory=list, description="Hypothesis IDs validated this turn"
    )

    solutions_proposed: List[str] = Field(
        default_factory=list, description="Solution IDs proposed this turn"
    )

    # ============================================================
    # Progress Assessment
    # ============================================================
    progress_made: bool = Field(description="Did investigation advance this turn?")

    # ============================================================
    # Outcome
    # ============================================================
    outcome: TurnOutcome = Field(description="Turn outcome classification")

    # ============================================================
    # User Interaction
    # ============================================================
    terminal_confirmed_via: Optional[TerminalConfirmedVia] = Field(
        default=None,
        description=(
            "How the user confirmed the terminal transition this turn executed "
            "(clicked intent, or a typed bare explicit or weak consent token). "
            "None on every turn that executed no terminal transition."
        ),
    )

    user_message_summary: Optional[str] = Field(
        default=None, description="Summary of user message", max_length=500
    )

    agent_response_summary: Optional[str] = Field(
        default=None, description="Summary of agent response", max_length=500
    )

    # The turn-history counterpart of the ``agent_response_synthesized`` row
    # flag (#1451). It has to live here too: the prompt's EARLIER TURNS and
    # <previous_turn> blocks render from this record, never from the row, and
    # the summary above holds whatever text the turn returned — so on a turn
    # the model did not answer it holds the server's placeholder. Storing None
    # as the summary instead is not an alternative: the renderer then falls
    # back to the outcome name, which says the turn was a conversation.
    agent_response_synthesized: bool = Field(
        default=False,
        description=(
            "True when agent_response_summary summarizes a placeholder the "
            "server wrote in place of an answer, not something the agent said"
        ),
    )

    # The record's copy of the row's ``server_note`` (#1665): the note the
    # service composed onto an unusable answer, bounded on write by its one
    # writer. No ``max_length``: that writer replaces the record with
    # ``model_copy(update=…)``, which skips validation, while the repositories
    # reload with ``TurnProgress(**t)``, which would not — so a cap here could
    # make a case unloadable.
    server_note: Optional[str] = Field(
        default=None,
        description=(
            "On a turn with agent_response_synthesized: the note the server "
            "showed the user after the unusable answer, as server text"
        ),
    )

    # ============================================================
    # System Feedback (for iterative correction)
    # ============================================================
    system_notices: List[str] = Field(
        default_factory=list,
        description=(
            "The engine's notices to the model, each whole, prepended ones "
            "first (e.g., 'Invalid evidence ID'); a record that built no "
            "prompt may also carry the previous record's notices, forwarded "
            "(system_feedback_forwarded), except on a closed or resolved "
            "case; they can span several earlier turns. The next "
            "prompt renders whole notices from the head, and cuts one only "
            "when none fits whole: the first, head-cut with a marker (#2499)"
        ),
        max_length=MAX_SYSTEM_NOTICES,
    )
    system_feedback_forwarded: bool = Field(
        default=False,
        description=(
            "True when this turn built no prompt and carried the previous "
            "record's system_notices forward unread, so at least the forwarded "
            "notices belong to an earlier turn (#1688); the turn's own, if any, "
            "follow the channel's order (#3343)"
        ),
    )

    # ============================================================
    # Progress Metrics (populated by WorkingConclusionGenerator)
    # ============================================================
    momentum: Optional[InvestigationMomentum] = Field(
        default=None,
        description="Investigation momentum indicator for this turn",
    )

    blocked_reasons: List[str] = Field(
        default_factory=list,
        description="Reasons why investigation is blocked or progressing slowly",
    )

    next_steps: List[str] = Field(
        default_factory=list,
        description="Suggested next steps for the investigation",
    )

    # ============================================================
    # Observability Fields (for progress monitoring and validation tracking)
    # ============================================================
    repair_pattern: Optional[str] = Field(
        default=None,
        description="Agent state repair pattern detected this turn: "
        "hypothesis_anchoring, hypothesis_deadlock, exhausted, "
        "fix_failure_cycle, action_loop",
    )

    prompt_allocation: Optional[PromptAllocation] = Field(
        default=None,
        description=(
            "How the turn's prompt fit its budget (#3411); None on a turn "
            "that built no prompt and on a record from before it existed"
        ),
    )

    runbooks: Optional[TurnRunbooks] = Field(
        default=None,
        description=(
            "What the turn did with runbooks; None on a turn that asked no "
            "model and on a record from before it existed"
        ),
    )

    validation_repairs: List[str] = Field(
        default_factory=list,
        description=(
            "What the engine corrected this turn: the StateValidator's repairs "
            "(e.g., 'Fixed milestone ordering'), the apply step's rejections, "
            "and out-of-range confidence values rescaled, coerced, dropped or "
            "pruned (fm#1502)"
        ),
    )

    @field_validator("terminal_confirmed_via", mode="before")
    @classmethod
    def _unknown_channel_is_none(cls, v: Any) -> Any:
        """Read a channel outside the label set as None — this runs on LOAD.

        Both repositories rebuild every record with ``TurnProgress(**t)`` inside
        the case loader, so a ``Literal`` rejection here would not drop one
        label: it would make the whole CASE unloadable, over a telemetry field.
        A value the label set no longer names (a renamed or retired channel)
        is a record of a confirmation nobody can count any more; None says
        exactly that.

        Never silently: it runs on construction too, so a producer writing a
        value the set does not name would otherwise mute that channel with
        nothing to show for it. The WARNING carries the value, once per
        distinct value per process — a stale record is re-read on every load.
        """
        if v is None or v in get_args(TerminalConfirmedVia):
            return v
        if repr(v) not in _WARNED_UNKNOWN_CHANNELS:
            _WARNED_UNKNOWN_CHANNELS.add(repr(v))
            logger.warning(
                "terminal_confirmed_via %r is not a known channel; recorded as None",
                v,
            )
        return None

    # ============================================================
    # Computed Properties
    # ============================================================
    @property
    def advancement_count(self) -> int:
        """Total items advanced this turn"""
        return (
            len(self.milestones_completed)
            + len(self.evidence_added)
            + len(self.hypotheses_validated)
            + len(self.solutions_proposed)
        )

    @property
    def is_skipped(self) -> bool:
        """True for a synthetic recovery placeholder (a turn that was *not
        recorded*, backfilled by ``Case.reconcile_turn_sequence``).

        The single source of truth for SKIPPED screening — analyses that count or
        window ``turn_history`` must exclude these so a placeholder isn't mistaken
        for real diagnostic work.
        """
        return self.outcome is TurnOutcome.SKIPPED

    @property
    def is_out_of_band(self) -> bool:
        """True for an aside — small talk, trivia, a question about FaultMaven
        itself — answered outside the investigation (#1329).

        The counterpart to :attr:`is_skipped`, and for the same reason: the
        screen was written out by hand at four call sites (two in
        ``prompts/context_builder``, the investigation-turn count and the
        per-row ordinal), which is four places a refinement would have to land
        in step.
        """
        return self.outcome is TurnOutcome.OUT_OF_BAND

    # ============================================================
    # Configuration
    # ============================================================
    model_config = ConfigDict(
        frozen=True,  # Immutable once created
    )
