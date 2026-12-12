from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from .evidence import EvidenceStance
from .hypothesis import HypothesisCategory

# ============================================================
# Causal Graph Models (Two-Dimensional Hypothesis Methodology)
# ------------------------------------------------------------
# A hypothesis is a causal CHAIN, not a flat statement: an ordered path
# root -> intermediate states -> active problem (D). The case owns ONE causal
# DAG (nodes + edges); a Hypothesis is a named root->D path over it.
# See docs/architecture/investigation-engine/
#     two-dimensional-hypothesis-methodology.md
# ============================================================


class NodeType(str, Enum):
    """Role of a causal node on the chain (methodology §2)."""

    PROBLEM = "problem"
    """The active problem D — the shared terminal node every chain ends at.
    Exactly one per case; seeded from problem_verification.symptom_statement."""

    INTERMEDIATE = "intermediate"
    """An observed/observable effect between a cause and D. Never a root cause."""

    ROOT = "root"
    """A candidate root cause — the terminal node of a chain (M1/M3)."""


class NodeState(str, Enum):
    """Empirical status of a single causal node (methodology M4/M7)."""

    CANDIDATE = "candidate"
    """Posited but not yet empirically established."""

    VALIDATED = "validated"
    """Confirmed by empirical evidence (§7.1) or deduction over an exhaustive
    set (§7.1.1). Never set by assertion (M4)."""

    REFUTED = "refuted"
    """Contradicted by evidence (or, for a root, by counterfactual
    disconfirmation — a failed fix, M6)."""

    INCONCLUSIVE = "inconclusive"
    """Could not be proved or disproved (e.g., the rung is untestable, R5)."""


class ValidationMethod(str, Enum):
    """How a node reached VALIDATED (methodology M4)."""

    NONE = "none"
    """Not validated. The only legal method while node_state != VALIDATED."""

    EMPIRICAL = "empirical"
    """Direct observable facts matched the predicted state (§7.1)."""

    DEDUCTIVE = "deductive"
    """Proof by exclusion over a certified-exhaustive OR-set (§7.1.1)."""


class RootOriginWhy(str, Enum):
    """Why a root's why-stopping verdict is ``False`` (#3382): the two
    meanings clause b of the ROOT-CAUSE TEST gives ``False``, which only the
    model can tell apart. A ``False`` re-sent with no why keeps the why on
    record; with none on record it reads ``MECHANISM_SHOWN``. A declared
    ``ORIGIN_UNKNOWN`` is withdrawn by ``MECHANISM_SHOWN``, a ``True``
    verdict, or a re-root."""

    MECHANISM_SHOWN = "mechanism_shown"
    """A row shows a lifetime, mechanism or writer that produces the state
    again, or no row shows how it came to be and the origin is still being
    sought: the why stays open and the cause is not resolvable."""

    ORIGIN_UNKNOWN = "origin_unknown"
    """The origin was asked for, no row shows how the state came to be, and no
    row shows anything that produces it again: no provenance is asked again.
    The root is never identified, so its case can close with the change
    documented, never resolve on it."""


class InterventionQuadrant(str, Enum):
    """Where × how-durable an intervention acts (methodology §7.4)."""

    REMEDIATION = "remediation"
    """Permanent fix at the root cause — the ideal; resolves the case."""

    DEFENSIVE_FIX = "defensive_fix"
    """Permanent fix at an intermediate node — durable, but does not address
    the upstream root (closes on symptom_absence)."""

    MITIGATION = "mitigation"
    """Temporary interception of an intermediate node to suppress D under
    current constraints (the mitigation insert)."""

    LOOP_BREAK = "loop_break"
    """Break a causal cycle when no static root exists (R9)."""


class NodeEvidenceLink(BaseModel):
    """Evidence attached to a specific causal NODE with a stance.

    Methodology §9.1: evidence links target nodes (rungs), not a whole chain —
    a SUPPORTS/REFUTES stance bears on the specific rung it tests, which is
    what makes step-by-step descent (S3) and AND-validation (S1) computable.
    """

    evidence_id: str = Field(description="Evidence bearing on this node")

    stance: EvidenceStance = Field(
        description="How this evidence relates to THIS node (supports/refutes/neutral)"
    )

    reasoning: str = Field(
        description="Explanation of the relationship", max_length=1000
    )

    stance_confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Confidence in the stance assessment (0.0-1.0)",
    )

    linked_at_turn: int = Field(
        default=0, ge=0, description="Turn when the link was established"
    )

    analyzed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="When this relationship was established",
    )


class CausalNode(BaseModel):
    """A node in the case's causal graph (methodology §2, §3).

    A node is the active problem (PROBLEM), an intermediate state, or a
    candidate root cause (ROOT). Its node_state is established only by
    empirical/deductive validation (M4), never by assertion.
    """

    node_id: str = Field(
        default_factory=lambda: f"cn_{uuid4().hex[:12]}",
        description="Unique causal-node identifier",
        pattern=r"^cn_[a-f0-9]{12}$",
    )

    statement: str = Field(
        description="The state/cause this node asserts",
        min_length=1,
        max_length=500,
    )

    node_type: NodeType = Field(description="problem (D) / intermediate / root")

    node_state: NodeState = Field(
        default=NodeState.CANDIDATE, description="Empirical status of this node"
    )

    validation_method: ValidationMethod = Field(
        default=ValidationMethod.NONE,
        description="How the node reached VALIDATED (M4). NONE unless validated.",
    )

    belief: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Current belief this node holds (0.0-1.0); propagated by gate type",
    )

    signature_consistent: bool = Field(
        default=True,
        description=(
            "F3 signature screening: whether this node's mechanism could produce "
            "the observed signature of D. False = screened out at formation."
        ),
    )

    actionable: bool = Field(
        default=False,
        description=(
            "M1: a ROOT node must be actionable (a performable, independent "
            "remediation can be named) before it can be validated/confirmed."
        ),
    )

    category: Optional[HypothesisCategory] = Field(
        default=None, description="Failure family (for anchoring/diversity)"
    )

    state_epoch: int = Field(
        default=0,
        ge=0,
        description=(
            "M6/§7.3 contamination epoch — bumped when a state-mutating action "
            "may have invalidated evidence collected in a prior epoch."
        ),
    )

    evidence_links: List[NodeEvidenceLink] = Field(
        default_factory=list, description="Evidence bearing on this node"
    )

    generated_at_turn: int = Field(
        ge=0, description="Turn when this node was first posited"
    )
    last_updated_turn: int = Field(default=0, ge=0)
    last_progress_at_turn: int = Field(default=0, ge=0)
    iterations_without_progress: int = Field(
        default=0,
        ge=0,
        description=(
            "Stagnation counter for decay/anchoring. Advances ONLY on "
            "investigation turns where this node was eligible to progress and "
            "didn't (new evidence analyzed, a test result returned, a state "
            "transition attempted) — never on clarifying/awaiting-user turns "
            "(TurnOutcome.CONVERSATION). Engine-maintained in Phase 2; see "
            "methodology §6.1 'Decay counts investigation turns'."
        ),
    )

    refutation_reason: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Why the node was refuted. REQUIRED when node_state=REFUTED.",
    )

    rationale: Optional[str] = Field(
        default=None, max_length=1000, description="Why this node was posited"
    )

    metadata: Dict[str, Any] = Field(default_factory=dict)
    proposed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("statement", mode="after")
    @classmethod
    def _statement_not_empty(cls, v: str) -> str:
        """Mirror of the Hypothesis/DB statement-not-empty rule."""
        if not v.strip():
            raise ValueError("statement must not be whitespace-only")
        return v

    @model_validator(mode="after")
    def _refutation_reason_pairs_with_state(self) -> "CausalNode":
        """node_state=REFUTED and refutation_reason travel together
        (mirror of the Hypothesis rule)."""
        if self.node_state == NodeState.REFUTED and not self.refutation_reason:
            raise ValueError("refutation_reason is required when node_state=REFUTED.")
        if self.refutation_reason and self.node_state != NodeState.REFUTED:
            raise ValueError("refutation_reason is only valid when node_state=REFUTED.")
        return self

    @model_validator(mode="after")
    def _validated_requires_method(self) -> "CausalNode":
        """M4 (schema backstop): a node is VALIDATED only with an actual
        validation method — never by assertion. A VALIDATED node with
        method=NONE cannot exist in memory."""
        if (
            self.node_state == NodeState.VALIDATED
            and self.validation_method == ValidationMethod.NONE
        ):
            raise ValueError(
                "a VALIDATED node requires validation_method EMPIRICAL or "
                "DEDUCTIVE (M4: validation is never asserted)."
            )
        return self

    @model_validator(mode="after")
    def _validated_root_must_be_actionable(self) -> "CausalNode":
        """M1 (schema backstop): a ROOT node cannot be VALIDATED unless it is
        actionable (a performable remediation can be named)."""
        if (
            self.node_type == NodeType.ROOT
            and self.node_state == NodeState.VALIDATED
            and not self.actionable
        ):
            raise ValueError("a VALIDATED ROOT node must be actionable (M1).")
        return self

    # M1's terminal clause (methodology §2 "Root cause" (b), R7, §7.5; #2036).
    # Whether a controllable cause sits above a node is a fact about the user's
    # system that the graph does not hold, so it is the model's verdict, given
    # with the hypothesis rooted here and kept in ``metadata`` (no SQL reads it).
    # Absent means the why-question is still open: the engine identifies a
    # cause only at a validated root whose verdict is ``True``. A ``True``
    # verdict cites the causal_evidence rows it rests on
    # (``root_terminal_evidence_ids``, D6): the writer in chain emission checks
    # them against the case's evidence, which this module cannot read.

    @property
    def root_terminal(self) -> Optional[bool]:
        """The why-stopping verdict on this root: ``True`` nothing the user's
        side controls will produce it again once corrected, ``False``
        something will, ``None`` not yet given. A ``True`` stored without a
        cited row reads ``None``: the why is unanswered until data answers
        it."""
        verdict = self.metadata.get("root_terminal")
        if verdict is True and not self.metadata.get("root_terminal_evidence_ids"):
            return None
        return verdict if isinstance(verdict, bool) else None

    @property
    def origin_unknown(self) -> bool:
        """The root's verdict is ``False`` with the origin unknown
        (``RootOriginWhy.ORIGIN_UNKNOWN``, #3382), given at a turn after the
        root was first posited, so the why was asked for before it was
        declared unobtainable. Node-local: whether it stands, is validated and
        is no deepened-past root is ``origin_declared_root_ids``' call."""
        turn = self.metadata.get("root_terminal_turn")
        return (
            self.root_terminal is False
            and self.metadata.get("root_terminal_why")
            == RootOriginWhy.ORIGIN_UNKNOWN.value
            and isinstance(turn, int)
            and turn > self.root_first_attached_turn
        )

    @property
    def validated_as_rung(self) -> bool:
        """This node entered VALIDATED while a chain was deepened past it, on
        the rung bar and outside the restatement guard (#2060). Written only by
        ``derive_node_states``; cleared when it leaves VALIDATED or validates
        standing as a root. Until then it is no validated or identified root."""
        return self.metadata.get("validated_as_rung") is True

    def record_validated_as_rung(self, marked: bool) -> None:
        """Set or clear the ``validated_as_rung`` mark."""
        if marked:
            self.metadata["validated_as_rung"] = True
        else:
            self.metadata.pop("validated_as_rung", None)

    @property
    def is_identified_root(self) -> bool:
        """This node is an identified ROOT CAUSE: a VALIDATED root its
        hypothesis marked terminal, and not validated as a rung. The one
        definition every reader uses. Node-local: a reader over the case's
        nodes also drops a root a chain was deepened past
        (``cause_assurance.deepened_past_root_ids``)."""
        return (
            self.node_type == NodeType.ROOT
            and self.node_state == NodeState.VALIDATED
            and not self.validated_as_rung
            and self.root_terminal is True
        )

    def record_root_terminal(
        self,
        verdict: bool,
        evidence_ids: Optional[List[str]],
        turn: int,
        why: Optional[RootOriginWhy] = None,
    ) -> None:
        """Record the verdict. ``evidence_ids`` are the rows a ``True``
        verdict cites, already checked by the caller; a ``False`` verdict
        cites none, and carries ``why``. A ``False`` re-sent with no why keeps
        the why on record and its turn (a strict schema sends the field null
        on every entry), so only ``True`` or an explicit ``MECHANISM_SHOWN``
        clears a declared ``ORIGIN_UNKNOWN`` (#3382). A recorded verdict
        supersedes a refused one."""
        kept = (
            not verdict
            and why is None
            and self.metadata.get("root_terminal") is False
            and "root_terminal_why" in self.metadata
        )
        self.metadata["root_terminal"] = verdict
        self.metadata["root_terminal_evidence_ids"] = (
            list(evidence_ids or []) if verdict else []
        )
        self.metadata.pop("root_terminal_refused_turn", None)
        if kept:
            # A declaration stored in the turn the root was posited does not
            # count yet (``origin_unknown``'s floor); a later re-send carries
            # it past the floor rather than keeping it stuck there.
            first = self.root_first_attached_turn
            stored = self.metadata.get("root_terminal_turn")
            if isinstance(stored, int) and stored <= first < turn:
                self.metadata["root_terminal_turn"] = turn
            return
        self.metadata["root_terminal_turn"] = turn
        if verdict or why is None:
            self.metadata.pop("root_terminal_why", None)
        else:
            self.metadata["root_terminal_why"] = RootOriginWhy(why).value

    @property
    def root_attached_turn(self) -> int:
        """The turn a hypothesis last attached to this node as its root, else
        the turn the node was posited. A cause can be shown removed only once
        it is the case's posited cause (``cause_elimination_rows``)."""
        turn = self.metadata.get("root_attached_turn")
        return turn if isinstance(turn, int) else self.generated_at_turn

    @property
    def root_first_attached_turn(self) -> int:
        """The turn a hypothesis FIRST attached to this node as its root, else
        ``root_attached_turn`` (a node attached before this was recorded).
        Unlike ``root_attached_turn`` a later attach does not move it (#2501).
        A root stored with neither key (last attached before #2036,
        2026-10-16, or never attached) is floored at its ``generated_at_turn``
        until its next attach, which records that turn, so its floor can move
        once; readiness stays held there, because the cause leg's floor moves
        with it; a re-check after that attach then confirms window 0."""
        turn = self.metadata.get("root_first_attached_turn")
        return turn if isinstance(turn, int) else self.root_attached_turn


class CausalEdge(BaseModel):
    """A directed cause -> effect edge in the causal graph (methodology S1).

    cause_node_id produces effect_node_id. Edges sharing the same
    (effect_node_id, and_group) are co-necessary (an AND-set, M7); a null or
    distinct and_group denotes an independent (OR) alternative cause.
    """

    edge_id: str = Field(
        default_factory=lambda: f"ce_{uuid4().hex[:12]}",
        description="Unique causal-edge identifier",
        pattern=r"^ce_[a-f0-9]{12}$",
    )

    cause_node_id: str = Field(description="Upstream cause node")
    effect_node_id: str = Field(description="Downstream effect node (closer to D)")

    and_group: Optional[str] = Field(
        default=None,
        description=(
            "AND-set key (M7): edges with the same (effect_node_id, and_group) "
            "are co-necessary. Null/distinct = independent OR alternative cause."
        ),
    )

    reasoning: Optional[str] = Field(
        default=None, max_length=1000, description="Why this causal link holds"
    )

    created_at_turn: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def _no_self_loop(self) -> "CausalEdge":
        if self.cause_node_id == self.effect_node_id:
            raise ValueError("a causal edge cannot connect a node to itself")
        return self
