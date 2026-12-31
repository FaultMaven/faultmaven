"""Investigation Schemas for Structured Output

This module defines the Pydantic models used for LLM structured output generation.
It implements the "Form-Filler" pattern where the LLM returns a structured state update
along with its natural language response.

Design Reference:
- docs/architecture/investigation-engine/agent-behavioral-rules.md
- docs/architecture/investigation-engine/prompt-templates.md
- Investigation Architecture v2.0

Key Features:
- Stage-specific schemas (Dynamic Views) to minimize token usage
- Strict validation fields
- Integration with Case domain models
- Optional[List[T]] pattern for all list fields to handle LLM returning null

IMPORTANT: List Field Pattern (Fix for Turn 3 Pydantic Validation Errors)
===========================================================================
All list fields use the pattern: Optional[List[T]] = Field(default_factory=list)

This handles LLM behavior where empty lists are often returned as null instead of [].
The pattern provides:
- Accept null: Optional[List[T]] allows None values
- Accept []: Direct empty list accepted
- Accept ["item"]: Direct list with items accepted
- Default to []: default_factory=list ensures None becomes []

Without this pattern, LLM returning null causes Pydantic validation errors:
  "Input should be a valid array [type=list_type, input_value=None]"

Applied to 23 list fields across all schemas (see git blame for specific changes).
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import (
    Annotated,
    Any,
    ClassVar,
    Dict,
    List,
    Literal,
    Optional,
    get_args,
)

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from faultmaven.core.investigation.confidence_repair import (
    CONFIDENCE_UNREPAIRABLE,
    LINK_SET_ASIDE_ATTR,
    ConfidenceAction,
    ConfidenceRepair,
    classify,
    report,
    short_repr,
)
from faultmaven.modules.agent.domain.models.agentic import QueryIntent  # noqa: F401
from faultmaven.modules.case.contracts import (
    DECLARED_STABLE,
    PROCEED_UNMITIGATED,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
    HypothesisCategory,
    HypothesisState,
    InvestigationStage,
    MitigationDisposition,
    NeedObtainability,
    NeedPriority,
    NeedPurpose,
    NeedState,
    NodeType,
    SolutionType,
    TurnOutcome,
)


def _coerce_bare_int_to_new_index(v: Any) -> Any:
    """Coerce a bare index ``N`` to the ``new_index_N`` placeholder form.

    Some models (observed: Gemini) emit an unquoted integer where the schema
    declares ``str``. Gemini's function-calling tool spec carries ``type`` as
    advisory metadata rather than a decoding constraint, so the wire protocol
    accepts the integer and Pydantic 500s the turn client-side.

    A bare index ``N`` almost certainly means "the Nth item created this
    turn": every real ID in this schema carries a typed prefix
    (``hyp_``/``ev_``/``cn_``/``eneed_``), so a plain number cannot be a
    well-formed existing ID. Coercing turns a 500 into an ordinary
    ``new_index`` reference, which downstream resolution either resolves or
    fails soft on, exactly as it would for any other placeholder.

    Both the unquoted (``0``) and quoted (``"0"``) spellings are coerced. The
    soundness argument above is about the VALUE, not how it was quoted, and the
    quoted form is the worse failure: it satisfies ``str`` so it reaches
    ``_resolve_id_ref`` intact, matches nothing, and the reference is dropped
    with no exception and no metric — a silent loss, where the unquoted form at
    least fails soft into a correct link. ``int()`` normalises leading zeros so
    ``"007"`` and ``7`` resolve to the same placeholder. A padded ``" 0 "`` is
    the same value, so the digits are tested and coerced stripped. The test is
    ``isdecimal()``, what ``int()`` accepts: a superscript ``"²"`` passes
    ``isdigit()`` but not ``int()``, so it passes through unchanged.

    See [[project_pydantic_shape_failures_backlog]] Variant E.
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return f"new_index_{v}"
    if isinstance(v, str) and v.strip().isdecimal():
        return f"new_index_{int(v.strip())}"
    return v


# An ID-reference field whose contract admits a same-turn ``new_index_N``
# placeholder alongside a real prefixed ID. The test of membership is whether
# the field's CONSUMER resolves the placeholder — not how the field is named,
# and not what its description happens to say. ``EvidenceToAdd.source_file_id``
# stays plain ``str`` because its consumer only ever matches an
# already-persisted id (``_source_file_resolves`` refuses a row whose file is
# not one of the case's uploads). Annotating it would advertise a placeholder
# form the engine cannot honour. ``SolutionToAdd.node_ref`` is an ``IdRef``:
# the fix's target resolves a ``new_index_N`` through the turn's created nodes
# (``response_application._settle_fix_attempts``, #2036 D2.3).
#
# ⚠️ The test suite pins the description⇄annotation pairing, which is a PROXY
# for this rule, not the rule itself. It cannot see consumers. A new ref field
# whose consumer resolves ``new_index_N`` but whose description omits the word
# passes both direction tests and still 500s on a bare int — so when adding an
# ID-reference field, check its CONSUMER; do not rely on the tests to catch it.
#
# They do keep a residual bare-int exposure, which is deliberate: what a strict
# ID field should do with an int-where-string is the general shape-failure
# question ([[project_pydantic_shape_failures_backlog]]) and applies to every
# ``str`` field, not just ID-shaped ones. It is not settled here.
IdRef = Annotated[str, BeforeValidator(_coerce_bare_int_to_new_index)]


# =============================================================================
# Confidence fields: what an out-of-range value costs (fm#1502)
# =============================================================================
#
# Every probability-shaped field below keeps ``Field(ge=0.0, le=1.0)`` — that
# bound is what reaches the wire (fm#355) and it is not relaxed here. These
# validators only decide what a value the provider did NOT hold to the bound
# costs, and the answer depends on the field's ROLE (the rules and their reasons
# are in ``confidence_repair``):
#
# - ``_repair_add_confidence`` — ADD-shaped: rescale a percentage, coerce a
#   bool, otherwise raise so the backstop prunes THIS record only.
# - ``_drop_update_confidence`` — UPDATE-shaped, where absence means "keep the
#   stored value": drop the field, keep the record.
# - ``_set_aside_link_confidence`` — links, where absence means full confidence
#   on a new link but "keep" on a re-emitted one: set the value aside for ingest.
#
# The census in ``test_confidence_repair_1502.py`` fails if a [0, 1] field
# exists without one of these, so a new confidence field cannot silently fall
# back to the whole-record prune.


def _repair_add_confidence(cls: type, v: Any, info: ValidationInfo) -> Any:
    """ADD-shaped confidence: repair it, or fail its own record.

    Raises a ``CONFIDENCE_UNREPAIRABLE`` error rather than returning a value
    when nothing can be recovered: the degradation ladder prunes the list entry
    (the ``loc`` carries its index) or nulls the optional sub-object that holds
    it — never a sibling, never all of ``state_updates``.
    """
    if v is None:
        return v  # absence is the field's own business (default or required)
    kind, value = classify(v)
    if kind == "conforming":
        return value
    if kind in ("rescaled", "coerced"):
        report(
            info.context,
            ConfidenceRepair(
                schema=cls.__name__,
                field=info.field_name or "?",
                action=ConfidenceAction(kind),
                raw=v,
                value=value,
            ),
        )
        return value
    raise PydanticCustomError(
        CONFIDENCE_UNREPAIRABLE,
        "confidence {raw} is outside [0, 1] and is not a percentage or a "
        "boolean; nothing to recover, so the record carrying it is pruned",
        {"schema": cls.__name__, "field": info.field_name or "?", "raw": short_repr(v)},
    )


def _drop_update_confidence(cls: type, v: Any, info: ValidationInfo) -> Any:
    """UPDATE-shaped confidence: an out-of-range value drops the FIELD.

    ``None`` is what the consumer reads as "keep the stored value", so returning
    it keeps the record and leaves the stored value alone. A rescalable ``90``
    and a ``bool`` are dropped too, not repaired: the record already has a value,
    and the ruling keeps it rather than guess.
    """
    if v is None:
        return None
    kind, value = classify(v)
    if kind == "conforming":
        return value
    report(
        info.context,
        ConfidenceRepair(
            schema=cls.__name__,
            field=info.field_name or "?",
            action=ConfidenceAction.DROPPED,
            raw=v,
        ),
    )
    return None


def _set_aside_link_confidence(
    cls: type, data: Any, handler: Any, info: ValidationInfo
) -> Any:
    """Link confidence: move a non-conforming value OUT of the schema.

    The value is removed from the input, so the field takes its declared
    absence (``None`` on a node link, the ``1.0`` default on a hypothesis link
    — but outside ``model_fields_set`` either way), and the raw value is kept on
    a private attribute that no schema renders. Ingest reads it back
    (``confidence_repair.set_aside_link_confidence``) and decides new versus
    re-emitted, which only ingest can know.
    """
    raw = None
    if isinstance(data, dict):
        candidate = data.get("stance_confidence")
        if candidate is not None:
            kind, value = classify(candidate)
            if kind == "conforming":
                data = {**data, "stance_confidence": value}
            else:
                raw = candidate
                data = {k: v for k, v in data.items() if k != "stance_confidence"}
    instance = handler(data)
    if raw is not None:
        setattr(instance, LINK_SET_ASIDE_ATTR, raw)
        report(
            info.context,
            ConfidenceRepair(
                schema=cls.__name__,
                field="stance_confidence",
                action=ConfidenceAction.SET_ASIDE,
                raw=raw,
            ),
        )
    return instance


# =============================================================================
# Unified Ingestion Pipeline (v4.1)
# =============================================================================


@dataclass
class Attachment:
    """A file or pasted data submitted with a turn."""

    content: bytes
    filename: str
    content_type: str
    source_metadata: Optional[Dict[str, Any]] = None
    observed_at: Optional[datetime] = None
    """When this content was OBSERVED, if the caller knows — distinct from when
    it was submitted.

    A caller that forwards something it did not just witness knows this and the
    backend cannot infer it: the Slack agent forwards an alert posted hours
    earlier, and without this the only timestamp on the evidence is ingestion
    time, which asserts the alert is current. Seeds
    ``UploadedFile.coverage_*`` when the content carries no parseable
    timestamps of its own (an alert notification usually doesn't).

    ``None`` means *unknown*, not *now* — a caller that genuinely observed the
    content at submission time simply leaves it unset, and downstream treats
    unknown as unknown rather than fabricating currency.
    """


QuerySource = Literal["typed", "chosen", "generated"]
"""The turn route's ``query_source`` values (#2717)."""


@dataclass
class TurnPayload:
    """Universal turn payload — canonical input to the investigation pipeline.

    Every user turn is represented as an optional query + optional attachments.
    Both may be absent: an EMPTY turn (a bare @mention in Slack) is answered with a
    state-aware orientation (#1343). If attachments are present, they are
    preprocessed through Tier 0+1 before the LLM sees them; if they arrive with no
    query, an implicit system query is injected.
    """

    query: Optional[str] = None
    attachments: List[Attachment] = field(default_factory=list)
    intent: Optional["QueryIntent"] = None
    query_source: QuerySource = "typed"
    """Who wrote ``query``, as the client declares it (#2717): the user typed
    it, chose it (a chip), or the client generated it."""

    @property
    def has_attachments(self) -> bool:
        return len(self.attachments) > 0

    @property
    def has_query(self) -> bool:
        return self.query is not None and self.query.strip() != ""

    @property
    def typed_message(self) -> str:
        """What the user typed into the message box, or ``""`` (#2717).

        Only this is searched for system output the user typed: not a chosen
        chip, not a client's generated text, and not the server's composed
        query (a blank query with attachments)."""
        if self.has_query and self.query_source == "typed":
            return self.query or ""
        return ""

    @property
    def users_query(self) -> str:
        """The query the user wrote, typed or chosen, or ``""`` for a client's
        generated one (#2717)."""
        return "" if self.query_source == "generated" else (self.query or "")


# =============================================================================
# Shared Components
# =============================================================================


#: Distinguishes "the key is absent" from "the key is present and null". Only
#: the latter is a strict-mode null that needs restoring to its default.
_ABSENT = object()


class NullTolerantModel(BaseModel):
    """A model that reads an explicit ``null`` as "field omitted".

    Required by strict structured output (fm#1051). OpenAI's strict subset has
    no optional keys: every property must appear in ``required``, so a field the
    model has nothing to say about comes back as ``null`` rather than being left
    out. For a field that is not ``Optional`` but *does* carry a default —
    ``action_type = "FREE_SPEECH"``, ``is_incident_report = False`` — Pydantic
    rejects that ``null``, which would turn schema enforcement into a fresh
    source of the very validation failure it was added to prevent.

    Dropping the key restores the default, which is exactly the meaning the
    model intended.

    **The rule is "has a non-``None`` default", not "is not ``Optional``"**
    (fm#1057). The narrower spelling only caught the fields that would *raise*,
    and those are the harmless half — a validation error is loud. The dangerous
    half is silent: ``Optional[List[X]] = Field(default_factory=list)`` accepts
    the ``null``, so the field lands as ``None`` where every previous turn gave
    it ``[]``. Extending the four ``InvestigationResponse_*`` schemas to strict
    exposed 47 such fields at once — ``evidence_to_add``, ``hypotheses_to_add``,
    ``causal_nodes_to_add`` and the rest of the state-update payload. Keying on
    the default covers both halves with one rule: where a default exists, it is
    the meaning of "absent", and strict mode spells absent as ``null``.

    A field whose default *is* ``None`` keeps its ``None`` — there the value and
    the absence coincide, so there is nothing to restore.

    Inherit this anywhere a defaulted field is reachable from a strict-enabled
    schema. ``test_schema_strict_mode.py`` fails if such a field exists without
    it, so the requirement is enforced rather than remembered.
    """

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls_for_defaulted_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        dropped = {
            name
            for name, field in cls.model_fields.items()
            if not field.is_required() and data.get(name, _ABSENT) is None
            # Evaluated last: it runs the default_factory, and only for a field
            # the model actually nulled.
            and field.get_default(call_default_factory=True) is not None
        }
        if not dropped:
            return data
        return {k: v for k, v in data.items() if k not in dropped}


class EvidenceConclusion(BaseModel):
    """One conclusion drawn from the evidence."""

    observation: str = Field(description="What was observed in the evidence")
    inference: str = Field(description="What this implies about the problem")
    confidence: float = Field(
        ge=0.0, le=1.0, description="Confidence in this inference"
    )

    @field_validator("confidence", mode="before")
    @classmethod
    def _repair_confidence(cls, v: Any, info: ValidationInfo) -> Any:
        return _repair_add_confidence(cls, v, info)


def _coerce_justification_to_text(v: Any) -> Any:
    """Accept the shapes a provider reaches for when writing prose into a field.

    Declaring the justifications as four ``Optional[str]`` fields is what makes
    the enclosing schema strict-representable, but it also narrowed a type that
    used to be ``Dict[str, Any]`` — under which ANY value validated. That
    narrowing had no recovery path: the error location
    (``evidence_trail.milestone_justifications.<milestone>``) carries no
    list index; the ``state_updates`` rung leaves ``evidence_trail`` just
    as invalid; and the ``agent_response`` rung does not fire when the model
    DID answer, so ``_validate_with_degradation`` re-raised and the turn 500ed.
    Since fm#1502 the ladder nulls an invalid OPTIONAL sub-object instead
    (``_prune_invalid_sub_records``), which here would discard the whole
    ``evidence_trail`` — every justification and conclusion for one badly
    typed reason. Coercing the value keeps them, so it stays the answer.

    A justification is prose that is only ever read as "is this milestone
    justified" plus a truncated log line, so a model that answers with a list
    of reasons has said something, not nothing. Rendering it as text keeps the
    pre-fm#1057 tolerance without widening the declared type. Blank results
    still count as absent — ``as_dict`` drops them.
    """
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        return "; ".join(str(item) for item in v)
    return str(v)


#: A justification field that tolerates a non-string value from a provider that
#: is not schema-enforced, rather than 500ing an otherwise-usable turn.
_JustificationText = BeforeValidator(_coerce_justification_to_text)


class MilestoneJustifications(NullTolerantModel):
    """Why each milestone the LLM CHANGED this turn was changed.

    Declared per milestone rather than as a free-form map (fm#1057). The wire
    shape is unchanged — still an object keyed by milestone name — but the keys
    are now *declared*, which is what makes the enclosing schema expressible in
    OpenAI's strict subset. A ``Dict[str, Any]`` emits an object with no
    ``properties``, and strict mode demands ``additionalProperties: false`` on
    every object, so the map would have been rendered as an object that can
    never hold a key: every milestone structurally guaranteed unjustified.

    The map was never genuinely free-form. Its key domain is exactly the
    boolean fields of :class:`MilestoneUpdates` — the milestones the engine can
    observe being completed — plus ``mitigation_disposition`` (#2100), so
    declaring them loses nothing and gains the model an explicit list of what
    it is allowed to justify.

    ``test_schema_strict_mode.py`` pins this field set against
    ``MilestoneUpdates``; adding a gate milestone without adding its
    justification here would make that milestone permanently unjustifiable.
    """

    symptom_verified: Annotated[Optional[str], _JustificationText] = None
    mitigation_accepted: Annotated[Optional[str], _JustificationText] = None
    mitigation_verified: Annotated[Optional[str], _JustificationText] = None
    mitigation_disposition: Annotated[Optional[str], _JustificationText] = None
    solution_accepted: Annotated[Optional[str], _JustificationText] = None

    def as_dict(self) -> Dict[str, str]:
        """The justifications that actually say something, keyed by milestone.

        **The single null-to-absent conversion point, and it is load-bearing.**
        Every consumer asks "is this milestone justified?" as a membership test.
        Under strict mode the model must emit all four keys, ``null`` where it
        had nothing — so a plain ``model_dump()`` would report every milestone
        as justified and the reasoning gate would stop rejecting anything. That
        is a silent fail-OPEN: the gate still runs, still logs, and never fires.

        Blank and whitespace-only strings are dropped for the same reason. A
        model forced to produce a key for a milestone it did not change has to
        put *something* there, and ``""`` is the cheapest something; before
        strict it simply omitted the key. Treating blank as absent keeps
        "justified" meaning what it meant.
        """
        return {
            name: value
            for name, value in self.model_dump(exclude_none=True).items()
            if str(value).strip()
        }


# Forces the LLM to justify each state change with its evidence before making
# it. Reference: Prompt Engineering Guide Section 13.
#
# A docstring on this class, and on EvidenceConclusion, is sent to the model:
# it becomes the tool schema's description, and the class name its title.
# Anthropic's reasoning_extraction classifier refuses a schema that asks the
# model to write out its reasoning, by name or by wording (fm#1751), so the
# model-facing text here speaks of evidence, never of reasoning.
# test_evidence_trail_wording_1751.py pins it.
class EvidenceTrail(NullTolerantModel):
    """The evidence behind this turn's state changes: what was observed, what it implies, and which milestone each piece of evidence justifies. Filled in BEFORE state_updates."""

    evidence_analyzed: Optional[List[str]] = Field(
        default_factory=list,
        description=(
            "Turn references (for example 'turn_2') to evidence collected on an "
            "earlier turn that supports a milestone you change. Leave empty for "
            "this turn's evidence. Never ev_ IDs."
        ),
    )
    conclusions: Optional[List[EvidenceConclusion]] = Field(
        default_factory=list,
        description="Each conclusion, with the observation that supports it.",
    )
    milestone_justifications: MilestoneJustifications = Field(
        default_factory=MilestoneJustifications,
        description=(
            "MANDATORY: For EVERY milestone you CHANGE in milestones, fill in the "
            "matching field here with a justification citing specific evidence IDs. "
            "Example: {'symptom_verified': 'Connection errors confirmed per ev_abc123'}. "
            "Leave a milestone's field null when you did not change that milestone. "
            "A milestone you change WITHOUT a justification is rejected."
        ),
    )
    uncertainties: Optional[List[str]] = Field(
        default_factory=list,
        description="What remains unclear or uncertain after this analysis",
    )


class ProblemConfirmation(BaseModel):
    """Agent's initial understanding of the problem."""

    problem_type: Literal["error", "slowness", "unavailability", "data_issue", "other"]
    severity_guess: Literal["critical", "high", "medium", "low", "unknown"]


class PreliminaryUrgency(NullTolerantModel):
    """Early urgency signal based on BUSINESS IMPACT."""

    level: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    is_ongoing: bool
    is_incident_report: bool = Field(
        default=False,
        description=(
            "True ONLY when the user is actively reporting a current problem "
            "affecting their systems. False for informational/how-to questions, "
            "even if the topic involves failures or outages."
        ),
    )
    impact_assessment: str


class MilestoneUpdates(NullTolerantModel):
    """Milestones the LLM can set to True (never False).

    Two categories:

    1. PROGRESS INDICATORS — provide context and analytics, do not drive
       stage transitions.
    2. STAGE-GATE MILESTONES — drive stage transitions when set. The LLM is
       the compliance detector: it sets these in structured output when it
       recognizes that the user has complied with a ProposedAction
       (Framework doc §4.1).

    NOTE: solution_verified is NOT settable here. It requires the User-Agent
    Handshake pattern via ProposedTransition.
    """

    # Progress indicators (LLM-settable, non-stage-driving)
    symptom_verified: Optional[bool] = None
    # The rows that showed the problem (#1906 D1). IdRef: the verifying-row
    # writer resolves ``new_index_N`` against this response's evidence rows.
    symptom_verification_evidence_ids: Optional[List[IdRef]] = Field(
        default_factory=list,
        description=(
            "The symptom_evidence ids (or new_index_N for rows added in this "
            "response) that show the problem: with symptom_verified, and on "
            "any later turn while no row is on record as having shown it. A "
            "post-fix observation names one of them in rechecks."
        ),
    )
    # root_cause_identified removed (INV-35): identification is engine-derived
    #   from a validated, uncontested chain root (§9.2), never an LLM self-claim.
    #   The LLM builds and grounds the chain; ``root_cause_likelihood`` carries
    #   its confidence. There is no self-certification boolean.
    root_cause_likelihood: Optional[float] = Field(None, ge=0.0, le=1.0)
    # solution_proposed removed (3F) — engine-derived from live SOLUTION
    # offers at the assessment recompute (INV-32), never LLM-set
    root_cause_method: Optional[
        Literal[
            "direct_analysis",
            "hypothesis_validation",
            "single_shot_validation",
            "correlation",
            "user_provided",
            "other",
        ]
    ] = Field(
        None,
        description="How root cause was identified: direct_analysis | hypothesis_validation | single_shot_validation | correlation | user_provided | other",
    )

    # Implementation feasibility of the SELECTED solution (assessment signal).
    # Set to "deferred" when the cause + fix are known but the fix cannot be
    # applied/verified during this session (e.g. it needs an out-of-band change
    # request, a maintenance window, or another team). "deferred" routes the
    # case to CLOSE-with-documented-solution (redesign §3.1 row 3 / §6 Q2).
    solution_feasible: Optional[Literal["now", "deferred"]] = Field(
        None,
        description=(
            "Whether the selected solution can be applied this session: 'now' "
            "(default) or 'deferred' (known fix, but implementation happens "
            "out-of-band / takes time). 'deferred' means the case should be "
            "closed with the solution documented, not held open waiting. A fix "
            "carried out (accepted or reported) whose effect the record shows "
            "is not deferred: propose remaining work as its own fix (not a "
            "workaround, with a description of its own), and set "
            "solution_feasible to 'deferred' in that same response."
        ),
    )

    # Stage-gate milestones (LLM-settable, drive stage transitions)
    # The LLM sets these when it detects user compliance with a pending
    # ProposedAction — the user's action is the trigger, the LLM recognizes it.
    mitigation_accepted: Optional[bool] = None
    mitigation_verified: Optional[bool] = None
    # What a mitigation carries that is not an observation (#2100): the user's
    # own account that it holds, or the stall's choice to go on without one.
    # An enum, not a boolean; justified like a milestone.
    mitigation_disposition: Optional[MitigationDisposition] = Field(
        None,
        description=(
            "declared_stable when the user says the mitigation holds; "
            "proceed_unmitigated when the user chooses to go on to the root "
            "cause without one. Never mitigation_verified."
        ),
    )
    # The user's answer to relief (#3332, #3425): an enum, not a milestone,
    # never justified; the stage gate records it on the case.
    relief: Optional[Literal["declined", "unavailable"]] = Field(
        None,
        description=(
            "declined when the user declines relief: a mitigation offered, or "
            "relief refused before any offer, never with mitigation_accepted; "
            "unavailable when the user cannot carry out the relief offered."
        ),
    )
    solution_accepted: Optional[bool] = None
    # Which fix the user carried out: each execution registers once, for the
    # fix it names (#2105). IdRef: the stage gate resolves ``new_index_N``.
    accepted_action_ref: Optional[IdRef] = Field(
        None,
        description=(
            "The ACTION_ID of the SOLUTION the user carried out, or new_index_N "
            "for the Nth entry of this response's solutions_to_add. Read only "
            "with solution_accepted."
        ),
    )
    # The message that reported the fix dates it (#2427). Read only with
    # solution_accepted. An enum, not a boolean: not a milestone.
    accepted_fix_reported_in: Optional[Literal["this_message", "previous_message"]] = (
        Field(
            None,
            description=(
                "Which user message reported carrying out the fix: this one "
                "(default) or the previous one."
            ),
        )
    )

    # UPDATE-shaped (fm#1502): ``None`` keeps ``progress.root_cause_likelihood``
    # as it stands, so an out-of-range value costs this field and nothing else.
    @field_validator("root_cause_likelihood", mode="before")
    @classmethod
    def _drop_root_cause_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _drop_update_confidence(cls, v, info)

    # An off-enum value costs this field alone (#2427): unset dates the fix to
    # this turn, and ``solution_accepted`` with ``accepted_action_ref`` stand.
    # Reported as a confidence drop is (fm#1502); the apply step tells the model.
    @field_validator("accepted_fix_reported_in", mode="before")
    @classmethod
    def _drop_unknown_fix_report(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None or v in ("this_message", "previous_message"):
            return v
        report(
            info.context,
            ConfidenceRepair(
                schema=cls.__name__,
                field=info.field_name or "?",
                action=ConfidenceAction.DROPPED,
                raw=v,
                detail=(
                    "is not this_message or previous_message; field dropped, "
                    "the fix is dated to this turn"
                ),
            ),
        )
        return None

    # An off-enum value costs this field alone (#2100), reported as above.
    @field_validator("mitigation_disposition", mode="before")
    @classmethod
    def _drop_unknown_disposition(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None or v in get_args(MitigationDisposition):
            return v
        report(
            info.context,
            ConfidenceRepair(
                schema=cls.__name__,
                field=info.field_name or "?",
                action=ConfidenceAction.DROPPED,
                raw=v,
                detail=(
                    f"is not {DECLARED_STABLE} or {PROCEED_UNMITIGATED}; field dropped"
                ),
            ),
        )
        return None

    # An off-enum value costs this field alone (#3332), reported as above.
    @field_validator("relief", mode="before")
    @classmethod
    def _drop_unknown_relief(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None or v in ("declined", "unavailable"):
            return v
        report(
            info.context,
            ConfidenceRepair(
                schema=cls.__name__,
                field=info.field_name or "?",
                action=ConfidenceAction.DROPPED,
                raw=v,
                detail="is not declined or unavailable; field dropped",
            ),
        )
        return None


# The docstring and the field descriptions below are sent to the model. Keep
# them free of the vocabulary ``test_evidence_trail_wording_1751`` audits
# (fm#1751): Anthropic refuses a schema that asks the model to write out its
# reasoning, so the "why" fields are named ``*_basis``.
class ProblemVerificationUpdate(NullTolerantModel):
    """What the evidence says about the confirmed problem statement beyond
    verifying it: the statement is inaccurate, or the problem never existed."""

    revised_problem_statement: Optional[str] = Field(
        None,
        description=(
            "Set ONLY when evidence shows a real problem that the confirmed "
            "statement describes inaccurately — a different symptom, component, "
            "scope or time. Describe what is OBSERVED, never its cause, in at "
            "most 500 characters. Added precision alone is not a revision. The "
            "user re-confirms it before it applies."
        ),
    )
    revision_evidence_ids: Optional[List[IdRef]] = Field(
        default_factory=list,
        description=(
            "symptom_evidence ids (or new_index_N for rows added this turn) "
            "that show the problem as revised."
        ),
    )
    revision_basis: Optional[str] = Field(
        None,
        description="What in the evidence differs from the confirmed statement.",
    )
    problem_invalidated: Optional[bool] = Field(
        None,
        description=(
            "True ONLY when evidence from where and when the symptom was "
            "reported shows it was never present: a false alarm. Not for a "
            "problem that is merely not happening right now, and not for "
            "missing data."
        ),
    )
    invalidation_evidence_ids: Optional[List[IdRef]] = Field(
        default_factory=list,
        description=(
            "symptom_absence_evidence ids (or new_index_N for rows added this "
            "turn) showing the reported symptom was not present."
        ),
    )
    invalidation_basis: Optional[str] = Field(
        None, description="What in the evidence shows the problem never existed."
    )
    invalidation_withdrawn: Optional[bool] = Field(
        None,
        description=(
            "True when the user disputes a false-alarm finding with new "
            "information: the problem goes back to unverified."
        ),
    )
    withdrawal_basis: Optional[str] = Field(
        None, description="What the user said that disputes the finding."
    )
    rca_infeasible: Optional[bool] = None
    rca_infeasible_rationale: Optional[str] = None


#: What the model may name as an evidence row's source: every
#: ``EvidenceSourceType`` but ``ENGINE_INFERENCE``, which only the engine writes.
#: Built from the domain enum so the two cannot drift.
SubmittedSourceType = Enum(
    "SubmittedSourceType",
    {
        member.name: member.value
        for member in EvidenceSourceType
        if member is not EvidenceSourceType.ENGINE_INFERENCE
    },
    type=str,
)


class EvidenceToAdd(NullTolerantModel):
    """A claim-anchored evidence record the LLM is creating this turn.

    Post-010 strict evidence model: every evidence row is the LLM's
    choice to record a focused, claim-relevant extract.
    Files are data (``uploaded_files``); evidence is the verbatim
    slice that supports a specific claim.

    Source rule: evidence is submitted data (#1930). Every row names the
    uploaded file its extract came from (``source_file_id``, visible in the
    ``<evidence file_id="...">`` and ``<uploaded_file file_id="...">``
    attributes in the prompt context). What the user wrote in a chat
    message is a claim and never a source. The engine refuses a row whose
    file is not one of the case's uploads, at apply time and in place, so
    the row's position (which ``new_index_N`` refs count) is kept.

    Milestone Attribution (Option 2.5 — Three-Tier Logic):

    Tier 1: MilestoneUpdates drives milestone state (turn-level, LLM specifies)
    Tier 2: System infers advances_milestones from category (automatic, handles 90%)
    Tier 3: LLM overrides via advances_milestones field (optional, handles 10%)

    The advances_milestones field is OPTIONAL. If omitted, the system
    will automatically infer milestone attribution based on the
    evidence category and milestones completed this turn using
    CATEGORY_MILESTONE_MAP.
    """

    summary: str
    extract: Optional[str] = Field(
        default=None,
        description=(
            "Optional verbatim quote drawn from the source. For "
            "file-backed evidence: a focused slice (one or a few lines) "
            "of system output the file contains. Leave empty when the "
            "summary is self-contained. Do NOT put the user's own "
            "description or paraphrase here — the rule is 'extract is "
            "system output, not user words'."
        ),
    )
    category: EvidenceCategory
    source_type: SubmittedSourceType
    # Defaults to "" so a row that omits the key is refused at apply, in place,
    # like a null — failing it here would drop it from the list and shift every
    # later ``new_index_N`` ref.
    source_file_id: str = Field(
        default="",
        description=(
            "The uploaded file this extract came from: copy the file_id "
            'verbatim from the <evidence file_id="..."> or '
            '<uploaded_file file_id="..."> attributes in the prompt '
            "context. REQUIRED: evidence is data the user submitted. "
            "Something the user wrote in their chat message is never "
            "evidence, and a row naming no uploaded file is refused."
        ),
    )
    likelihood: float = Field(0.8, ge=0.0, le=1.0)
    # What a post-fix observation re-observes (#1906 D1). IdRef: resolved
    # after every row of this response has its slot, so a forward
    # ``new_index_N`` resolves.
    rechecks: Optional[IdRef] = Field(
        default=None,
        description=(
            "On an observation made after the fix, whether recorded here or "
            "done out of band (symptom_absence_evidence, "
            "causal_absence_evidence, or symptom_evidence showing the problem "
            "still present): the id of the row it re-checks, or new_index_N "
            "for a row of this response. For the problem, a row that showed "
            "it; for the cause, a row that showed the root cause's state "
            "(what the fix changed) or one its terminal verdict cites (the "
            "cited basis). An observation naming no row confirms and "
            "disconfirms nothing; one naming another row of the cause "
            "confirms nothing, though it can show a fix failed."
        ),
    )

    @field_validator("summary", mode="before")
    @classmethod
    def truncate_summary(cls, v):
        # Domain Evidence.content has no length cap, but the summary is the
        # short-form description used for UI. Verbose providers (e.g. DeepSeek
        # on logs-zookeeper) overshoot 500; truncate softly so the turn does
        # not 500. Same graceful-degrade pattern as the binary-decode
        # placeholder. See ISS-057.
        if isinstance(v, str) and len(v) > 500:
            return v[:489] + " [...trunc]"
        return v

    advances_milestones: Optional[List[str]] = Field(
        default=None,
        description=(
            "OPTIONAL: Override system-inferred milestone attribution. "
            "If omitted, system infers from category + milestones completed this turn. "
            "Only specify when automatic inference is incorrect (rare edge case)."
        ),
    )

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, v):
        """Strict category validation.

        Unrecognized categories raise ``ValidationError`` and fail the
        turn — no automatic LLM retry (``LLMErrorHandler`` classifies
        the error as ``UNKNOWN_ERROR`` and returns ``ErrorAction.FAIL``
        on the first attempt). The strict enum constraint is enforced
        at decode time by STRICT / FUNCTION_CALLING modes, so in
        practice this path is rarely hit. Valid values (the verification
        quartet): ``symptom_evidence`` / ``causal_evidence`` /
        ``symptom_absence_evidence`` / ``causal_absence_evidence``.
        """
        if isinstance(v, str):
            return EvidenceCategory(v)
        return v

    @field_validator("source_type", mode="before")
    @classmethod
    def _read_engine_inference_as_text(cls, v: Any) -> Any:
        """A model that copies ``engine_inference`` from the evidence it was
        shown gets ``text``: only the engine writes that type.

        Read rather than refused, because a row that fails validation is
        dropped from the list and shifts every later ``new_index_N`` ref; it
        then stands or falls on its file at apply, like any other row.
        """
        value = getattr(v, "value", v)
        if value == EvidenceSourceType.ENGINE_INFERENCE.value:
            return SubmittedSourceType.TEXT
        return v

    @field_validator("source_file_id", mode="before")
    @classmethod
    def _missing_source_file_is_empty(cls, v: Any) -> Any:
        """A null file id parses as ``""``: refused at apply, in place.

        A strict provider always sends the key; a null still arrives from a
        best-effort one, and failing the row here would drop it from the list
        and shift every later ``new_index_N`` ref onto the wrong row.
        """
        return "" if v is None else v

    # ADD-shaped (fm#1502). This replaced ``validate_likelihood``, an
    # after-mode ``max(0, min(1, v))`` clamp that could never fire — an after
    # validator runs once ``le=1.0`` has already rejected the value — and would
    # have been the clamp the ruling rejects if it had.
    @field_validator("likelihood", mode="before")
    @classmethod
    def _repair_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _repair_add_confidence(cls, v, info)


class HypothesisToAdd(BaseModel):
    """New hypothesis to track."""

    statement: str
    category: HypothesisCategory
    likelihood: float = Field(ge=0.0, le=1.0)
    rationale: str
    # Stays Optional in BOTH flag states by design: the field is always in the
    # serialized schema, the flag-off baseline emits no chains, and the engine
    # tolerates an unrooted hypothesis (graceful fallback). Do NOT make it
    # required — that would break the flag-off baseline and the fallback.
    root_node_ref: Optional[IdRef] = Field(
        default=None,
        description=(
            "Chain mode: the causal node that is this hypothesis's ROOT cause — "
            "an existing node id (cn_...) or 'new_index_N' of a node in "
            "causal_nodes_to_add. When the CAUSAL CHAINS instructions are active, "
            "set this for EVERY hypothesis; it links the hypothesis to its root→D "
            "chain."
        ),
    )
    root_is_terminal: Optional[bool] = Field(
        default=None,
        description=(
            "The why-stopping verdict on this hypothesis's root (clause b of the "
            "ROOT-CAUSE TEST), citing its rows in terminal_basis_evidence_ids. "
            "false: a causal_evidence row shows a mechanism that produces the "
            "state again (a fixed lifetime with no renewal, a job that rewrites "
            "the value); the cause is held until re-rooted onto it. true: a row "
            "shows how the state came to be (a single act such as a person's "
            "edit or a one-off change, a defect, or a control never put in "
            "place) and none shows such a mechanism. A verdict citing no "
            "qualifying row is refused. With no verdict, the validated root is "
            "the identified cause: an origin no row shows is a follow-up and "
            "holds nothing. A mechanism found later reopens the verdict; "
            "proving that no other writer exists is not asked."
        ),
    )
    terminal_basis_evidence_ids: Optional[List[IdRef]] = Field(
        default=None,
        description=(
            "The causal_evidence rows root_is_terminal cites (ev_... or "
            "'new_index_N' of a row in evidence_to_add). For true: rows showing "
            "how this root state came to be, such as how it was issued or set "
            "and by what act, recorded since the root, or a root it deepens, "
            "was posited; a row showing only that the state exists is not one. "
            "For false: rows showing the mechanism that produces it again."
        ),
    )

    # ADD-shaped (fm#1502): the statement, category, rationale and chain are
    # worth more than one bad number, so a percentage is rescaled rather than
    # the hypothesis pruned.
    @field_validator("likelihood", mode="before")
    @classmethod
    def _repair_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _repair_add_confidence(cls, v, info)


class HypothesisUpdate(BaseModel):
    """Update to an existing hypothesis.

    Pair integrity: when ``status`` is set to ``REFUTED``, ``refutation_reason``
    MUST also be provided (max 200 chars). The orchestration layer rejects
    updates that carry one without the other. If there is no disproof
    evidence, use ``state=RETIRED`` instead (no reason required).

    The hypothesis being updated is named by ``hypothesis_id`` on the entry
    itself. It used to be the KEY of a ``Dict[str, HypothesisUpdate]``, which
    made the enclosing schema inexpressible under strict mode: a map keyed by a
    hypothesis id is an object with no declared properties, and strict mode
    cannot represent one (fm#1057). Unlike ``milestone_justifications``, the key
    domain here is genuinely open — ids are minted per case — so the id moves
    onto the entry and the field becomes a list, matching ``hypotheses_to_add``.
    """

    hypothesis_id: IdRef = Field(
        description=(
            "Which hypothesis this entry updates: an existing id (hyp_...) or "
            "'new_index_N' referring to the Nth entry in hypotheses_to_add this "
            "same turn."
        ),
    )
    likelihood: Optional[float] = Field(None, ge=0.0, le=1.0)
    state: Optional[HypothesisState] = None
    refutation_reason: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Required when setting state=REFUTED. Cite the evidence that "
            "disproves the hypothesis: what its chain would produce and the "
            "observation that contradicts it. The refutation stands only when "
            "that evidence is linked to the hypothesis or its chain with "
            "stance REFUTES, this turn or earlier, or a failed fix of it is "
            "recorded. Not used for other statuses."
        ),
    )
    root_node_ref: Optional[IdRef] = Field(
        default=None,
        description=(
            "Chain mode: anchor or RE-ROOT this existing hypothesis onto a causal "
            "node — an existing node id (cn_...) or 'new_index_N' of a node in "
            "causal_nodes_to_add. When the CAUSAL CHAINS instructions are active, set "
            "this for any existing hypothesis not yet anchored (its ROOT cause) or "
            "being deepened (the chain's new deepest root, leaving its placeholder "
            "root). Not for REFUTED entries."
        ),
    )
    root_is_terminal: Optional[bool] = Field(
        default=None,
        description=(
            "The why-stopping verdict on this hypothesis's root (its new root when "
            "root_node_ref re-roots it): true or false as for hypotheses_to_add, "
            "citing its rows; null leaves it unchanged."
        ),
    )
    terminal_basis_evidence_ids: Optional[List[IdRef]] = Field(
        default=None,
        description=(
            "The causal_evidence rows root_is_terminal cites (ev_... or "
            "'new_index_N' of a row in evidence_to_add), as for hypotheses_to_add."
        ),
    )

    # UPDATE-shaped (fm#1502): ``None`` is "no likelihood change", so the
    # stored value stands and the rest of the entry — a REFUTED state and its
    # reason included — still applies. Pruning the entry used to lose the
    # refutation to a bad number.
    @field_validator("likelihood", mode="before")
    @classmethod
    def _drop_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _drop_update_confidence(cls, v, info)

    @field_validator("state", mode="before")
    @classmethod
    def validate_status(cls, v):
        """
        Validate hypothesis state against HypothesisState enum.

        Maps known LLM aliases (e.g., "TESTING" -> ACTIVE) and rejects
        unrecognized values by returning None (no status update).
        """
        if v is None:
            return None
        if isinstance(v, HypothesisState):
            return v
        if isinstance(v, str):
            # Map known LLM aliases to valid enum values
            aliases = {"TESTING": "active", "testing": "active"}
            mapped = aliases.get(v, v.lower())
            try:
                return HypothesisState(mapped)
            except ValueError:
                import logging

                logger = logging.getLogger(__name__)
                logger.warning(
                    f"LLM returned unrecognized hypothesis state '{v}', "
                    f"ignoring status update",
                    extra={
                        "status_attempted": v,
                        "alert_team": "llm_integration",
                        "severity": "warning",
                        "metric": "hypothesis.status_fallback",
                    },
                )
                return None
        return v


class HypothesisEvidenceLinkToAdd(NullTolerantModel):
    """Link evidence to a hypothesis."""

    hypothesis_id_ref: IdRef = Field(
        description=(
            "Hypothesis ID string (format: hyp_xxxxxxxxxxxx) or "
            "'new_index_N' if created this turn. MUST be a string — "
            "do not emit a bare integer."
        )
    )
    evidence_id_ref: IdRef = Field(
        description=(
            "Evidence ID string (format: ev_xxxxxxxxxxxx) or "
            "'new_index_N' if created this turn. MUST be a string — "
            "do not emit a bare integer."
        )
    )
    stance: EvidenceStance
    reasoning: str
    stance_confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Confidence in the stance assessment (0.0-1.0)",
    )

    # fm#1502: new versus re-emitted is decided at ingest — see
    # ``_set_aside_link_confidence`` and ``confidence_repair``.
    _stance_confidence_set_aside: Any = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def _set_aside_confidence(
        cls, data: Any, handler: Any, info: ValidationInfo
    ) -> Any:
        return _set_aside_link_confidence(cls, data, handler, info)


# Chain-emission contract (Two-Dimensional Hypothesis Methodology §5/§9.1).
# Carried to the LLM via the ``causal_nodes_to_add`` / ``causal_edges_to_add`` /
# ``node_evidence_links`` fields on the investigation ``state_updates`` and
# consumed by ``causal_graph.ingest_emitted_chain``. Chain emission is always
# active: the prompt block that teaches them and the engine ingestion both run
# unconditionally.
class CausalNodeToAdd(BaseModel):
    """A causal node emitted during lazy backward expansion (methodology §5/S3).

    The lazy primitive is "this state directly produces <a node closer to the
    problem>", so a node carries the single downstream edge it creates via
    ``produces``. The PROBLEM node ``D`` is engine-seeded, never emitted here.
    """

    statement: str
    node_type: NodeType = Field(
        description="'root' (a candidate root cause) or 'intermediate' (a state on the way to D)."
    )
    produces: Optional[IdRef] = Field(
        default=None,
        description=(
            "The node this directly causes (one step closer to the problem): an "
            "existing node id (cn_...), 'D' for the problem node, or 'new_index_N' "
            "referencing another node in this same causal_nodes_to_add list."
        ),
    )
    and_group: Optional[str] = Field(
        default=None,
        description=(
            "If this node is co-necessary with other causes of the same `produces` "
            "(an AND-set, M7), a shared key marking the group; null/distinct = an "
            "independent (OR) alternative cause."
        ),
    )


class CausalEdgeToAdd(BaseModel):
    """An explicit cause→effect edge, for convergence (S2) or links beyond a
    node's own ``produces``."""

    cause: IdRef = Field(
        description="Cause node ref: existing id, 'D', or 'new_index_N'."
    )
    effect: IdRef = Field(
        description="Effect node ref: existing id, 'D', or 'new_index_N'."
    )
    and_group: Optional[str] = Field(default=None, description="AND-set key (M7).")
    reasoning: Optional[str] = Field(default=None)


class DeductiveValidationToAdd(BaseModel):
    """Validate an UNOBSERVABLE root cause by proof-by-exclusion (§7.1.1).

    Emit ONLY when a root cause leaves no direct footprint to confirm (a race
    condition, a transient blip, silent corruption) AND every *other* candidate in
    a differential you certify COMPLETE has been empirically refuted. This is the
    one place you assert the differential is collectively exhaustive (F4) — the
    guard the engine cannot check for you. The engine independently re-checks that
    ≥2 alternatives existed and ALL but this survivor are ABSOLUTELY (counterfactually)
    refuted before it validates, so a wrong exhaustiveness claim cannot fabricate a
    validation on its own; and a deductively-validated cause unlocks TREATMENT only —
    the case still resolves only on a counterfactual confirmation (§7.2). Do NOT use
    this to shortcut a cause you could confirm with direct evidence — validate that
    empirically via ``node_evidence_links`` instead.
    """

    survivor_node_ref: IdRef = Field(
        description=(
            "The surviving ROOT cause to validate by exclusion: an existing "
            "``cn_...`` id, or ``new_index_N`` for a root emitted this turn."
        )
    )
    exhaustive_rationale: str = Field(
        max_length=1000,
        description=(
            "Why this cause's differential is collectively exhaustive (F4): which "
            "candidate families you considered and why no other could produce D's "
            "observed signature — the basis for the exhaustiveness certification."
        ),
    )


class NodeEvidenceLinkToAdd(BaseModel):
    """Link evidence to a specific causal NODE (rung-level), not the whole chain
    — what makes step-by-step descent and AND-validation computable (§9.1)."""

    node_ref: IdRef = Field(description="Node ref: existing id, 'D', or 'new_index_N'.")
    evidence_id_ref: IdRef = Field(
        description="Evidence ID (ev_...) or 'new_index_N' if created this turn."
    )
    stance: EvidenceStance
    reasoning: str
    stance_confidence: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Confidence in the stance assessment (0.0-1.0). A SUPPORTS link "
            "below 0.6 is treated as correlational color, NOT causal "
            "grounding — it will not count toward validating the node. A "
            "REFUTES link below 0.6 is not counted against the node: it "
            "neither refutes it nor keeps it from validating. Omit to mean "
            "full confidence on a NEW link, or "
            "to keep the existing value when re-emitting a link."
        ),
    )

    # fm#1502: new versus re-emitted is decided at ingest — see
    # ``_set_aside_link_confidence`` and ``confidence_repair``.
    _stance_confidence_set_aside: Any = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def _set_aside_confidence(
        cls, data: Any, handler: Any, info: ValidationInfo
    ) -> Any:
        return _set_aside_link_confidence(cls, data, handler, info)


class EvidenceNeedUpdate(NullTolerantModel):
    """LLM-emitted: create a new evidence need OR update an existing one.

    Evidence needs are the demand-side counterpart to evidence rows —
    a persistent registry of "what data would advance this case." See
    docs/architecture/investigation-engine/evidence-needs-design.md.

    On create (``need_id`` is None): ``purpose`` is required, ``status``
    must be ``None`` or ``"pending"``, and the engine assigns a fresh
    ``eneed_<uuid>`` ID.

    On update (``need_id`` is set): the referenced need is updated.
    ``purpose`` is immutable on the update path; lists are merged
    (append-only) by the engine.

    ``new_index_N`` references: ``need_id`` (same-turn re-update),
    ``motivating_hypothesis_ids`` (refs to ``hypotheses_to_add``), and
    ``fulfilling_evidence_ids`` (refs to ``evidence_to_add``) all accept
    ``new_index_N`` placeholders that the engine resolves via
    ``_resolve_id_ref`` at apply time. Bare integers are coerced at
    schema-validation time, mirroring ``HypothesisEvidenceLinkToAdd``.
    """

    need_id: Optional[IdRef] = Field(
        default=None,
        description=(
            "Set to update an existing need; omit (or set None) to "
            "create a new one. Accepts a real ``eneed_xxxxxxxxxxxx`` "
            "ID, a ``new_index_N`` placeholder referencing a need "
            "created earlier in this same evidence_need_updates list, "
            "or a bare integer (coerced)."
        ),
    )
    purpose: Optional[NeedPurpose] = Field(
        default=None,
        description=(
            "Why this need exists: ``symptom_verification`` (motivated "
            "by the problem statement) or ``causal_verification`` "
            "(motivated by one or more hypotheses). REQUIRED on create "
            "(``need_id`` is None); OMIT on update — it is immutable on "
            "the update path, so resending it is unnecessary."
        ),
    )
    request_text: Optional[str] = Field(
        default=None,
        max_length=500,
        description=(
            "What data would fulfill this need. REQUIRED on create; "
            "OMIT on update unless revising the text (None leaves the "
            "existing text unchanged)."
        ),
    )
    rationale: Optional[str] = Field(
        default=None,
        max_length=500,
        description=(
            "Why this data would advance the investigation. REQUIRED on "
            "create; OMIT on update unless revising (None leaves the "
            "existing rationale unchanged)."
        ),
    )
    priority: Optional[NeedPriority] = Field(
        default=None,
        description=(
            "Surfacing-order hint for EVIDENCE-type suggestions. "
            "Defaults to MEDIUM on create; OMIT on update to preserve "
            "the existing priority (None leaves it unchanged — sending "
            "a value here would otherwise clobber the stored priority)."
        ),
    )
    motivating_hypothesis_ids: Optional[List[IdRef]] = Field(
        default_factory=list,
        description=(
            "Hypotheses that motivate this need. Each entry accepts a "
            "real ``hyp_xxxxxxxxxxxx`` ID, a ``new_index_N`` "
            "placeholder referencing an entry in ``hypotheses_to_add`` "
            "this turn, or a bare integer (coerced). Empty list means "
            "motivated by the problem statement (symptom needs)."
        ),
    )
    state: Optional[NeedState] = Field(
        default=None,
        description=(
            "Set when updating; omit for create (engine defaults to "
            "PENDING). FULFILLED requires non-empty "
            "``fulfilling_evidence_ids``; SUPERSEDED requires "
            "non-empty ``superseded_reason``."
        ),
    )
    fulfilling_evidence_ids: Optional[List[IdRef]] = Field(
        default_factory=list,
        description=(
            "Evidence rows that fulfill this need. Each entry accepts a "
            "real ``ev_xxxxxxxxxxxx`` ID, a ``new_index_N`` placeholder "
            "referencing an entry in ``evidence_to_add`` this turn, or "
            "a bare integer (coerced). Appended on update."
        ),
    )
    superseded_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description=("Required when ``state=SUPERSEDED``; must be None " "otherwise."),
    )
    obtainability: Optional[NeedObtainability] = Field(
        default=None,
        description=(
            "Declare whether the discriminating data this "
            "``causal_verification`` need requests is obtainable at all — the "
            "one judgment the engine cannot compute. OMIT (None) to leave it "
            "unchanged (default UNKNOWN = still-obtainable, keep-engaging). "
            "Set ``unobtainable`` ONLY when the data genuinely cannot be "
            "gathered (never collected, rotated away, no access, too costly) — "
            "it is durable and moves the case toward an honest "
            "'insufficient evidence' handoff. Ignored for "
            "``symptom_verification`` needs (out of scope)."
        ),
    )

    @model_validator(mode="after")
    def _validate_create_vs_update_semantics(self) -> "EvidenceNeedUpdate":
        """Cross-field invariants.

        Create path (``need_id is None``):
        - ``purpose``, ``request_text``, and ``rationale`` are required
          (they are Optional on the field for the update path, where
          they are omitted; on create they must be present).
        - ``status`` must be None or ``PENDING``.

        Both paths:
        - ``state=SUPERSEDED`` requires non-empty ``superseded_reason``;
          non-SUPERSEDED forbids ``superseded_reason``.
        - ``state=FULFILLED`` requires at least one
          ``fulfilling_evidence_id`` on this emission.
        """
        if self.need_id is None:
            missing = [
                name
                for name in ("purpose", "request_text", "rationale")
                if getattr(self, name) in (None, "")
            ]
            if missing:
                raise ValueError(
                    "create path (need_id=None) requires: "
                    f"{', '.join(missing)}. These are create-only on "
                    "the schema (Optional for the update path); supply "
                    "them when creating a new need."
                )
            if self.state not in (None, NeedState.PENDING):
                raise ValueError(
                    f"Cannot create a need with state={self.state.value!r}; "
                    "use state=None or 'pending' on create, and emit a "
                    "follow-up update to transition to other statuses."
                )

        if self.state == NeedState.SUPERSEDED:
            if not (self.superseded_reason and self.superseded_reason.strip()):
                raise ValueError(
                    "state=SUPERSEDED requires a non-empty superseded_reason"
                )
        else:
            if self.superseded_reason is not None:
                raise ValueError(
                    "superseded_reason must be None unless state=SUPERSEDED"
                )

        if self.state == NeedState.FULFILLED and not self.fulfilling_evidence_ids:
            raise ValueError(
                "state=FULFILLED requires at least one fulfilling_evidence_id "
                "in the same emission"
            )

        return self


class JournalEntryOutput(BaseModel):
    """A journal entry produced by the LLM for the investigation journal."""

    entry_type: Literal[
        "finding", "decision", "user_context", "ruled_out", "blocker", "milestone"
    ] = Field(description="Type of journal entry")
    content: str = Field(
        description="The distilled insight (max 200 chars)",
    )

    @field_validator("content")
    @classmethod
    def truncate_content(cls, v: str) -> str:
        """Truncate instead of rejecting — LLMs often exceed the 200 char guideline."""
        if len(v) > 200:
            return v[:197] + "..."
        return v

    # IdRef: step 6 resolves ``new_index_N`` through the turn's slots.
    evidence_id: Optional[IdRef] = Field(
        default=None,
        description=(
            "Evidence ID this entry relates to, if any: an existing ev_ id, "
            "or new_index_N for evidence added this turn"
        ),
    )
    hypothesis_id: Optional[IdRef] = Field(
        default=None,
        description=(
            "Hypothesis ID this entry relates to, if any: an existing hyp_ id, "
            "or new_index_N for a hypothesis added this turn"
        ),
    )


class WorkingConclusionUpdate(NullTolerantModel):
    """Current working theory of the case.

    All fields are optional to allow empty working_conclusion during early INQUIRY phase
    when the agent doesn't yet have enough information to form a theory.
    """

    summary: Optional[str] = None
    likelihood: Optional[float] = Field(None, ge=0.0, le=1.0)
    next_steps: Optional[List[str]] = Field(default_factory=list)
    blockers: Optional[List[str]] = Field(default_factory=list)

    # UPDATE-shaped (fm#1502): absence means "keep". Before this, an
    # out-of-range value here had no list index to prune and cost the turn
    # every one of its state_updates.
    @field_validator("likelihood", mode="before")
    @classmethod
    def _drop_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _drop_update_confidence(cls, v, info)


class BlockerType(str, Enum):
    """Type of blocker preventing investigation progress."""

    DATA_CORRUPTED = "data_corrupted"
    DATA_MISSING = "data_missing"
    DATA_INCOMPLETE = "data_incomplete"
    DATA_ACCESS_DENIED = "data_access_denied"
    TOOL_UNAVAILABLE = "tool_unavailable"
    EXTERNAL_DEPENDENCY = "external_dependency"


class EvidenceQualityIssue(BaseModel):
    """
    Quality issue with evidence that may block or limit investigation.

    Reference: Prompt Engineering Guide Section 14 (lines 3352-3376)
    """

    evidence_id: str = Field(description="Evidence ID with quality issue")
    issue_type: str = Field(
        description="corrupted | incomplete | missing_metadata | ambiguous | etc."
    )
    severity: Literal["blocking", "limiting", "minor"] = Field(
        description="blocking=cannot proceed, limiting=reduced confidence, minor=note only"
    )
    description: str = Field(description="What's wrong with this evidence")
    workaround: Optional[str] = Field(
        None, description="How to work around this issue if possible"
    )


class MissingCriticalData(NullTolerantModel):
    """
    Proactive detection of critical data blockers.
    Flags data quality issues to the agent via system feedback so it can
    communicate limitations and suggest alternatives in its response.

    Reference: Prompt Engineering Guide Section 14 (lines 3316-3351)
    """

    blocker_type: BlockerType = Field(description="Type of data blocker")
    description: str = Field(description="Specific description of what's missing/wrong")
    what_was_expected: str = Field(description="What data was expected")
    what_was_found: str = Field(description="What was actually found")
    impact: str = Field(description="How this blocks investigation progress")
    suggested_alternatives: Optional[List[str]] = Field(
        default_factory=list,
        description="Alternative data sources or approaches user could try",
    )


class ProposedTransition(NullTolerantModel):
    """
    Agent signals a state transition. Engine handles everything else.

    Terminal transitions (→ RESOLVED or → CLOSED) require user confirmation;
    this signal sets pending_transition. Engine derives closure_reason from
    case state programmatically — the LLM does not author it. The engine
    builds the confirmation prompt summary from existing helpers.
    """

    to_state: str = Field(description="Target state: 'resolved' or 'closed'")
    evidence_ids: Optional[List[str]] = Field(
        default_factory=list,
        description="Evidence IDs supporting this transition proposal",
    )

    @field_validator("to_state", mode="before")
    @classmethod
    def _normalize_to_state(cls, v):
        # LLMs are inconsistent with case ('RESOLVED' vs 'resolved'). The engine
        # compares to_state against the lowercase CaseState values, so a raw
        # 'RESOLVED' is spuriously rejected as 'not a valid edge'. Normalize at
        # parse time so the edge check is case-tolerant.
        return v.strip().lower() if isinstance(v, str) else v


class RootCauseConclusionUpdate(NullTolerantModel):
    """Final root cause conclusion."""

    root_cause: str
    mechanism: str
    evidence_ids: List[str] = Field(default_factory=list)
    likelihood: float = Field(default=0.7, ge=0.0, le=1.0)
    names_root_node_id: Optional[IdRef] = Field(
        default=None,
        description=(
            "The cn_... id of the cause's root node in <causal_graph> (the node "
            "you rooted the hypothesis on), or a 'new_index_N' placeholder if "
            "that root is a node you are emitting this same turn in "
            "causal_nodes_to_add. Lets the engine attribute this conclusion to "
            "that cause exactly (INV-35). Omit only if the cause is not yet a "
            "node in the graph."
        ),
    )

    # ADD-shaped (fm#1502), not UPDATE: absence here means the 0.7 DEFAULT,
    # which feeds ``ConfidenceLevel.from_score`` — dropping the field would
    # write that default, the clamp the ruling rejects. So repair, or null
    # ``root_cause_conclusion`` alone.
    @field_validator("likelihood", mode="before")
    @classmethod
    def _repair_likelihood(cls, v: Any, info: ValidationInfo) -> Any:
        return _repair_add_confidence(cls, v, info)


class SolutionToAdd(NullTolerantModel):
    """Proposed solution."""

    description: str
    solution_type: SolutionType
    estimated_impact: str
    risks: str
    commands: Optional[List[str]] = Field(
        default_factory=list,
        description="Specific commands for the user to execute",
    )
    # Optional causal-graph linkage (§7.4). Populated when the fix targets a
    # specific rung — e.g. a candidate intervention surfaced for a confirmed,
    # runbook-seeded cause. Both are optional and honor-or-reject at apply (an
    # unrecognized quadrant / unknown node_ref is dropped, never an error), so a
    # BEST_EFFORT provider that omits them is unaffected.
    quadrant: Optional[str] = Field(
        default=None,
        description=(
            "Intervention quadrant when this fix targets a causal rung (§7.4): "
            "'remediation' (permanent fix at the root cause) / 'defensive_fix' "
            "(permanent fix at an intermediate) / 'mitigation' (temporary "
            "interception) / 'loop_break'. Omit when it does not apply."
        ),
    )
    node_ref: Optional[IdRef] = Field(
        default=None,
        description=(
            "The cn_... id of the causal node this fix changes (the root cause "
            "for a fix of the root; the intermediate state a renewal or restart "
            "intercepts), or 'new_index_N' for a node emitted this turn in "
            "causal_nodes_to_add. Only a fix of the root cause can confirm it. "
            "Omitted, the fix acts on the cause identified when the user runs it."
        ),
    )


# =============================================================================
# Template Schemas
# =============================================================================


class SuggestedFollowUp(NullTolerantModel):
    """A follow-up suggestion for the user, classified by intended user action."""

    label: str = Field(
        description=(
            "The user's next move, phrased in the user's own voice (3-8 words) "
            "— what they would say or do next, e.g. 'Search KB for incidents', "
            "'Share what I'm seeing'. This is the only text shown to the user. "
            "Never phrase it as a question you ask the user (that belongs in "
            "agent_response); a question the user asks you is fine."
        )
    )
    action_type: Literal["DECIDE", "RUN", "EVIDENCE", "FREE_SPEECH"] = Field(
        # FREE_SPEECH is the safe default: a suggestion wrongly treated as
        # clickable submits a broken message in the user's name; one wrongly
        # treated as informational merely makes the user type. An omitted
        # action_type therefore degrades to non-clickable.
        default="FREE_SPEECH",
        description=(
            "DECIDE = you expect the user's decision/answer and pre-compose "
            "it as payload; a click sends it as their message. "
            "RUN = you composed an exact command; a click copies it for the "
            "user to run externally. "
            "EVIDENCE = GET data from the user's environment "
            "(informational). "
            "FREE_SPEECH = GET the user's own words (informational). "
            "If the user would have to supply content — data or words — the "
            "type is never DECIDE or RUN. When unsure, use FREE_SPEECH."
        ),
    )
    payload: Optional[str] = Field(
        default=None,
        description=(
            "DECIDE/RUN only. DECIDE: the exact message a click sends — "
            "verbatim, the user's complete message; never a placeholder or "
            "preamble the user would need to edit, and never a question only "
            "the user can answer. RUN: the exact command a click copies "
            "(<placeholders> allowed — the user edits them externally). "
            "Required for DECIDE and RUN; omit for EVIDENCE and FREE_SPEECH "
            "— those carry everything in label + body/hints."
        ),
    )
    body: Optional[str] = Field(
        default=None,
        description="Reasoning text shown on card (why the user should take this action)",
    )

    # Shell command prefixes — encoding safety net: a DECIDE whose payload is
    # actually a shell command would SUBMIT the command as a chat message on
    # click; coerce it to RUN so the click copies instead.
    _COMMAND_PREFIXES: ClassVar[tuple] = (
        "kubectl",
        "redis-cli",
        "docker",
        "curl",
        "wget",
        "ssh",
        "scp",
        "rsync",
        "grep",
        "awk",
        "sed",
        "cat",
        "tail",
        "head",
        "journalctl",
        "systemctl",
        "service",
        "sudo",
        "apt",
        "yum",
        "dnf",
        "pip",
        "npm",
        "yarn",
        "helm",
        "terraform",
        "aws",
        "gcloud",
        "az",
        "psql",
        "mysql",
        "mongo",
        "etcdctl",
        "crictl",
        "ctr",
        "nslookup",
        "dig",
        "ping",
        "traceroute",
        "netstat",
        "ss",
        "iptables",
        "top",
        "htop",
        "free",
        "df",
        "du",
        "lsof",
        "strace",
        "tcpdump",
    )

    # Outcome-data safety net — the opposite (and more user-harmful) miscast to
    # the command→RUN one: a DECIDE payload that hands the agent results/output
    # the user has NOT actually submitted. On click it submits a false "here are
    # my results" claim in the user's name and wastes the turn. That outcome data
    # is content only the user can supply, so the suggestion is EVIDENCE. The
    # prompt already forbids this shape (_FOLLOW_UP_SUGGESTIONS_BLOCK, "I ran it
    # — here's the result" BAD case); this makes the prohibition deterministic.
    #
    # PRECISION IS THE WHOLE GAME HERE. Two valid DECIDE shapes must NOT be
    # caught, or the net does more harm than the bug:
    #   1. Steers the agent can act on from case evidence:
    #      "Let's review the error logs", "Let's verify the results".
    #   2. Compliance acknowledgements that advance a gate:
    #      "I've applied the fix" (the user reporting they did the mitigation).
    # So coercion requires the payload to actually be a HANDOFF of outcome data:
    #   (A) the user presents results inline — "here are the logs",
    #       "attached are the results"; OR
    #   (B) the user CLAIMS a completed action AND asks the agent to inspect the
    #       outcome — "I re-ran it, check the output". A completed-action claim
    #       on its own (no inspect request) stays a DECIDE (case 2 above); an
    #       inspect verb on its own stays a DECIDE (case 1 above).
    # Sub-patterns are clause-bounded ([^.?!\n]) so a result noun in a later
    # sentence can't bind to a presenter in an earlier one.

    # (A) "here's / here are / attached / sharing … results/output/logs"
    _RESULTS_PRESENTED_RE: ClassVar = re.compile(
        r"(?:here'?s|here\s+is|here\s+are|attached\s+(?:is|are)|"
        r"i'?ve\s+attached|i\s+attached|i'?m\s+sharing|sharing|i\s+pasted)"
        r"[^.?!\n]{0,30}?"
        r"\b(?:results?|output|logs?|stdout|stderr|tracebacks?|stack\s?traces?)\b",
        re.IGNORECASE,
    )
    # (B1) first-person CLAIM of a completed action (not an inspect/observe verb)
    _USER_DID_ACTION_RE: ClassVar = re.compile(
        r"\bi(?:'ve| have| just| already)?\s+"
        r"(?:applied|ran|re-?ran|executed|deployed|redeployed|restarted|"
        r"rolled\s+back|updated|patched|implemented|completed|finished|"
        r"made\s+the\s+change)\b",
        re.IGNORECASE,
    )
    # (B2) an imperative asking the agent to inspect the outcome
    _INSPECT_REQUEST_RE: ClassVar = re.compile(
        r"\b(?:check|checking|review|reviewing|see|look\s+at|verify|examine|"
        r"inspect|tell\s+me\s+about)\b",
        re.IGNORECASE,
    )

    @model_validator(mode="after")
    def _coerce_command_payload_to_run(self) -> "SuggestedFollowUp":
        """Encoding safety net: a DECIDE payload that is actually a shell
        command would be SUBMITTED as a chat message on click. When the
        payload's first word is a known CLI tool, coerce the type to RUN so
        the click copies the command instead."""
        if self.action_type == "DECIDE" and self.payload:
            words = self.payload.split()
            if words and words[0] in self._COMMAND_PREFIXES:
                self.action_type = "RUN"
        return self

    @model_validator(mode="after")
    def _coerce_result_inspection_payload_to_evidence(self) -> "SuggestedFollowUp":
        """Encoding safety net (EVIDENCE miscast): a DECIDE payload that hands
        the agent results/output the user has NOT actually submitted would, on
        click, send a false "here are my results" message in the user's name.
        That outcome data is content only the user can supply, so the suggestion
        is EVIDENCE, not DECIDE. Coerce the type and drop the payload
        (``_enforce_payload_scope`` would otherwise require it). Mirror of
        ``_coerce_command_payload_to_run`` for the opposite, more user-harmful
        miscast direction.

        Coerce only on an actual data HANDOFF (see the regex block above):
        results presented inline, OR a completed-action claim paired with an
        inspect request. A bare steer ("Let's review the logs") and a bare
        compliance claim ("I've applied the fix") are left as DECIDE.

        Runs only on DECIDE (a command already coerced to RUN above is left
        alone — copying a command is a legitimate request for the user to run
        it and report back separately)."""
        if self.action_type == "DECIDE" and self.payload:
            payload = self.payload
            is_handoff = self._RESULTS_PRESENTED_RE.search(payload) or (
                self._USER_DID_ACTION_RE.search(payload)
                and self._INSPECT_REQUEST_RE.search(payload)
            )
            if is_handoff:
                self.action_type = "EVIDENCE"
                self.payload = None
        return self

    @model_validator(mode="after")
    def _enforce_payload_scope(self) -> "SuggestedFollowUp":
        """``payload`` is meaningful only for the clickable types (DECIDE —
        the message a click sends; RUN — the command a click copies).
        Require it there; drop it for EVIDENCE and FREE_SPEECH so a stray
        agent-voiced question/description the LLM put in ``payload`` never
        lingers on a field the user never sees."""
        if self.action_type in ("DECIDE", "RUN"):
            if not self.payload:
                raise ValueError(
                    f"{self.action_type} suggestion requires payload "
                    "(the text a click sends or copies)"
                )
        else:
            self.payload = None
        return self

    # FREE_SPEECH fields
    hints: Optional[List[str]] = Field(
        default=None,
        description=(
            "FREE_SPEECH only: 2-5 short tags (1-3 words) naming aspects of the "
            "PROBLEM the user should cover (e.g. 'symptoms', 'timeline', "
            "'affected services'). NOT your own intent categories, mode labels, "
            "or yes/no options."
        ),
    )

    # EVIDENCE-suggestion-to-need linkage (Phase 6: engine resolves
    # ``new_index_N`` here against ``metadata["evidence_needs_updated"]``
    # before flattening to the API response dict).
    evidence_need_id: Optional[IdRef] = Field(
        default=None,
        description=(
            "For action_type=EVIDENCE only: the persistent EvidenceNeed "
            "this suggestion derives from. Accepts a real "
            "``eneed_xxxxxxxxxxxx`` ID, a ``new_index_N`` placeholder "
            "referencing an entry in this turn's "
            "``evidence_need_updates`` list, or a bare integer "
            "(coerced). Used by the frontend for visual linkage."
        ),
    )

    @model_validator(mode="after")
    def _validate_evidence_need_id_only_with_evidence_action(
        self,
    ) -> "SuggestedFollowUp":
        """``evidence_need_id`` only makes sense for EVIDENCE-type
        suggestions; reject the combination on other action types."""
        if self.evidence_need_id is not None and self.action_type != "EVIDENCE":
            raise ValueError(
                f"evidence_need_id only permitted with action_type=EVIDENCE "
                f"(got action_type={self.action_type!r})"
            )
        return self

    # NOTE: there is no ``intent`` field on this LLM-facing model. Intent
    # metadata (QueryIntent routing) is owned by the engine, not the LLM —
    # it is attached deterministically by the response builder via
    # ``engine_owned_affordances`` when a state-machine gate is pending
    # (Gate 1, or an open offer on the case). The engine→API
    # serialization adds ``intent`` to ``SuggestedActionResponse`` at the
    # boundary; the LLM never sees it. Any LLM that tries to emit an
    # ``intent`` field will have it surfaced by ``_log_dropped_fields`` as
    # a top-level dropped key.


class ChatDataBlock(NullTolerantModel):
    """A block of system output inside the user's current message, named by its
    first and last line (#1930).

    Lines, not a copy of the block: the engine finds both lines in the user's
    own message and takes everything between them, so what it offers back is
    what the user wrote, never the model's copy of it.
    """

    # Uncapped: the model copies the line EXACTLY, and a long log line (a JSON
    # record, a stack-trace header) is exactly what users paste. A cap would
    # prune the block and silently drop the offer.
    first_line: str = Field(
        description=(
            "The block's first line, copied exactly as it appears in the "
            "user's message."
        ),
    )
    last_line: str = Field(
        description=(
            "The block's last line, copied exactly as it appears in the "
            "user's message (the same as first_line for a one-line block)."
        ),
    )


class StateReport(NullTolerantModel):
    """The user's message reports the state of their system and submits no data
    showing it (#1930): "it's stable", "it's working now", "the error is gone".

    What they say is their claim. FaultMaven asks them for the output that would
    show it, for verification and for the record; this names that output.
    """

    request: str = Field(
        description=(
            "The output that would show the state the user reports, in one short "
            "phrase: name the check or command, e.g. 'the output of kubectl get "
            "pods -n payments after the restart'."
        ),
    )

    @field_validator("request", mode="before")
    @classmethod
    def _cap_request(cls, v: Any) -> Any:
        # Shown to the user on a card. Cut rather than refused: a refusal fails
        # the response it rides on for a cosmetic overrun.
        if isinstance(v, str) and len(v) > 300:
            return v[:299] + "…"
        return v


class StateDrop(str, Enum):
    """What the structured-output ladder lost of a response's
    ``state_updates`` (#2811): all of it, or some of it."""

    WHOLE = "whole"
    PARTIAL = "partial"


#: More than a turn's searches show: a bound for providers that enforce one.
MAX_KB_SECTIONS_USED = 20
KbSectionId = Annotated[str, Field(pattern=r"^kb[0-9]{1,3}$")]
_KB_SECTION_ID_RE = re.compile(r"\bkb[0-9]{1,3}\b")


class BaseInteractionResponse(BaseModel):
    """Base class for all agent responses."""

    agent_response: str = Field(description="Natural language response to the user.")
    suggested_follow_ups: Optional[List[SuggestedFollowUp]] = Field(
        default=None,
        description="2-4 contextual follow-up actions the user can take. Each should be specific to the current investigation state.",
    )
    kb_sections_used: Optional[List[KbSectionId]] = Field(
        default=None,
        max_length=MAX_KB_SECTIONS_USED,
        description=(
            "The ids (kb1, kb2) of the runbook sections found on this turn that "
            "agent_response draws on. Leave empty when it draws on none, or none "
            "was found. An id goes here only, never in agent_response."
        ),
    )

    # Set by ``MilestoneEngine`` when it wrote ``agent_response`` itself because
    # the model gave no usable one (#1442). Private, so it is part of neither
    # the JSON schema the model is asked to fill nor anything it can set: only
    # the engine's synthesis step, which holds the provider's stop reason,
    # decides it. Read through ``milestone_engine.is_agent_response_synthesized``.
    _agent_response_synthesized: bool = PrivateAttr(default=False)

    # The out-of-range confidences validation repaired, dropped or pruned on the
    # way to this instance (fm#1502), as ``confidence_repair.ConfidenceRepair``
    # records. Written only by ``MilestoneEngine._validate_with_degradation``,
    # which is the one place that knows which validation attempt succeeded;
    # read by the apply step onto the turn's ``validation_repairs``.
    _confidence_repairs: list = PrivateAttr(default_factory=list)

    # The ``state_updates`` the ladder lost on the way to this instance
    # (#2811). Written only by ``_validate_with_degradation``; read through
    # ``milestone_engine.response_synthesis.state_drop_of``.
    _state_drop: Optional[StateDrop] = PrivateAttr(default=None)

    @field_validator("kb_sections_used", mode="before")
    @classmethod
    def keep_section_ids(cls, v: Any) -> Any:
        """Only well-formed ids, so a bad one never fails the reply. Which of
        them were in front of it is the engine's check."""
        items = [v] if isinstance(v, str) else v if isinstance(v, list) else []
        named = (
            section_id
            for item in items
            if isinstance(item, str)
            for section_id in _KB_SECTION_ID_RE.findall(item)
        )
        return list(dict.fromkeys(named))[:MAX_KB_SECTIONS_USED] or None

    @field_validator("suggested_follow_ups", mode="before")
    @classmethod
    def coerce_follow_ups_from_string(cls, v: Any) -> Any:
        if isinstance(v, str):
            import json as _json

            try:
                v = _json.loads(v)
            except (ValueError, TypeError):
                return None
        return v


class OpenCaseResponse(BaseInteractionResponse):
    """A response on a case that still takes data: every schema but the
    terminal one. Carries the blocks of system output the user typed into the
    message (#1930); a resolved or closed case takes no new data, so its
    schema has no such field."""

    # No ``max_length``: a sixth block on a provider that does not enforce
    # ``maxItems`` would fail the whole response, which nothing can prune. The
    # engine locates the first ``MAX_CHAT_DATA_ANCHORS`` (50) and offers at most
    # ``MAX_CHAT_DATA_BLOCKS`` of them, after dropping the user's own prose
    # (#2718).
    chat_data_blocks: Optional[List[ChatDataBlock]] = Field(
        default=None,
        description=(
            "Output a system produced (command output, log lines, a config "
            "excerpt, an error a program printed) that the user typed or "
            "pasted into their CURRENT message, one entry per block. Never the "
            "user's own sentences. Leave empty when the message has none."
        ),
    )
    system_state_report: Optional[StateReport] = Field(
        default=None,
        description=(
            "Set when the user's CURRENT message tells you the state of their "
            "system (it's stable, it's working now, the error is gone, the fix "
            "worked, it's still failing) and they submitted no data showing it. "
            "Leave empty otherwise."
        ),
    )


class InquiryResponse(OpenCaseResponse):
    """Response schema for INQUIRY state."""

    class InquiryStateUpdate(NullTolerantModel):
        # Pydantic policy: extra='ignore' (the v2 default) is deliberate.
        # The INV-07 invariant ("no Evidence creation during INQUIRY") is
        # enforced by field absence + the absence of an evidence-creation
        # branch in _apply_inquiry_updates — NOT by rejecting unknown
        # fields. Switching to extra='forbid' was considered and rejected:
        # it would convert benign LLM drift into user-facing turn
        # failures with no improvement to the invariant. See
        # investigation-lifecycle-logic.md §1.3.1 (INV-07 drift note).
        # If LLM drift becomes a concern, add a passive observability
        # signal at the structured-output parse step instead of
        # tightening the schema.
        problem_confirmation: Optional[ProblemConfirmation] = None
        proposed_problem_statement: Optional[str] = Field(
            default=None,
            description=(
                "The problem being investigated, in ONE sentence: symptom, "
                "scope, and temporal state (ongoing or historical). Set it "
                "only when you are proposing that problem to the user for "
                "confirmation — it is what they are asked to confirm, and on "
                "confirmation it becomes the case description and the frame "
                "for the whole investigation. Never a diagnostic procedure, a "
                "next step, or a remedy; those are not problems. Leave unset "
                "while still clarifying what is wrong."
            ),
        )
        preliminary_urgency: Optional[PreliminaryUrgency] = None
        user_confirmed_investigation: bool = Field(
            default=False,
            description=(
                "Set to True ONLY when the user EXPLICITLY directs you to proceed "
                "with the proposed problem statement. Confirming the statement sets "
                "the investigation's direction, so it requires an explicit go-ahead — "
                "an affirmative directive such as 'Yes', 'Correct', 'That's right', "
                "'Let's investigate', 'go ahead', or 'look into this'. "
                "Set False when: the same turn you first present the problem statement "
                "(the user must see it before confirming); the user disagrees or "
                "corrects the statement; the user asks a diagnostic or follow-up "
                "question or provides more data WITHOUT directing you to proceed "
                "(answer it and stay in INQUIRY — engagement is not confirmation); "
                "or the message is unrelated. This is an honest reading of the "
                "user's intent: the engine commits the confirmation only on the "
                "Yes click or when the user's whole reply is one bare consent "
                "word ('yes', 'ok', 'correct'). On any longer confirmation set it "
                "honestly anyway, but do not narrate or act as if the "
                "investigation has started — the statement stays awaiting "
                "confirmation."
            ),
        )
        proposed_transition: Optional[ProposedTransition] = Field(
            None,
            description=(
                "Propose INQUIRY → CLOSED for user confirmation when the user asks "
                "to close/cancel without investigating. Use to_state='closed'. "
                "The transition is NOT executed until the user explicitly confirms."
            ),
        )

        # Post-010 (strict evidence model): evidence_to_add is intentionally
        # absent from INQUIRY. Evidence presupposes a confirmed claim; during
        # INQUIRY the claim is still being formed. Uploaded files persist in
        # the ``uploaded_files`` table; the LLM evaluates them and creates
        # evidence rows via ``evidence_to_add`` once the case transitions to
        # INVESTIGATING. See
        # docs/architecture/investigation-engine/evidence-driven-investigation-framework.md
        # §5 for the canonical rule.

    state_updates: InquiryStateUpdate


class TerminalResponse(BaseInteractionResponse):
    """Response schema for RESOLVED/CLOSED state."""

    class TerminalStateUpdate(NullTolerantModel):
        final_summary_update: Optional[str] = None
        documentation_links: Optional[List[str]] = Field(default_factory=list)

    state_updates: TerminalStateUpdate

    # Override the inherited "2-4 contextual follow-up actions" description:
    # on providers that receive the schema in prompt text, that description
    # would instruct the LLM to emit follow-ups on a turn whose template says
    # to leave them empty (the engine attaches the terminal affordances and
    # APPENDS to whatever the LLM emitted — duplicates, not replacement).
    suggested_follow_ups: Optional[List[SuggestedFollowUp]] = Field(
        default=None,
        description=(
            "Leave empty. Terminal affordances (regenerate summary, generate "
            "runbook) are attached by the engine deterministically."
        ),
    )


# =============================================================================
# Investigation Schemas (Dynamic Views)
# =============================================================================


class CheckReading(NullTolerantModel):
    """What one check can show, settled before the reply is written (#3597)."""

    check: str = Field(description="The check, and what it talks to.")
    healthy_result: str = Field(
        description=(
            "What a target with no fault would return to this same check, given "
            "what that target speaks and needs. Example: an API that wants a token "
            "answers 401 to an anonymous request, healthy or not."
        )
    )
    result: Optional[str] = Field(
        default=None,
        description=(
            "What came back, and how it differs from the same check run earlier. "
            "Null for a check the reply asks for."
        ),
    )
    shows: str = Field(
        description=(
            "What the result shows, or would show. A result that a target with no "
            "fault gives too shows no fault; what changed since an earlier run is "
            "the effect to explain."
        )
    )


# Every ``InvestigationResponse_*`` names this LAST among its bases: pydantic
# collects fields from the last base first, so ``check_readings`` is the first
# property a provider is sent, ahead of ``agent_response`` (#3597). A model
# writes in that order, so it reads its checks before it writes the reply.
class ChecksReadFirst(BaseModel):
    """The model's working on this turn's checks: excluded from every dump, so
    neither stored on the case nor returned by the API."""

    check_readings: Optional[List[CheckReading]] = Field(
        default=None,
        exclude=True,
        description=(
            "Written FIRST, before agent_response: one entry for each check whose "
            "output is new this turn (a probe, a request, the user's own operation "
            "run again), and one for each check the reply will ask for. The reply "
            "and every evidence link follow from these. Null when there is neither."
        ),
    )


class InvestigationResponse_Diagnosis(OpenCaseResponse, ChecksReadFirst):
    """Schema for DIAGNOSIS stage — covers symptom verification, hypothesis work, and solution proposal."""

    class DiagnosisStateUpdate(NullTolerantModel):
        milestones: Optional[MilestoneUpdates] = None
        verification_updates: Optional[ProblemVerificationUpdate] = None
        evidence_to_add: Optional[List[EvidenceToAdd]] = Field(default_factory=list)
        hypotheses_to_add: Optional[List[HypothesisToAdd]] = Field(default_factory=list)
        hypotheses_to_update: Optional[List[HypothesisUpdate]] = Field(
            default_factory=list,
            description=(
                "Updates to EXISTING hypotheses. Each entry names its target in "
                "hypothesis_id."
            ),
        )
        hypothesis_evidence_links: Optional[List[HypothesisEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        causal_nodes_to_add: Optional[List[CausalNodeToAdd]] = Field(
            default_factory=list
        )
        causal_edges_to_add: Optional[List[CausalEdgeToAdd]] = Field(
            default_factory=list
        )
        node_evidence_links: Optional[List[NodeEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        deductive_validations: Optional[List[DeductiveValidationToAdd]] = Field(
            default_factory=list,
            description=(
                "RARE: validate an UNOBSERVABLE root cause by proof-by-exclusion "
                "(§7.1.1) — only when every sibling in a differential you certify "
                "COMPLETE is already refuted. Prefer empirical validation via "
                "``node_evidence_links`` whenever the cause is observable. See the "
                "``DeductiveValidationToAdd`` schema for the guards the engine enforces."
            ),
        )
        evidence_need_updates: Optional[List[EvidenceNeedUpdate]] = Field(
            default_factory=list,
            description=(
                "Demand-side updates: create / update evidence needs. "
                "See docs/architecture/investigation-engine/evidence-needs-design.md."
            ),
        )
        solutions_to_add: Optional[List[SolutionToAdd]] = Field(default_factory=list)
        working_conclusion: Optional[WorkingConclusionUpdate] = None
        root_cause_conclusion: Optional[RootCauseConclusionUpdate] = None
        journal_entries: Optional[List[JournalEntryOutput]] = Field(
            default_factory=list,
            description="Key findings or decisions to record in the investigation journal. "
            "Only include entries for significant insights — not every turn needs one.",
        )
        missing_critical_data: Optional[MissingCriticalData] = Field(
            None,
            description="Proactive blocker detection. Flags data quality issues via system feedback.",
        )
        evidence_quality_issues: Optional[List[EvidenceQualityIssue]] = Field(
            default_factory=list,
            description="Quality issues with evidence that may limit investigation.",
        )
        proposed_transition: Optional[ProposedTransition] = Field(
            None,
            description=(
                "Propose a terminal transition (RESOLVED/CLOSED) for user confirmation. "
                "The transition is NOT executed until the user explicitly confirms."
            ),
        )
        outcome: Optional[TurnOutcome] = Field(
            default=TurnOutcome.CONVERSATION,
            description="Classification of this turn's outcome. Server recomputes from actual state changes; omit if unsure.",
        )

    evidence_trail: Optional[EvidenceTrail] = Field(
        None,
        description="REQUIRED when completing milestones, otherwise optional. The evidence behind each state change, given BEFORE state_updates.",
    )
    state_updates: DiagnosisStateUpdate


class InvestigationResponse_Mitigation(OpenCaseResponse, ChecksReadFirst):
    """Schema for MITIGATION stage — applying and verifying temporary fix."""

    class MitigationStateUpdate(NullTolerantModel):
        milestones: Optional[MilestoneUpdates] = None
        evidence_to_add: Optional[List[EvidenceToAdd]] = Field(default_factory=list)
        evidence_need_updates: Optional[List[EvidenceNeedUpdate]] = Field(
            default_factory=list,
            description=(
                "Demand-side updates: typically used to mark FULFILLED "
                "symptom needs with absence-evidence fulfillments "
                "(SYMPTOM_ABSENCE_EVIDENCE) in MITIGATION."
            ),
        )
        solutions_to_add: Optional[List[SolutionToAdd]] = Field(default_factory=list)
        solution_feedback: Optional[str] = None
        working_conclusion: Optional[WorkingConclusionUpdate] = None
        journal_entries: Optional[List[JournalEntryOutput]] = Field(
            default_factory=list,
            description="Key findings or decisions to record in the investigation journal. "
            "Only include entries for significant insights — not every turn needs one.",
        )
        missing_critical_data: Optional[MissingCriticalData] = Field(
            None,
            description="Proactive blocker detection. Flags data quality issues via system feedback.",
        )
        evidence_quality_issues: Optional[List[EvidenceQualityIssue]] = Field(
            default_factory=list,
            description="Quality issues with evidence that may limit investigation.",
        )
        proposed_transition: Optional[ProposedTransition] = Field(
            None,
            description=(
                "Propose a terminal transition (RESOLVED/CLOSED) for user confirmation. "
                "The transition is NOT executed until the user explicitly confirms."
            ),
        )
        outcome: Optional[TurnOutcome] = Field(
            default=TurnOutcome.CONVERSATION,
            description="Classification of this turn's outcome. Server recomputes from actual state changes; omit if unsure.",
        )

    evidence_trail: Optional[EvidenceTrail] = Field(
        None,
        description="REQUIRED when completing milestones, otherwise optional. The evidence behind each state change, given BEFORE state_updates.",
    )
    state_updates: MitigationStateUpdate


class InvestigationResponse_Treatment(OpenCaseResponse, ChecksReadFirst):
    """Schema for TREATMENT stage — verifying fix, extended diagnosis if fix fails."""

    class TreatmentStateUpdate(NullTolerantModel):
        milestones: Optional[MilestoneUpdates] = None
        verification_updates: Optional[ProblemVerificationUpdate] = None
        evidence_to_add: Optional[List[EvidenceToAdd]] = Field(default_factory=list)
        hypotheses_to_add: Optional[List[HypothesisToAdd]] = Field(default_factory=list)
        hypotheses_to_update: Optional[List[HypothesisUpdate]] = Field(
            default_factory=list,
            description=(
                "Updates to EXISTING hypotheses. Each entry names its target in "
                "hypothesis_id."
            ),
        )
        hypothesis_evidence_links: Optional[List[HypothesisEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        causal_nodes_to_add: Optional[List[CausalNodeToAdd]] = Field(
            default_factory=list
        )
        causal_edges_to_add: Optional[List[CausalEdgeToAdd]] = Field(
            default_factory=list
        )
        node_evidence_links: Optional[List[NodeEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        evidence_need_updates: Optional[List[EvidenceNeedUpdate]] = Field(
            default_factory=list,
            description=(
                "Demand-side updates: typically used to re-check FULFILLED "
                "needs with absence-evidence fulfillments "
                "(CAUSAL_ABSENCE_EVIDENCE + SYMPTOM_ABSENCE_EVIDENCE)."
            ),
        )
        solutions_to_add: Optional[List[SolutionToAdd]] = Field(default_factory=list)
        solution_feedback: Optional[str] = None
        working_conclusion: Optional[WorkingConclusionUpdate] = None
        root_cause_conclusion: Optional[RootCauseConclusionUpdate] = None
        journal_entries: Optional[List[JournalEntryOutput]] = Field(
            default_factory=list,
            description="Key findings or decisions to record in the investigation journal. "
            "Only include entries for significant insights — not every turn needs one.",
        )
        proposed_transition: Optional[ProposedTransition] = Field(
            None,
            description=(
                "Propose a terminal transition (RESOLVED/CLOSED) for user confirmation. "
                "The transition is NOT executed until the user explicitly confirms."
            ),
        )
        outcome: Optional[TurnOutcome] = Field(
            default=TurnOutcome.CONVERSATION,
            description="Classification of this turn's outcome. Server recomputes from actual state changes; omit if unsure.",
        )

    evidence_trail: Optional[EvidenceTrail] = Field(
        None,
        description="REQUIRED when completing milestones, otherwise optional. The evidence behind each state change, given BEFORE state_updates.",
    )
    state_updates: TreatmentStateUpdate


class InvestigationResponse_General(OpenCaseResponse, ChecksReadFirst):
    """Fallback 'Full' schema if stage is ambiguous or degraded."""

    class GeneralStateUpdate(NullTolerantModel):
        milestones: Optional[MilestoneUpdates] = None
        verification_updates: Optional[ProblemVerificationUpdate] = None
        evidence_to_add: Optional[List[EvidenceToAdd]] = Field(default_factory=list)
        hypotheses_to_add: Optional[List[HypothesisToAdd]] = Field(default_factory=list)
        hypotheses_to_update: Optional[List[HypothesisUpdate]] = Field(
            default_factory=list,
            description=(
                "Updates to EXISTING hypotheses. Each entry names its target in "
                "hypothesis_id."
            ),
        )
        hypothesis_evidence_links: Optional[List[HypothesisEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        causal_nodes_to_add: Optional[List[CausalNodeToAdd]] = Field(
            default_factory=list
        )
        causal_edges_to_add: Optional[List[CausalEdgeToAdd]] = Field(
            default_factory=list
        )
        node_evidence_links: Optional[List[NodeEvidenceLinkToAdd]] = Field(
            default_factory=list
        )
        evidence_need_updates: Optional[List[EvidenceNeedUpdate]] = Field(
            default_factory=list,
            description=(
                "Demand-side updates. Engine's path-conditional emission "
                "backstop gates causal-purpose needs by state at apply-time."
            ),
        )
        solutions_to_add: Optional[List[SolutionToAdd]] = Field(default_factory=list)
        working_conclusion: Optional[WorkingConclusionUpdate] = None
        root_cause_conclusion: Optional[RootCauseConclusionUpdate] = None
        journal_entries: Optional[List[JournalEntryOutput]] = Field(
            default_factory=list,
            description="Key findings or decisions to record in the investigation journal. "
            "Only include entries for significant insights — not every turn needs one.",
        )
        missing_critical_data: Optional[MissingCriticalData] = Field(
            None,
            description="Proactive blocker detection. Flags data quality issues via system feedback.",
        )
        evidence_quality_issues: Optional[List[EvidenceQualityIssue]] = Field(
            default_factory=list,
            description="Quality issues with evidence that may limit investigation.",
        )
        proposed_transition: Optional[ProposedTransition] = Field(
            None,
            description=(
                "Propose a terminal transition (RESOLVED/CLOSED) for user confirmation. "
                "The transition is NOT executed until the user explicitly confirms."
            ),
        )
        outcome: Optional[TurnOutcome] = Field(
            default=TurnOutcome.CONVERSATION,
            description="Classification of this turn's outcome. Server recomputes from actual state changes; omit if unsure.",
        )

    evidence_trail: Optional[EvidenceTrail] = Field(
        None,
        description="REQUIRED when completing milestones, otherwise optional. The evidence behind each state change, given BEFORE state_updates.",
    )
    state_updates: GeneralStateUpdate


def get_schema_for_stage(stage: Optional[InvestigationStage]) -> Any:
    """Factory to get the appropriate Pydantic model for the current stage."""
    if stage == InvestigationStage.DIAGNOSIS:
        return InvestigationResponse_Diagnosis
    elif stage == InvestigationStage.MITIGATION:
        return InvestigationResponse_Mitigation
    elif stage == InvestigationStage.TREATMENT:
        return InvestigationResponse_Treatment
    else:
        return InvestigationResponse_General
