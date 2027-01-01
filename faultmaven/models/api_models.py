"""API Request/Response Models for Case Management.

These models provide a clean API layer separate from the domain Case model.
They handle:
- Request validation
- Response serialization
- API versioning
- Backward compatibility
"""

import logging
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from faultmaven.config.idempotency_key import (
    IDEMPOTENCY_KEY_REUSE,
    IDEMPOTENCY_REQUEST_IN_PROGRESS,
)
from faultmaven.exceptions import (
    CASE_ARCHIVE_IN_PROGRESS,
    CASE_ARCHIVED,
    CASE_DELETE_IN_PROGRESS,
    CASE_TERMINAL,
    CASE_VERSION_CONFLICT,
    DUPLICATE_REQUEST,
)
from faultmaven.models.api import CaseMessagesResponse, Source
from faultmaven.modules.case.contracts import (
    CLOSURE_REASON_LABELS,
    CLOSURE_REASON_SHORT_LABELS,
    CLOSURE_REASON_TITLES,
    SOLUTION_LABELS,
    SolutionRow,
)
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION, Case
from faultmaven.modules.case.domain.models.lifecycle import CaseState, ClosureReason
from faultmaven.modules.case.domain.models.metadata import CaseMetadata
from faultmaven.modules.case.domain.models.problem import InvestigationStage
from faultmaven.modules.case.domain.services.case_action_manager import (
    CaseActionManager,
    SelectableNextState,
)

logger = logging.getLogger(__name__)


def published_milestones(case: Case) -> List[str]:
    """The milestones a case read publishes: its record's ``milestones_shown``
    (#2615 S4a, #2609), the list the report and the close prompt show. A
    verified mitigation a bound re-check saw relapse is left out. A case with
    no record is a defect (the backfill, ``fm-backfill-case-outcome``, writes
    every record): it publishes none, logged and counted on
    ``case_outcome_write_failures_total{at="read"}``, once per call. Each
    public read calls it at most once (``/ui`` on an INQUIRY case never
    does)."""
    outcome = case.progress.outcome
    if outcome is None:
        logger.warning(f"Case {case.case_id} has no outcome record: no milestones")
        _count_unread_record()
        return []
    return list(outcome.milestones_shown)


def _count_unread_record() -> None:
    """Count, once, a case read that met no record (``WritePoint.READ``)."""
    try:
        from faultmaven.core.investigation.lifecycle_metrics import (
            case_outcome_write_failures_total,
        )
        from faultmaven.modules.case.domain.models.outcome import WritePoint

        case_outcome_write_failures_total.labels(at=WritePoint.READ).inc()
    except Exception:  # noqa: BLE001 — a metrics error never fails a read
        logger.exception("case_outcome_write_failures_total not counted")


# ============================================================
# Case Creation and Updates
# ============================================================


#: One definition for a description serialized into ``openapi.json`` from five
#: Field declarations across two modules. Duplicated prose in a contract is
#: worse than duplicated code: a missed copy surfaces only as an opaque
#: contract-drift failure in CI, far from the edit.
VALID_NEXT_STATES_DESCRIPTION = (
    "Case actions the USER may select from the status menu — selectability, "
    "not legality. Only CLOSED is ever listed, because closing is the one "
    "decision that needs no precondition. The two legal edges that never "
    "appear here are earned from case content and offered by the agent "
    "through a confirmation handshake: INQUIRY → INVESTIGATING by a confirmed "
    "problem statement (Gate 1), and INVESTIGATING → RESOLVED by a confirmed "
    "root-cause elimination. Requesting either is refused."
)

#: The WHOLE ``disposition_eligibility`` description, for the same reason as
#: ``VALID_NEXT_STATES_DESCRIPTION``: it was written out three times in
#: ``case_ui.py``, and three copies of a contract description is three chances
#: to correct two of them. Ends with the delta paragraph below.
DISPOSITION_ELIGIBILITY_DESCRIPTION = (
    "Per-disposition eligibility, ``{resolved, closed}``, both keys always "
    "present. ‼ The two keys answer for DIFFERENT audiences: ``closed`` "
    "(``CloseEligibility``) gates a user CONTROL — render Close only on "
    "``ready``; ``resolved`` (``ResolveEligibility``) gates nothing in the UI "
    "— it is the engine's own readiness verdict, and what it decides is "
    "whether the agent OFFERS the resolution. Each value's meaning is its "
    "enum's ``x-enum-descriptions``. ``closed`` reads ``suggests_alternative`` "
    "while a resolve proposal is pending, and on a resolvable case whose "
    "resolution the user has not declined (a close would become a resolve "
    "proposal). A decline stands until a new solution or a new confirmation "
    "that the fix held is recorded; nothing else lapses it. A request for what "
    "a resolution still needs is not a proposal: it carries no confirmation "
    "chips, and Close stays. The exception is a resolvable case on which a check "
    "the agent asked for after the fix is unanswered: ``resolved`` reads "
    "``needs_info`` there, and ``closed`` follows the resolvable case's rule "
    "above: ``suggests_alternative`` (a close would become a resolve proposal), "
    "or ``ready`` while the user's decline of the resolution stands.\n\n"
)

#: The delta paragraph appended to ``disposition_eligibility`` descriptions.
DISPOSITION_ELIGIBILITY_DELTA = (
    "Different from ``valid_next_states`` — that field is which actions the "
    "user may SELECT, this field is what the case CONTENT supports. The two "
    "no longer overlap on the resolve side: ``resolved`` here is the engine's "
    "own readiness verdict, which decides whether the agent offers the "
    "resolution handshake, not whether a control is rendered."
)


class CaseCreateRequest(BaseModel):
    """Request to create a new case (v2.0).

    User identity is derived from authentication token, not request body.
    This ensures security and prevents user_id spoofing.
    """

    title: Optional[str] = Field(
        default=None,
        description="Case title (optional, auto-generated if not provided)",
        max_length=200,
    )

    description: Optional[str] = Field(
        default="", description="Initial problem description", max_length=2000
    )

    initial_message: Optional[str] = Field(
        default=None,
        description="First user message (for INQUIRY phase)",
        max_length=4000,
    )

    session_id: Optional[str] = Field(
        default=None,
        description=(
            "The caller's OWN session, to associate the new case with. It is "
            "NOT how this request is authenticated — the bearer token is, and "
            "a session id naming a session that is not the bearer's is "
            "refused (401 SESSION_EXPIRED, the same answer as an expired one, "
            "so the two cannot be told apart). The description said 'for "
            "authentication' until contract 6.0.0, which is the confusion "
            "that PR removed."
        ),
    )

    # Note: user_id and organization_id are derived from authentication context
    # They are NOT part of the request body to prevent spoofing


class CaseUpdateRequest(BaseModel):
    """Request to update an existing case's title or description.

    Any other field, ``state`` included, is refused with 422: state moves
    through the investigation and ``POST /cases/{case_id}/close`` (#2823).
    """

    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(
        default=None, description="Updated title", max_length=200
    )

    description: Optional[str] = Field(
        default=None, description="Updated description", max_length=2000
    )


# ============================================================
# Case Responses (for API)
# ============================================================


class CaseSummary(BaseModel):
    """Minimal case information for list views."""

    case_id: str
    title: str
    description: str
    state: CaseState
    created_at: datetime
    updated_at: datetime
    last_activity_at: datetime
    resolved_at: Optional[datetime]
    closed_at: Optional[datetime]
    #: The CREATOR (ADR-020 D1): the account that opened the case. Holds
    #: governance — delete, share, unshare — and may reassign the driver.
    user_id: str
    #: The EFFECTIVE DRIVER (ADR-020 D1): who holds the investigation writes —
    #: turns, edits, close, reports. The creator unless the case was handed to
    #: someone; ``None`` only when neither account exists any more. A client
    #: compares it with its own user id to decide whether to offer a composer.
    driver_id: Optional[str] = None
    #: Display names, never email addresses (ADR-020 D5). ``None`` when the
    #: account is gone or the server could not resolve it.
    creator_display_name: Optional[str] = None
    driver_display_name: Optional[str] = None
    #: Isolation (ADR-017 D1). Every read that returned this row was scoped by
    #: it, so a client can key its own caches on it.
    enterprise_id: str
    #: Billing attribution (ADR-017 D2), or ``None`` when nobody pays for the
    #: account that owns the case. Never a visibility input.
    organization_id: Optional[str] = None
    source: str = "copilot"  # Case origin (ADR-012): copilot | slack | api
    closure_reason: Optional[ClosureReason]

    # Progress indicators.
    #
    # Deliberately NOT a completed/total milestone fraction. Milestones complete
    # opportunistically and a case resolves without traversing most of them, so
    # there is no fixed quantum of remaining work for a denominator to divide by
    # — any state-derived total makes the ratio fall when a case enters the
    # mitigation path. ``stage`` (None outside INVESTIGATING) plus
    # ``turns_without_progress`` carry the two facts a case list actually needs:
    # where in the arc the case is, and whether it is moving.
    current_turn: int = Field(
        description=(
            "The MESSAGE clock: every persisted exchange advances it, asides "
            "included. It is what `Message.turn_number`, evidence "
            "`uploaded_at_turn` and the conversation anchors are keyed on, so "
            "keep using it to ADDRESS a turn — and prefer `investigation_turn` "
            "to DISPLAY one."
        )
    )
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "How many of this case's turns so far were investigation work "
            "(#1329/#1387) — the same quantity `TurnResponse.investigation_turn` "
            "and `CaseUIResponse.investigation_turn` report. Excludes "
            "out-of-band turns (small talk, trivia, questions about FaultMaven "
            "itself), which are answered outside the investigation: an aside "
            "advances `current_turn` and leaves this alone. Null when the "
            "server predates the field."
        ),
    )
    stage: Optional[InvestigationStage]
    turns_without_progress: int

    # Computed fields
    is_terminal: bool

    # Team sharing (ADR-013 §D4). Ids of the Teams this case is shared to via
    # ``resource_shares``. Enriched by the service read path (empty in standalone,
    # where team sharing is unwired); ``from_case`` alone leaves it empty.
    shared_team_ids: List[str] = Field(default_factory=list)

    # Status transitions
    valid_next_states: List[SelectableNextState] = Field(
        default_factory=list,
        description=VALID_NEXT_STATES_DESCRIPTION,
    )

    @classmethod
    def from_case(cls, case: Case) -> "CaseSummary":
        """Convert Case domain model to API summary."""
        return cls(
            case_id=case.case_id,
            title=case.title,
            description=case.description,
            state=case.state,
            created_at=case.created_at,
            updated_at=case.updated_at,
            last_activity_at=case.last_activity_at,
            resolved_at=case.resolved_at,
            closed_at=case.closed_at,
            user_id=case.user_id,
            driver_id=case.effective_driver_id,
            enterprise_id=case.enterprise_id,
            organization_id=case.organization_id,
            source=getattr(case, "source", "copilot"),
            closure_reason=case.closure_reason,
            current_turn=case.current_turn,
            investigation_turn=case.investigation_turn_count,
            stage=case.current_stage,
            turns_without_progress=case.turns_without_progress,
            is_terminal=case.is_terminal,
            valid_next_states=CaseActionManager.selectable_next_states(case.state),
        )


#: The record shape from which a record holds ``reported_change_turns``
#: (#3140 S4c-2a): fixed, so a later shape raise does not null the statement.
_CLOSURE_STATEMENT_SHAPE = 7


class CaseClosureView(BaseModel):
    """Why a CLOSED case ended, as its terminal outcome record states it."""

    reason: ClosureReason
    label: str = Field(
        description=(
            "The closure summary's sentence: the line the case's closure "
            "summary states, saying the case closed and why. Display copy, "
            "not contract: its text may change in any release, so branch on "
            "`reason`."
        )
    )
    title: str = Field(
        description=(
            "The reason's name in sentence case, for a heading or after "
            '"Closed -". Display copy, not contract: its text may change in '
            "any release, so branch on `reason`."
        )
    )
    short_label: str = Field(
        description=(
            "The reason's compact form in title case, for a surface already "
            "saying the case closed. Display copy, not contract: its text may "
            "change in any release, so branch on `reason`."
        )
    )
    statement: Optional[str] = Field(
        default=None,
        description=(
            "The case's closing line, composed from its outcome record: the "
            "line the chat states when the case closes, for every reader. "
            "Display copy, not contract: its text may change in any release, "
            "so branch on `reason`. Null on a record below shape 7, the shape "
            "that added the reported turns, until `fm-backfill-case-outcome` "
            "rewrites it."
        ),
    )


class CaseOutcomeView(BaseModel):
    """A case's outcome, read from its outcome record alone (#2615 S4c-1)."""

    closure: Optional[CaseClosureView] = Field(
        default=None,
        description=(
            "Null unless the case is CLOSED and its terminal outcome record is "
            "stored: null on a RESOLVED or open case. A client then renders a "
            "bare closed state for a CLOSED case, never a label of its own."
        ),
    )
    solution_label: Optional[str] = Field(
        default=None,
        description=(
            "The solution row's label, read from the outcome record alone: "
            '"Verified" when the record shows `solution_verified`, '
            '"Confirmed to work" when the outcome record folded under CLOSED '
            'with `resolution_declined`, else "Not verified". Set for every '
            "case with an outcome record. Display copy, not contract: its text may "
            "change in any release."
        ),
    )

    @classmethod
    def from_case(cls, case: Case) -> Optional["CaseOutcomeView"]:
        """From ``progress.outcome`` alone (pin 2); None with no record."""
        record = case.progress.outcome
        if record is None:
            return None
        reason = record.closure.reason
        closed = record.folded_under == CaseState.CLOSED
        # An open record's reason is the close it projects (#3213 S5a).
        if "solution_verified" in record.milestones_shown:
            solution_label = SOLUTION_LABELS[SolutionRow.VERIFIED]
        elif closed and reason == ClosureReason.RESOLUTION_DECLINED:
            solution_label = SOLUTION_LABELS[SolutionRow.CONFIRMED]
        else:
            solution_label = SOLUTION_LABELS[SolutionRow.NOT_VERIFIED]
        if not closed or reason is None:
            return cls(solution_label=solution_label)
        label = CLOSURE_REASON_LABELS[reason]
        statement = None
        if record.shape >= _CLOSURE_STATEMENT_SHAPE:
            # Function-local, as the report's: the API renders the record's
            # line and imports no derivation (import contract 19).
            from faultmaven.core.investigation.narration.replies import (
                closure_statement,
            )

            statement = closure_statement(record)
        return cls(
            closure=CaseClosureView(
                reason=reason,
                label=label,
                title=CLOSURE_REASON_TITLES[reason],
                short_label=CLOSURE_REASON_SHORT_LABELS[reason],
                statement=statement,
            ),
            solution_label=solution_label,
        )


#: What each 409 code of a write route means to a client.
_CONFLICTS = {
    CASE_TERMINAL: "the case is already resolved or closed, and read-only",
    CASE_VERSION_CONFLICT: (
        "with `conflict_reason: concurrent_update`: the case changed meanwhile; "
        "reload and retry"
    ),
    CASE_DELETE_IN_PROGRESS: (
        "the case is being deleted, so a write was refused: reload it, and do not "
        "retry while it reads `deleting: true`; what this request had already "
        "saved goes with the case"
    ),
    CASE_ARCHIVED: (
        "the case is archived, so a write, or a read of its content, was refused: "
        "do not retry; `GET /cases/{case_id}` still answers, with `archive` set"
    ),
    DUPLICATE_REQUEST: (
        "this session sent the same request moments ago: wait, then reload; it "
        "may already have gone through"
    ),
    IDEMPOTENCY_KEY_REUSE: (
        "the `Idempotency-Key` was used for a different request body: use a new key"
    ),
    IDEMPOTENCY_REQUEST_IN_PROGRESS: (
        "a request with this key is still being processed: wait, then reload, or "
        "retry with the same key, which waits again for the first request's "
        "answer; it may already have gone through"
    ),
}


def conflict_response(*codes: str, lead: str = "") -> dict:
    """The ``responses`` 409 of a write route. ``codes`` is every code that can
    arrive, the middleware's included: ``DUPLICATE_REQUEST`` on a write it
    deduplicates, the two ``IDEMPOTENCY_*`` on a POST it replays (#2655)."""
    meanings = "; ".join(f"`{code}` ({_CONFLICTS[code]})" for code in codes)
    return {
        409: {
            "description": f"{lead}Told apart by `x-error-code`: {meanings}.",
            "headers": {
                "x-error-code": {
                    "description": "Which conflict.",
                    "schema": {"type": "string", "enum": list(codes)},
                },
                "Retry-After": {
                    "description": "Seconds, only on a conflict that says to wait.",
                    "schema": {"type": "integer"},
                },
            },
        }
    }


#: A write to a case being deleted (ADR-022) or archived (ADR-014) whose route
#: has no other 409 of its own: a PUT, PATCH or DELETE, and a POST, which can
#: carry a key.
CASE_MARKED_CODES = (CASE_DELETE_IN_PROGRESS, CASE_ARCHIVED, DUPLICATE_REQUEST)
KEYED_CODES = (IDEMPOTENCY_KEY_REUSE, IDEMPOTENCY_REQUEST_IN_PROGRESS)
CASE_MARKED_RESPONSE = conflict_response(*CASE_MARKED_CODES)
CASE_MARKED_POST_RESPONSE = conflict_response(*CASE_MARKED_CODES, *KEYED_CODES)

#: A read of an archived case's content.
CASE_ARCHIVED_RESPONSE = {
    409: {
        "description": f"`x-error-code: {CASE_ARCHIVED}`: {_CONFLICTS[CASE_ARCHIVED]}.",
        "headers": {
            "x-error-code": {
                "description": "Which conflict.",
                "schema": {"type": "string", "enum": [CASE_ARCHIVED]},
            }
        },
    }
}

#: What the 503 of a request that archiving holds off means to a client.
CASE_ARCHIVE_IN_PROGRESS_MEANING = (
    f"`{CASE_ARCHIVE_IN_PROGRESS}` (the case is being archived: nothing ran and "
    "nothing was saved; send the same request again after `Retry-After` seconds)"
)
#: What each 503 code of a write that holds the case's lease means to a client.
_UNAVAILABLE = {
    CASE_ARCHIVE_IN_PROGRESS: CASE_ARCHIVE_IN_PROGRESS_MEANING,
    "REVOCATION_STATE_UNKNOWN": (
        "`REVOCATION_STATE_UNKNOWN` (the authentication every route requires could "
        "not read the token revocation store: nothing ran; retry after "
        "`Retry-After` seconds)"
    ),
    "DATABASE_UNAVAILABLE": (
        "`DATABASE_UNAVAILABLE`, with no `Retry-After` (the database could not be "
        "reached or did not answer in time: the request may have been saved, so "
        "reload before retrying)"
    ),
}


def leased_write_unavailable_response(*others: str) -> dict:
    """The ``responses`` 503 of a write that holds the case's lease. ``others``
    is every code that can arrive beside the two that each such route has."""
    codes = [CASE_ARCHIVE_IN_PROGRESS, "REVOCATION_STATE_UNKNOWN", *others]
    return {
        503: {
            "description": (
                "Told apart by `x-error-code`: "
                f"{'; '.join(_UNAVAILABLE[code] for code in codes)}. A 503 with "
                "no `x-error-code` is an unlabelled one: a service the route depends "
                "on is not available."
            ),
            "headers": {
                "x-error-code": {"schema": {"type": "string", "enum": codes}},
                "Retry-After": {
                    "description": "Seconds; never with an unlabelled 503.",
                    "schema": {"type": "integer"},
                },
            },
        }
    }


class CaseArchive(BaseModel):
    """That a case is archived, and since when."""

    archived_at: datetime


class CaseRecord(BaseModel):
    """The record of an archived case."""

    archived_at: datetime
    text: str = Field(
        description=(
            "The case as a person reads it: title, description, state, "
            "conversation, file names, evidence summaries, hypotheses, proposed "
            "solutions and reports. Plain text: never render it as Markdown or "
            "HTML. It can hold control characters."
        )
    )


class CaseDetail(BaseModel):
    """Detailed case information for single case view."""

    case_id: str
    title: str
    description: str
    state: CaseState
    created_at: datetime
    updated_at: datetime
    last_activity_at: datetime
    resolved_at: Optional[datetime]
    closed_at: Optional[datetime]

    #: The CREATOR (ADR-020 D1): the account that opened the case. Holds
    #: governance — delete, share, unshare — and may reassign the driver.
    user_id: str
    #: The EFFECTIVE DRIVER (ADR-020 D1): who holds the investigation writes —
    #: turns, edits, close, reports. The creator unless the case was handed to
    #: someone; ``None`` only when neither account exists any more. A client
    #: compares it with its own user id to decide whether to offer a composer.
    driver_id: Optional[str] = None
    #: Display names, never email addresses (ADR-020 D5). ``None`` when the
    #: account is gone or the server could not resolve it.
    creator_display_name: Optional[str] = None
    driver_display_name: Optional[str] = None
    #: Isolation (ADR-017 D1). Every read that returned this row was scoped by
    #: it, so a client can key its own caches on it.
    enterprise_id: str
    #: Billing attribution (ADR-017 D2), or ``None`` when nobody pays for the
    #: account that owns the case. Never a visibility input.
    organization_id: Optional[str] = None
    source: str = "copilot"  # Case origin (ADR-012): copilot | slack | api
    closure_reason: Optional[ClosureReason]

    # Progress
    current_turn: int = Field(
        description=(
            "The MESSAGE clock: every persisted exchange advances it, asides "
            "included. It is what `Message.turn_number`, evidence "
            "`uploaded_at_turn` and the conversation anchors are keyed on, so "
            "keep using it to ADDRESS a turn — and prefer `investigation_turn` "
            "to DISPLAY one."
        )
    )
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "How many of this case's turns so far were investigation work "
            "(#1329/#1387) — the same quantity `TurnResponse.investigation_turn` "
            "and `CaseUIResponse.investigation_turn` report. Excludes "
            "out-of-band turns (small talk, trivia, questions about FaultMaven "
            "itself), which are answered outside the investigation: an aside "
            "advances `current_turn` and leaves this alone. Null when the "
            "server predates the field."
        ),
    )
    turns_without_progress: int
    current_stage: Optional[InvestigationStage]

    # Milestones
    milestones_completed: List[str] = Field(
        description=(
            "The milestones the case's outcome record shows as reached: the "
            "list its report states. A mitigation verified and then seen "
            "relapsing on a bound re-check is not listed (#2609). Empty for a "
            "case with no outcome record."
        )
    )
    pending_milestones: List[str]
    outcome: Optional[CaseOutcomeView] = Field(
        default=None,
        description=(
            "The case's outcome as its outcome record states it. Null for a "
            "case with no outcome record; a client then renders a bare closed "
            "state for a CLOSED case and no solution row, never a label of its "
            "own."
        ),
    )

    # Counts
    evidence_count: int
    hypothesis_count: int
    solution_count: int

    # Flags
    is_terminal: bool
    escalated: bool

    # Team sharing (ADR-013 §D4). Ids of the Teams this case is shared to via
    # ``resource_shares``. Enriched by the service read path (empty in standalone,
    # where team sharing is unwired); ``from_case`` alone leaves it empty.
    shared_team_ids: List[str] = Field(default_factory=list)

    # Status transitions
    valid_next_states: List[SelectableNextState] = Field(
        default_factory=list,
        description=VALID_NEXT_STATES_DESCRIPTION,
    )

    deleting: bool = Field(
        default=False,
        description=(
            "True while this case is marked as being deleted, which no "
            "request undoes, and while a delete of it runs (#2510). Show the "
            "case read-only and read it again, backing off from 2 s to at most "
            "every 10 s for at most 60 s, until it is gone (404) or this "
            "clears; then keep it read-only until the next user action reads "
            "it again. Unmarked, it is best-effort both ways: it reports the "
            "delete's tombstone, which a delete writes before it checks for in-flight "
            "work and which lapses 30 s after its last renewal unless removed, "
            "so true can stand for up to 30 s with no delete running, and "
            "false means no delete is known to run. A turn can still meet 409 "
            "`CASE_DELETE_IN_PROGRESS` or 404. Set on "
            "`GET /cases/{case_id}`; false on every other surface that embeds "
            "`CaseDetail`."
        ),
    )

    archive: Optional[CaseArchive] = Field(
        default=None,
        description=(
            "Set when the case is archived: it is read-only and in no list or "
            "search. On `GET /cases/{case_id}` its `description` is then a fixed "
            "text, its counts are 0 and `escalated` is false, which says nothing "
            "about what the case held, and `current_turn` is `investigation_turn`. "
            "`GET /cases/{case_id}/record` holds the content; every other read "
            f"of it answers 409 `{CASE_ARCHIVED}`. Null for a case that is not "
            "archived."
        ),
    )

    archives_at: Optional[datetime] = Field(
        default=None,
        description=(
            "The earliest time this finished case can be archived, in UTC: 90 "
            "days after the latest of its end, its last user turn and an undo of "
            "its archiving, and never before the server's start date. A daily "
            "job archives the case at its next run after that, so the time can "
            "be in the past: the case is then due to be archived. A new turn "
            "moves it. Null until 14 days before it, for a case that is not "
            "finished, is archived or is being deleted, and on a server that "
            "archives nothing. Set on `GET /cases/{case_id}`; null on every "
            "other surface that embeds `CaseDetail`."
        ),
    )

    use_runbooks: bool = Field(
        default=True,
        description=(
            "Whether the case's investigation searches runbooks. Set when the case "
            "is created, from its creator's preference or the deployment's default, "
            "and changed by its driver with `PUT /cases/{case_id}/runbook-use`."
        ),
    )
    use_builtin_runbooks: bool = Field(
        default=True,
        description=(
            "Whether that includes the built-in runbooks. Without effect while "
            "`use_runbooks` is false."
        ),
    )

    def without_content(self) -> "CaseDetail":
        """This view with the case's content left out, as an archived case is
        shown to its readers: only what its row still gives once it is emptied
        (``archiving/emptied_row.py``)."""
        return self.model_copy(
            update={
                "description": ARCHIVED_DESCRIPTION,
                "current_turn": self.investigation_turn,
                "evidence_count": 0,
                "hypothesis_count": 0,
                "solution_count": 0,
                "escalated": False,
            }
        )

    @classmethod
    def from_case(cls, case: Case) -> "CaseDetail":
        """Convert Case domain model to API detail view."""
        return cls(
            case_id=case.case_id,
            title=case.title,
            description=case.description,
            state=case.state,
            created_at=case.created_at,
            updated_at=case.updated_at,
            last_activity_at=case.last_activity_at,
            resolved_at=case.resolved_at,
            closed_at=case.closed_at,
            user_id=case.user_id,
            driver_id=case.effective_driver_id,
            enterprise_id=case.enterprise_id,
            use_runbooks=case.use_runbooks,
            use_builtin_runbooks=case.use_builtin_runbooks,
            organization_id=case.organization_id,
            source=getattr(case, "source", "copilot"),
            closure_reason=case.closure_reason,
            current_turn=case.current_turn,
            investigation_turn=case.investigation_turn_count,
            turns_without_progress=case.turns_without_progress,
            current_stage=case.current_stage,
            milestones_completed=published_milestones(case),
            pending_milestones=case.progress.pending_milestones,
            outcome=CaseOutcomeView.from_case(case),
            evidence_count=len(case.evidence),
            hypothesis_count=len(case.hypotheses),
            solution_count=len(case.solutions),
            is_terminal=case.is_terminal,
            escalated=(
                case.escalation_state.is_active if case.escalation_state else False
            ),
            valid_next_states=CaseActionManager.selectable_next_states(case.state),
            archive=(
                CaseArchive(archived_at=bound_to_utc(case.archived_at))
                if case.archived_at
                else None
            ),
        )


# ============================================================
# List and Filter
# ============================================================


def bound_to_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Naive -> read as UTC; aware -> converted to UTC. See CaseListFilter below.

    Deliberately a plain function and not a call into
    ``faultmaven.modules.case.infrastructure``: this is the API model layer, and
    import-linter forbids it reaching into a module's infrastructure. The rule
    it implements is stated once, in
    ``modules/case/infrastructure/created_bounds.py``.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class CaseAccess(str, Enum):
    """Which cases a listing returns, by the caller's ACCESS (ADR-020 D8).

    Named for access, not identity, so a later rule changes what ``write``
    resolves to without changing the contract.
    """

    #: Every case the caller can read: created ∪ shared with their teams.
    READ = "read"
    #: The cases the caller can write: those whose effective driver is them.
    WRITE = "write"


class CaseListFilter(BaseModel):
    """Filter criteria for listing cases.

    ``user_id`` and ``organization_id`` used to be here and reached no query at
    all (#1416): the principal is not a filter — it arrives as
    ``list_user_cases``'s own argument, straight from the authenticated caller —
    and under ADR-017 the organization BILLS and is never a visibility
    predicate, so neither had a correct WHERE clause to grow. Both were deleted
    rather than implemented.

    WHICH FIELDS ARE READ IS PER READER, and this docstring is not the place
    that decides it. ``CaseService.list_user_cases`` reads all of them;
    ``CaseService.list_all_cases`` — the reader behind
    ``GET /api/v1/admin/cases`` — reads only ``state``, ``source``, ``limit``
    and ``offset``, and says in its own docstring that it deliberately does not
    honour ``include_empty``. A flat "every field here is read" would therefore
    be false on the admin path. What holds each reader to its own list is
    ``tests/unit/modules/case/test_declared_filters_reach_the_query.py``, which
    carries a rule table per surface (``LIST_FILTER_RULES`` and
    ``ADMIN_LIST_FILTER_RULES``) and fails on a field that reaches no query
    there — an assertion, where a docstring would only be a claim.

    This model is internal: it is not published in
    ``docs/reference/api/openapi.json``, so a field on it is not something a
    client can see. It is still something a caller here can set and be misled
    by, which is why the guard covers it.
    """

    state: Optional[CaseState] = Field(default=None, description="Filter by state")

    source: Optional[str] = Field(
        default=None, description="Filter by case source (copilot | slack | api)"
    )

    team_id: Optional[str] = Field(
        default=None,
        description=(
            "Filter to cases shared with this Team (ADR-013 §D4). Only Teams the "
            "caller belongs to yield results; ignored in standalone (no teams)."
        ),
    )

    created_after: Optional[datetime] = Field(
        default=None,
        description=(
            "Lower bound on ``created_at``, INCLUSIVE (``created_at >= "
            "created_after``)."
        ),
    )

    created_before: Optional[datetime] = Field(
        default=None,
        description=(
            "Upper bound on ``created_at``, EXCLUSIVE (``created_at < "
            "created_before``). The window is half-open, ``[created_after, "
            "created_before)``: an inclusive upper bound cannot be expressed by "
            "a client whose clock stops at milliseconds — which is every "
            "browser — while ``created_at`` keeps microseconds, so a day "
            "bounded at 23:59:59.999 silently drops a case created at "
            "23:59:59.9997. To select a calendar day, send that day's first "
            "instant and the FOLLOWING day's first instant, both in ITS OWN "
            "timezone: these are instants, not dates, and only the client knows "
            "which day the user meant."
        ),
    )

    limit: int = Field(
        default=50, ge=1, le=200, description="Maximum results to return"
    )

    offset: int = Field(default=0, ge=0, description="Pagination offset")

    include_empty: bool = Field(
        default=True,
        description="Include cases with no conversation (current_turn == 0)",
    )

    access: CaseAccess = Field(
        default=CaseAccess.READ,
        description=(
            "``read`` (default): every case the caller can read. ``write``: "
            "only the cases the caller drives (ADR-020 D8)."
        ),
    )

    @field_validator("created_after", "created_before")
    @classmethod
    def _normalize_bounds_to_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize a bound to UTC — CONVERTING an aware one, not just anchoring a naive one.

        Anchoring naive values alone was the first version of this, and it left
        the half that actually matters undone. On SQLite ``cases.created_at`` is
        stored as adapter-rendered TEXT and compared lexicographically, so
        ``2026-09-11T00:00:00+05:30`` and the identical instant written
        ``2026-09-10T18:30:00Z`` return DIFFERENT rows — and the route's own
        description invites the first spelling by telling clients to send the
        instants their user means.

        This is belt to the repositories' braces: ``created_bounds_where``
        normalizes again at the boundary that relies on it, because a caller can
        reach ``repository.list(created_after=...)`` without passing through
        this model at all.
        """
        return bound_to_utc(value)

    @model_validator(mode="after")
    def _refuse_an_inverted_window(self) -> "CaseListFilter":
        """An inverted window is a mistake, not an empty result.

        ``created_after > created_before`` is unsatisfiable by construction, so
        the list comes back empty and reads as "you have no cases in that
        range" rather than "you swapped the ends". In a filter whose whole point
        is that a silently-ignored bound is a bug, an unsatisfiable one is the
        same failure wearing a different hat.

        Compared after normalization, so two spellings of the same instant do
        not appear inverted to each other.
        """
        after = bound_to_utc(self.created_after)
        before = bound_to_utc(self.created_before)
        if after is not None and before is not None and after > before:
            raise ValueError(
                "created_after must not be later than created_before "
                f"(got {after.isoformat()} > {before.isoformat()})"
            )
        return self


class OperatorAccessAuditEntry(BaseModel):
    """One recorded platform-operator access (ADR-012 D8/D9).

    Carries identifiers, an action and context counts only — never case titles
    or content, which is what lets the trail be read without a break-glass
    grant.
    """

    # Built from the OperatorAccessAudit domain object by model_validate.
    # Only declared fields are populated, so a column #815 adds to the domain
    # object stays out of the API until it is declared here deliberately.
    model_config = ConfigDict(from_attributes=True)

    audit_id: int
    operator_user_id: Optional[str] = None
    operator_username: Optional[str] = None
    action: str
    # None = the access spanned all tenants (a cross-tenant list).
    target_enterprise_id: Optional[str] = None
    # None = the access was not scoped to a single case.
    target_case_id: Optional[str] = None
    # Break-glass provenance; None for ambient access.
    reason: Optional[str] = None
    grant_id: Optional[str] = None
    expires_at: Optional[datetime] = None
    deployment_mode: Optional[str] = None
    details: Optional[Dict[str, Any]] = None
    created_at: datetime


class OperatorAccessAuditListResponse(BaseModel):
    """Paginated operator access trail, newest first."""

    entries: List[OperatorAccessAuditEntry]
    total_count: int
    limit: int
    offset: int
    has_more: bool


class CaseListResponse(BaseModel):
    """Response for case listing."""

    cases: List[CaseSummary]
    total_count: int
    limit: int
    offset: int
    has_more: bool

    @classmethod
    def from_cases(
        cls, cases: List[Case], total_count: int, limit: int, offset: int
    ) -> "CaseListResponse":
        """Convert list of Cases to API response."""
        return cls(
            cases=[CaseSummary.from_case(case) for case in cases],
            total_count=total_count,
            limit=limit,
            offset=offset,
            has_more=(offset + len(cases)) < total_count,
        )


# ============================================================
# Operator (platform-admin) case list — ADR-012 D9
# ============================================================

# The free-text fields of ``CaseSummary``. D9 classifies user free text as
# **content**: a title is written by the reporter and routinely carries the
# incident detail itself ("payments DB down for ACME"). Content is reachable
# only through an audited break-glass grant (#815), so it must not appear in the
# ambient operator list a cloud operator can read at will.
CASE_SUMMARY_CONTENT_FIELDS = frozenset({"title", "description"})


class AdminCaseMetadata(BaseModel):
    """One case as *ambient metadata* — everything except its content.

    The cloud operator row (ADR-012 D9). It answers "which tenant has cases
    stuck in INVESTIGATING, and since when" without disclosing what any case is
    about. Every field here is either system-assigned (ids, timestamps, counts)
    or drawn from a closed vocabulary (``state``, ``source``,
    ``closure_reason``), so no field can carry text a user typed.

    This is a separate model rather than ``CaseSummary`` with ``title=None`` on
    purpose: the omission is then structural. There is no code path that can
    populate a title here, and a client cannot confuse "withheld by policy"
    with "this case has no title".
    """

    case_id: str
    state: CaseState
    created_at: datetime
    updated_at: datetime
    last_activity_at: datetime
    resolved_at: Optional[datetime]
    closed_at: Optional[datetime]
    #: The CREATOR (ADR-020 D1): the account that opened the case.
    user_id: str
    #: The EFFECTIVE DRIVER (ADR-020 D5): who holds the investigation writes —
    #: the creator unless the case was handed on; ``None`` only when neither
    #: account exists any more. An id, never a name: display names are text a
    #: user typed (ADR-012 D9), and an operator maps an id to a name through
    #: the ambient ``/admin/users`` list.
    driver_id: Optional[str] = None
    #: Isolation (ADR-017 D1). Every read that returned this row was scoped by
    #: it, so a client can key its own caches on it.
    enterprise_id: str
    #: Billing attribution (ADR-017 D2), or ``None`` when nobody pays for the
    #: account that owns the case. Never a visibility input.
    organization_id: Optional[str] = None
    source: str = "copilot"  # Case origin (ADR-012): copilot | slack | api
    closure_reason: Optional[ClosureReason]

    # Progress indicators. Both are metadata under the rule above: ``stage`` is a
    # 3-value enum derived from action-compliance gates, and
    # ``turns_without_progress`` is a system-maintained counter. Neither can
    # carry text a user typed.
    current_turn: int
    #: Classified as metadata under the rule on ``from_summary`` below: a count
    #: of investigative turns, carrying no text a user typed (#1387). The
    #: operator list shows a turn number, so it shows the same one every other
    #: surface does.
    investigation_turn: Optional[int] = None
    stage: Optional[InvestigationStage]
    turns_without_progress: int

    # Computed fields
    is_terminal: bool

    #: Team sharing (ADR-013 §D4): the ids of the teams this case is shared to,
    #: ascending. System-assigned ids, so metadata under the rule above — the
    #: team is where a case is visible, which is part of triaging it.
    shared_team_ids: List[str] = Field(default_factory=list)

    @classmethod
    def from_summary(cls, summary: CaseSummary) -> "AdminCaseMetadata":
        """Project a full summary down to its metadata.

        Named field-by-field rather than ``model_validate(summary)``: a field
        added to ``CaseSummary`` later must be classified as metadata or content
        by a human editing this list, instead of flowing outward by default.
        """
        return cls(
            case_id=summary.case_id,
            state=summary.state,
            created_at=summary.created_at,
            updated_at=summary.updated_at,
            last_activity_at=summary.last_activity_at,
            resolved_at=summary.resolved_at,
            closed_at=summary.closed_at,
            user_id=summary.user_id,
            driver_id=summary.driver_id,
            enterprise_id=summary.enterprise_id,
            organization_id=summary.organization_id,
            source=summary.source,
            closure_reason=summary.closure_reason,
            current_turn=summary.current_turn,
            investigation_turn=summary.investigation_turn,
            stage=summary.stage,
            turns_without_progress=summary.turns_without_progress,
            is_terminal=summary.is_terminal,
            shared_team_ids=summary.shared_team_ids,
        )

    @classmethod
    def from_case_metadata(cls, metadata: CaseMetadata) -> "AdminCaseMetadata":
        """The same row, from the cross-enterprise metadata read.

        Under ``TENANT_PROVIDER=multi`` the list is served from
        :class:`CaseMetadata` rather than from summaries. The two paths are
        kept in step by a parity test on PostgreSQL that serves one fixture set
        through both and compares every field of this model; the derived
        fields come from the same domain rules on both sides.
        """
        return cls(
            case_id=metadata.case_id,
            state=metadata.state,
            created_at=metadata.created_at,
            updated_at=metadata.updated_at,
            last_activity_at=metadata.last_activity_at,
            resolved_at=metadata.resolved_at,
            closed_at=metadata.closed_at,
            user_id=metadata.user_id,
            driver_id=metadata.driver_id,
            enterprise_id=metadata.enterprise_id,
            organization_id=metadata.organization_id,
            source=metadata.source,
            closure_reason=metadata.closure_reason,
            current_turn=metadata.current_turn,
            investigation_turn=metadata.investigation_turn,
            stage=metadata.stage,
            turns_without_progress=metadata.turns_without_progress,
            is_terminal=metadata.is_terminal,
            shared_team_ids=metadata.shared_team_ids,
        )


class _AdminCaseListEnvelope(BaseModel):
    """Pagination fields shared by both operator list shapes."""

    total_count: int
    limit: int
    offset: int
    has_more: bool


class AdminCaseListResponse(_AdminCaseListEnvelope):
    """The **standalone** operator case list: full summaries, titles included.

    Self-hosted content reads are audited but not gated (ADR-012 D9) — the
    operator and the data controller are the same party.
    """

    view: Literal["full"] = "full"
    cases: List[CaseSummary]


class AdminCaseMetadataListResponse(_AdminCaseListEnvelope):
    """The **cloud** operator case list: ambient metadata, no content."""

    view: Literal["metadata"] = "metadata"
    cases: List[AdminCaseMetadata]


# What ``GET /api/v1/admin/cases`` returns. Which arm is served is fixed by the
# deployment, but it is a discriminated union rather than two endpoints so a
# generated client gets one call site and narrows on ``view`` — the shape is
# self-describing instead of something the caller has to infer from its own
# notion of the deployment mode.
AdminCaseListResult = Annotated[
    Union[AdminCaseListResponse, AdminCaseMetadataListResponse],
    Field(discriminator="view"),
]


# ============================================================
# Operator break-glass grants — ADR-012 D9 (#815)
# ============================================================

# A justification shorter than this is not one. The floor cannot make a reason
# *meaningful* — nothing at this layer can — but it stops the field degrading
# into "." or "x", which is the failure mode that makes an audit trail worthless
# to the reviewer who eventually reads it.
MIN_GRANT_REASON_LENGTH = 20
MAX_GRANT_REASON_LENGTH = 2000

# Identifiers are rejected, never clipped, when they exceed their column bound:
# a >36-character case id truncated to 36 could name a *different, real* case,
# and the audit row recording it is immutable. See the module docstring of
# ``api/operator_audit.py``.
MAX_IDENTIFIER_LENGTH = 36

# Grant windows. The default is one working sitting; the ceiling is short enough
# that "I still need it" is a fresh decision with a fresh reason rather than an
# ambient capability. There is no extension path — see the design doc.
DEFAULT_GRANT_TTL_MINUTES = 60
MAX_GRANT_TTL_MINUTES = 240


class BreakGlassGrantRequest(BaseModel):
    """Ask for time-boxed access to ONE case's content (ADR-012 D9).

    The organization is supplied by the caller rather than looked up from the
    case, because under ``TENANT_PROVIDER=multi`` the case row is unreadable
    until the request has already rebound its RLS scope to that organization.
    The operator has both identifiers from the metadata list. A wrong pair fails
    closed on its own — the subsequent read finds nothing and 404s — so the
    endpoint never has to become an existence oracle for other tenants' cases.
    """

    case_id: str = Field(
        min_length=1,
        max_length=MAX_IDENTIFIER_LENGTH,
        description="The single case this grant covers",
    )
    enterprise_id: str = Field(
        min_length=1,
        max_length=MAX_IDENTIFIER_LENGTH,
        description="Enterprise owning the case; the RLS scope the read rebinds to",
    )
    reason: str = Field(
        min_length=MIN_GRANT_REASON_LENGTH,
        max_length=MAX_GRANT_REASON_LENGTH,
        description="Why this content must be read. Recorded on every access taken.",
    )
    ttl_minutes: int = Field(
        default=DEFAULT_GRANT_TTL_MINUTES,
        ge=1,
        le=MAX_GRANT_TTL_MINUTES,
        description="How long the grant stays live. Cannot be extended later.",
    )

    @field_validator("reason")
    @classmethod
    def _reason_must_have_substance(cls, value: str) -> str:
        """Reject a reason that only meets the length floor with whitespace."""
        stripped = value.strip()
        if len(stripped) < MIN_GRANT_REASON_LENGTH:
            raise ValueError(
                f"reason must be at least {MIN_GRANT_REASON_LENGTH} "
                "non-whitespace characters"
            )
        return stripped


class BreakGlassGrant(BaseModel):
    """A grant as the operator surface sees it.

    ``is_live`` is computed server-side and served alongside the raw fields
    rather than left for the client to derive: approval state, revocation and
    expiry are three independent ways to stop authorising, and a UI that
    reimplements that predicate can disagree with the gate that enforces it.
    """

    grant_id: str
    operator_user_id: str
    operator_username: Optional[str] = None
    target_case_id: str
    target_enterprise_id: str
    reason: str
    created_at: datetime
    expires_at: datetime
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    approval_state: str
    is_live: bool
    deployment_mode: Optional[str] = None

    @classmethod
    def from_domain(cls, grant: Any) -> "BreakGlassGrant":
        """Project an ``OperatorAccessGrant`` onto the API shape."""
        return cls(
            grant_id=grant.grant_id,
            operator_user_id=grant.operator_user_id,
            operator_username=grant.operator_username,
            target_case_id=grant.target_case_id,
            target_enterprise_id=grant.target_enterprise_id,
            reason=grant.reason,
            created_at=grant.created_at,
            expires_at=grant.expires_at,
            revoked_at=grant.revoked_at,
            revoked_by=grant.revoked_by,
            approval_state=grant.approval_state.value,
            is_live=grant.is_live(),
            deployment_mode=grant.deployment_mode,
        )


class BreakGlassGrantListResponse(BaseModel):
    """Paginated grants, newest first."""

    grants: List[BreakGlassGrant]
    total_count: int
    limit: int
    offset: int
    has_more: bool


class _OperatorContentEnvelope(BaseModel):
    """How an operator content read was authorised.

    Served alongside every operator content response so the client renders what
    the backend actually did rather than what it infers from its own notion of
    the deployment — the same anti-drift property as the ``view`` discriminator
    on the operator case list.

    ``standing`` is the self-hosted posture: the operator and the data
    controller are the same party, so the read is recorded but not gated.
    ``break_glass`` means a live grant authorised it, and that grant is named.
    """

    access: Literal["standing", "break_glass"]
    grant: Optional[BreakGlassGrant] = None


class AdminCaseContentResponse(_OperatorContentEnvelope):
    """One case's content, opened by an operator (ADR-012 D9)."""

    case: CaseDetail


class AdminCaseMessagesResponse(_OperatorContentEnvelope):
    """One case's transcript, opened by an operator (ADR-012 D9).

    The transcript keeps the exact shape ``GET /cases/{id}/messages`` serves, so
    the dashboard renders an operator-opened transcript with the same component
    as an owner-opened one and the two cannot present differently.
    """

    messages: CaseMessagesResponse


# ============================================================
# Search
# ============================================================


class CaseSearchRequest(BaseModel):
    """Request to search cases.

    ``user_id`` and ``organization_id`` used to be declared here, were published
    in ``docs/reference/api/openapi.json``, and were read by nothing. They were
    removed rather than implemented (#1416): this endpoint is scoped to the
    AUTHENTICATED caller, so a request-supplied user id is either redundant or a
    cross-tenant read, and under ADR-017 the organization bills and is never a
    visibility predicate.

    Every remaining field does reach the repository query — and that is stated
    HERE as history rather than as a promise, on purpose. This text is published
    verbatim as the schema's description, and a description is the one part of
    the contract nothing checks: ``scripts/check_contract_version.py`` strips
    prose before comparing, precisely because no client breaks on a reworded
    sentence. So a blanket guarantee written here could go stale the next time
    someone adds a field and forgets to wire it, with every gate still green and
    the published contract now asserting the very thing #1416 was. The
    guarantee lives where it can fail:
    ``tests/unit/modules/case/test_declared_filters_reach_the_query.py``
    classifies every field on this model and goes red on one that reaches no
    query.
    """

    query: str = Field(description="Search query", min_length=1, max_length=500)

    state: Optional[CaseState] = Field(
        default=None,
        description=(
            "Narrow the results to one lifecycle state. Applied in the same "
            "query as the text search, so it constrains what the `limit` "
            "returns rather than thinning an already-limited page."
        ),
    )

    team_id: Optional[str] = Field(
        default=None,
        description=(
            "Filter to cases shared with this Team (ADR-013 §D4). Only Teams the "
            "caller belongs to yield results; ignored in standalone (no teams)."
        ),
    )

    limit: int = Field(default=20, ge=1, le=100, description="Maximum results")

    access: CaseAccess = Field(
        default=CaseAccess.READ,
        description=(
            "`read` (default): search every case the caller can read. `write`: "
            "only the cases the caller drives — whose effective `driver_id` is "
            "the caller (ADR-020 D8). Applied in the same query as the text "
            "search."
        ),
    )


class CaseDriverUpdateRequest(BaseModel):
    """Hand a case's driving to another account (ADR-020 D4)."""

    driver_id: str = Field(
        min_length=1,
        max_length=36,
        description=(
            "The new driver: one of `GET /cases/{case_id}/driver-candidates`. "
            "Naming the creator hands the case back to them."
        ),
    )


class CaseRunbookUse(BaseModel):
    """Which runbooks a case's investigation may search."""

    model_config = ConfigDict(extra="forbid")

    use_runbooks: bool = Field(
        description="Whether the investigation searches runbooks at all"
    )
    use_builtin_runbooks: bool = Field(
        description=(
            "Whether that includes the built-in runbooks. Kept, and without "
            "effect, while `use_runbooks` is false."
        )
    )


class CaseDriverCandidate(BaseModel):
    """An account a case's driver may be handed to. Never an email address."""

    user_id: str
    display_name: Optional[str] = Field(
        default=None,
        description="The account's display name; null when it cannot be resolved.",
    )


class CaseDriverCandidateList(BaseModel):
    """Who a case's driver may be handed to (ADR-020 D4): the creator first,
    then the active individual members of the teams the case is shared with."""

    candidates: List[CaseDriverCandidate]


class CaseSearchResponse(BaseModel):
    """Response for case search."""

    cases: List[CaseSummary]
    total_count: int
    query: str

    @classmethod
    def from_cases(
        cls, cases: List[Case], total_count: int, query: str
    ) -> "CaseSearchResponse":
        """Convert search results to API response."""
        return cls(
            cases=[CaseSummary.from_case(case) for case in cases],
            total_count=total_count,
            query=query,
        )


# ============================================================
# Case Query Submission with Intent-Based Routing
# ============================================================


class IntentType(str, Enum):
    """Intent types for query routing.

    Enables reliable intent detection without keyword matching.
    Each type routes to specialized handling logic.
    """

    CONVERSATION = "conversation"  # Natural language query - use LLM
    STATUS_TRANSITION = "status_transition"  # Explicit state transition (resolve/close)
    HYPOTHESIS_ACTION = "hypothesis_action"  # Validate/refute/retire hypothesis
    EVIDENCE_NEED = "evidence_need"  # User-initiated action on a persistent EvidenceNeed (stays NOT_IMPLEMENTED until a frontend feature requires it)
    CONFIRMATION = "confirmation"  # Yes/No confirmation response
    GREETING = "greeting"  # Server-minted orientation (greeting / help / empty message); a client-sent value is re-derived from the text
    FILE_RECLASSIFICATION = "file_reclassification"  # Resolve classification_failed: re-run preprocessing on an UploadedFile under a user-chosen DataType
    SAVE_CHAT_DATA = "save_chat_data"  # Save system output the user typed into a chat message as submitted data, from the offer that names it (#1930)


class QueryIntent(BaseModel):
    """Structured intent metadata for programmatic query handling.

    Enables reliable intent detection without keyword matching.
    All queries must specify their intent type for proper routing.

    Design Reference: Intent-based routing eliminates ambiguity in pattern matching
    and provides single code path for all interactions (conversation history unified).
    """

    type: IntentType = Field(
        description="Intent type for routing - determines which handler processes this query"
    )

    # Additional intent-specific fields (vary by type)
    from_state: Optional[CaseState] = Field(
        default=None, description="For status_transition: source state (validation)"
    )
    to_state: Optional[CaseState] = Field(
        default=None,
        description="For status_transition: target state (REQUIRED for status_transition)",
    )
    user_confirmed: Optional[bool] = Field(
        default=None,
        description="User explicitly confirmed action via UI button/dialog",
    )
    hypothesis_id: Optional[str] = Field(
        default=None, description="For hypothesis_action: target hypothesis ID"
    )
    action: Optional[str] = Field(
        default=None, description="Action to perform: validate | refute | retire"
    )
    evidence_need_id: Optional[str] = Field(
        default=None,
        description=(
            "For evidence_need: target EvidenceNeed ID "
            "(format: ``eneed_xxxxxxxxxxxx``)."
        ),
    )
    confirmation_value: Optional[bool] = Field(
        default=None, description="For confirmation: yes/no value"
    )
    proposal_id: Optional[str] = Field(
        default=None,
        description=(
            "For confirmation: the offer this answer is for, as the card that "
            "carried it names it. A confirmation click is executed only when it "
            "names the offer standing when it arrives. For status_transition: "
            "the reopen key a 'Mark it resolved' card carries; a request to "
            "'resolved' is admitted only with the key of the resolution the "
            "user declined, while that decline stands, and it proposes the "
            "resolution for the user to confirm. Forward it as received."
        ),
    )
    file_id: Optional[str] = Field(
        default=None,
        description=(
            "For file_reclassification: target UploadedFile ID "
            "(format: ``file_xxxxxxxxxxxx``)."
        ),
    )
    data_type: Optional[str] = Field(
        default=None,
        description=(
            "For file_reclassification: target DataType enum value "
            "(e.g. 'logs_and_errors', 'structured_config')."
        ),
    )
    offer_id: Optional[str] = Field(
        default=None,
        description=(
            "For save_chat_data: the offer whose output is saved as submitted "
            "data (one pasted file; the turn then runs on it), as the card names "
            "it (format: ``cdo_xxxxxxxxxxxx``). Forward it as received. "
            "Re-submitting a corrected copy is the client's own action: it opens "
            "the data box holding the card's ``prefill`` and sends nothing."
        ),
    )

    @model_validator(mode="after")
    def validate_intent_fields(self):
        """Ensure required fields present for each intent type."""
        if self.type == IntentType.STATUS_TRANSITION:
            if not self.to_state:
                raise ValueError("to_state required for status_transition intent")
        elif self.type == IntentType.HYPOTHESIS_ACTION:
            if not self.hypothesis_id or not self.action:
                raise ValueError(
                    "hypothesis_id and action required for hypothesis_action intent"
                )
        elif self.type == IntentType.EVIDENCE_NEED:
            if not self.evidence_need_id:
                raise ValueError("evidence_need_id required for evidence_need intent")
        elif self.type == IntentType.CONFIRMATION:
            if self.confirmation_value is None:
                raise ValueError("confirmation_value required for confirmation intent")
        elif self.type == IntentType.FILE_RECLASSIFICATION:
            if not self.file_id or not self.data_type:
                raise ValueError(
                    "file_id and data_type required for file_reclassification intent"
                )
        elif self.type == IntentType.SAVE_CHAT_DATA:
            if not self.offer_id:
                raise ValueError("offer_id required for save_chat_data intent")
        return self


# ============================================================
# Unified Turn Response (v4.1)
# ============================================================


class AttachmentResult(BaseModel):
    """Result of preprocessing a single attachment.

    Post-010 strict evidence model: file uploads no longer create an
    Evidence row at intake — they create an UploadedFile row.
    ``file_id`` is the uploaded_files row identifier (frontend uses it
    to reference the attachment; Evidence rows that later reference
    this file via ``source_file_id`` are born during INVESTIGATING
    when the LLM extracts claim-anchored slices).
    """

    file_id: str = Field(
        description="UploadedFile row identifier for this attachment.",
    )
    filename: str
    file_size: int
    processing_status: str
    uploaded_at: str = Field(
        default="",
        description="ISO 8601 timestamp of when the attachment was processed",
    )
    source_type: str = Field(
        description=(
            "Data-type classification from preprocessing: logs | metrics | "
            "configuration | code | text | image"
        ),
    )
    upload_source: str = Field(
        default="file_upload",
        description="Input origin: file_upload | paste | page_capture | screenshot | agent_generated",
    )
    duplicate_of: Optional[str] = Field(
        default=None,
        description=(
            "If set, this attachment was a per-case content-hash duplicate "
            "of an earlier upload. No new UploadedFile was created; this "
            "field carries the existing file_id. Frontend should render a "
            "non-blocking toast."
        ),
    )
    duplicate_turn: Optional[int] = Field(
        default=None,
        description="Turn number where the original was uploaded (for toast text).",
    )


class SuggestedActionResponse(BaseModel):
    """A follow-up suggestion returned with agent responses."""

    label: str
    type: str  # "DECIDE" | "RUN" | "EVIDENCE" | "FREE_SPEECH"
    payload: Optional[str] = (
        None  # DECIDE: text a click sends; RUN: command a click copies
    )
    body: Optional[str] = None
    hints: Optional[List[str]] = None  # FREE_SPEECH: short framework tags
    intent: Optional[Dict[str, Any]] = (
        None  # QueryIntent metadata for deterministic routing
    )
    # #1930: the text a client puts in its data box when this choice is taken.
    # Set only on the "re-submit" choice of a chat-data offer: the blocks as
    # the user typed them, for the user to correct and send as data.
    prefill: Optional[str] = None
    # Phase 6: EVIDENCE-type suggestions derived from an open EvidenceNeed
    # carry the source need ID for frontend visual linkage (highlight /
    # dismiss / group). The engine resolves any same-turn ``new_index_N``
    # placeholders against ``metadata["evidence_needs_updated"]`` before
    # this field is populated; unresolvable refs are dropped silently.
    evidence_need_id: Optional[str] = None


class ProgressTransparencyInfo(BaseModel):
    """Progress transparency state for the current turn.

    When active, the investigation has stalled (N investigative turns
    without milestone progress) and the agent is surfacing what evidence
    is needed to advance. The frontend should visually highlight the
    pending milestone.

    See: docs/architecture/investigation-engine/progress-transparency.md
    """

    active: bool = Field(description="Whether transparent mode is active this turn")
    pending_milestone: Optional[str] = Field(
        default=None,
        description="Milestone that progress is stalled on (e.g., 'root_cause_identified')",
    )
    milestone_description: Optional[str] = Field(
        default=None,
        description="Human-readable description of what the pending milestone requires",
    )
    repair_type: Optional[str] = Field(
        default=None,
        description="Agent state repair pattern detected, if any: "
        "hypothesis_anchoring, hypothesis_deadlock, exhausted, "
        "fix_failure_cycle, action_loop",
    )
    verification_status: Optional[str] = Field(
        default=None,
        description="Engine-derived verification status this turn — the "
        "grounding × progress join (healthy | treatment_blocked | open | "
        "not_yet_productive | insufficient_evidence | restatement_held). Lets "
        "the frontend show the honest partial outcome (e.g. "
        "insufficient_evidence) alongside the stalled-milestone surfacing.",
    )
    cause_assurance: Optional[str] = Field(
        default=None,
        description="Engine-derived assurance grade behind the identified cause "
        "(no_root | mechanistic | confirmed). Lets the frontend label a "
        "lower-assurance conclusion — e.g. an identified-but-unconfirmed cause — "
        "instead of presenting every conclusion at equal certainty.",
    )


class TurnResponse(BaseModel):
    """Response for POST /cases/{id}/turns."""

    agent_response: str
    turn_number: int
    investigation_turn: Optional[int] = Field(
        None,
        description=(
            "How many of the case's turns so far were investigation work. "
            "turn_number is the message clock and advances on every exchange; "
            "this excludes out-of-band turns (small talk, trivia, questions "
            "about FaultMaven itself), which are answered outside the "
            "investigation and recorded as such (#1329). Every message, aside "
            "or not, is charged against the tenant's daily turn cap. Clients "
            "that display a turn counter should prefer this."
        ),
    )
    milestones_completed: List[str]
    case_state: CaseState
    progress_made: bool
    attachments_processed: List[AttachmentResult] = Field(default_factory=list)
    suggested_actions: List[SuggestedActionResponse] = Field(default_factory=list)
    progress_transparency: Optional[ProgressTransparencyInfo] = Field(
        default=None,
        description="Progress transparency state. Present when investigation "
        "has stalled and agent is surfacing milestone dependencies.",
    )
    cause_assurance: Optional[str] = Field(
        default=None,
        description="Engine-derived assurance grade behind the case's identified "
        "cause (no_root | mechanistic | confirmed), recomputed from the causal "
        "graph. Present whenever the case has stated a root cause. Lets a "
        "narration-only client (e.g. Slack) show the #572/INV-28 read-time label "
        "beside the cause claim carried in agent_response, rather than presenting "
        "every conclusion at equal certainty.",
    )
    cause_overclaim: Optional[bool] = Field(
        default=None,
        description="True when the case's conclusion claims 'verified' certainty "
        "while the assurance grade is below 'confirmed' (conclusion_overclaims "
        "seam). None when no cause is stated.",
    )
    sources: List[Source] = Field(
        default_factory=list,
        description="The runbook sections this turn's reply cites, each listed "
        "once. `metadata.trigger` says which search found it. `question`: the "
        "lookup for the user's own question about the knowledge base; what it "
        "showed is listed whether or not the reply used it. `kb_qa`: the "
        "model's own search. `symptom`: the engine's search for the problem "
        "statement, run on a turn that gives the model no search of its own. "
        "A `kb_qa` or `symptom` section is listed only when the reply says it "
        "drew on it, best-scored first, never one without a document id, and "
        "never one the lookup also found, which stays `question`. Turns stored "
        "by an earlier version can also hold `root_cause`, `symptom` sections "
        "the reply did not use, and `metadata.also_pushed`. "
        "Each entry carries the matched "
        "excerpt as `content`, the retrieval score as `confidence`, and the "
        "runbook's `document_id`/`title` under `metadata` so a client can link "
        "to it. Empty when the reply cites none. The turn "
        "retrieves with the case driver's knowledge; each excerpt is checked "
        "against the requester when returned, and one of a runbook the "
        "requester cannot open (no longer shared with them, or never was), or "
        "one with no `metadata.document_id`, is returned redacted: `type` and "
        "`new_this_turn` kept, `content` empty, `confidence` null, "
        'and `metadata` of only `{"access": "restricted", "runbook": n}`. '
        "`n` is an integer from 1, numbered by first appearance among this "
        "list's redacted entries and derived from nothing else, never the "
        "runbook's id: entries sharing `n` are sections of one runbook. "
        "Numbers are per list, so the same `n` in two responses says nothing "
        "about whether they are one runbook.",
    )


# ============================================================
# Messages and Conversation History
# ============================================================


class CaseMessage(BaseModel):
    """A single message in case conversation.

    Schema matches case-storage-design.md Section 4.7 (case_messages table).
    """

    message_id: str
    case_id: str
    turn_number: int
    role: str  # "user" | "assistant" | "system"
    content: str
    created_at: datetime = Field(
        description="Message creation time (matches SQL schema)"
    )

    # Optional fields
    author_id: Optional[str] = Field(None, description="User who created the message")
    token_count: Optional[int] = Field(None, description="Number of tokens in content")
    metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Per-turn detail. On an assistant row it also holds the turn's KB "
            "sources under `kb_sources`, which `GET .../messages` publishes as "
            "the typed `Message.sources` instead."
        ),
    )

    # Legacy/extension fields
    attachments: Optional[List[dict]] = None


class CaseConversationResponse(BaseModel):
    """Conversation history for a case."""

    case_id: str
    messages: List[CaseMessage]
    total_messages: int


# ============================================================
# Participants (for future collaboration features)
# ============================================================


class CaseParticipant(BaseModel):
    """Participant in a case (for future use)."""

    user_id: str
    role: str  # "owner", "collaborator", "viewer"
    added_at: datetime
    added_by: str


class AddParticipantRequest(BaseModel):
    """Request to add participant to case."""

    user_id: str
    role: str = Field(default="viewer", pattern="^(owner|collaborator|viewer)$")


# ============================================================
# Analytics and Metrics
# ============================================================


class CaseMetrics(BaseModel):
    """Metrics for a single case."""

    case_id: str
    total_turns: int
    time_to_resolution_minutes: Optional[int]
    evidence_collected: int
    hypotheses_tested: int
    milestones_completed: int
    stuck_turn_count: int


class OrganizationCaseMetrics(BaseModel):
    """Aggregate metrics for an organization."""

    organization_id: str
    total_cases: int
    active_cases: int
    resolved_cases: int
    stuck_cases: int
    avg_resolution_time_minutes: Optional[float]


# ============================================================
# Uploaded Files / Evidence API Models
# ============================================================


class UploadedFileMetadata(BaseModel):
    """Metadata for uploaded files (evidence) - List view."""

    file_id: str = Field(description="Evidence/File identifier")
    filename: str = Field(description="Original or generated filename")
    size_bytes: int = Field(description="File size in bytes", ge=0)
    size_display: str = Field(description="Human-readable size (e.g., '2.3 MB')")
    uploaded_at_turn: int = Field(description="Turn when file was uploaded", ge=0)
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `uploaded_at_turn` keeps its meaning as the message clock and is "
            "what anchors and jump-to-turn are keyed on, so ADDRESS a turn "
            "with that and DISPLAY this one. Null when the server predates "
            "the field."
        ),
    )
    uploaded_at: datetime = Field(description="Upload timestamp")
    source_type: str = Field(
        description="file_upload | paste | screenshot | page_injection | agent_generated"
    )
    analysis_status: str = Field(
        description="pending | processing | completed | failed"
    )
    summary: Optional[str] = Field(
        default=None, description="AI-generated summary (1-2 sentences)"
    )
    source_metadata: Optional[dict] = Field(
        default=None, description="Source origin metadata (e.g. page capture URL)"
    )

    @classmethod
    def from_uploaded_file(
        cls, uploaded_file, *, investigation_turn: Optional[int] = None
    ) -> "UploadedFileMetadata":
        """Convert UploadedFile model to UploadedFileMetadata.

        ``investigation_turn`` is passed IN rather than derived: the ordinal
        is a property of the parent case's turn history, which an
        ``UploadedFile`` does not carry. KEYWORD-ONLY: the subclass override
        takes ``case_id`` in the same positional slot, so a positional call
        written for one would land a string in the other's ordinal and fail
        validation inside a route. A caller without the case omits it
        and the row reads as "did not say" — the answer every client already
        handles for an older server — rather than falling back to the clock
        under the new name.
        """
        from faultmaven.modules.case.contracts import UploadedFile

        # Calculate human-readable size
        size_bytes = uploaded_file.size_bytes
        if size_bytes < 1024:
            size_display = f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            size_display = f"{size_bytes / 1024:.1f} KB"
        else:
            size_display = f"{size_bytes / (1024 * 1024):.1f} MB"

        return cls(
            file_id=uploaded_file.file_id,
            filename=uploaded_file.filename,  # Use actual filename
            size_bytes=size_bytes,
            size_display=size_display,
            uploaded_at_turn=uploaded_file.uploaded_at_turn,
            uploaded_at=uploaded_file.uploaded_at,
            source_type=uploaded_file.upload_source,
            analysis_status="completed",  # Always completed after preprocessing
            # summary is the case-scoped Evidence.summary, not on the upload
            # row anymore. Callers with case context can populate it via
            # case.find_evidence_for_file(...) (or by traversing case.evidence
            # for source_file_id == file_id) and pass it via a follow-up
            # field-level update.
            summary=None,
            source_metadata=None,
            investigation_turn=investigation_turn,
        )

    # `from_evidence` (legacy) was removed: it relied on the dropped
    # `evidence.content_size_bytes` and `evidence.collected_at`-as-
    # `uploaded_at` shim. Callers should always go through
    # `from_uploaded_file` now (Evidence and UploadedFile are distinct
    # entities post-redesign).


class HypothesisRelationship(BaseModel):
    """How a file relates to a hypothesis."""

    hypothesis_id: str
    hypothesis_description: str
    stance: str = Field(
        description="strongly_supports | supports | neutral | contradicts | strongly_contradicts | irrelevant"
    )
    reasoning: str


class TimelineEvent(BaseModel):
    """Timeline event extracted from file."""

    timestamp: datetime
    event: str


class FileAnalysis(BaseModel):
    """Detailed AI analysis of file."""

    key_findings: List[str] = Field(default_factory=list)
    timeline_events: List[TimelineEvent] = Field(default_factory=list)
    relevance: Optional[str] = None


class UploadedFileDetails(UploadedFileMetadata):
    """Detailed file information including analysis."""

    full_analysis: Optional[FileAnalysis] = Field(
        default=None, description="Detailed AI analysis"
    )
    hypothesis_relationships: Optional[List[HypothesisRelationship]] = Field(
        default=None,
        description="How this file relates to hypotheses (investigating phase only)",
    )

    @classmethod
    def from_uploaded_file(cls, uploaded_file, case_id: str) -> "UploadedFileDetails":
        """Convert UploadedFile to UploadedFileDetails (INQUIRY phase - no hypotheses yet)."""
        # Start with base metadata
        base = UploadedFileMetadata.from_uploaded_file(uploaded_file)

        # No file-level summary on the upload row anymore; key_findings
        # for the INQUIRY-phase response is just empty until analysis runs.
        # The case-scoped summary lives on the linked Evidence row.
        full_analysis = FileAnalysis(
            key_findings=[],
            relevance=None,  # No analysis yet in INQUIRY phase
        )

        return cls(
            **base.model_dump(),
            full_analysis=full_analysis,
            hypothesis_relationships=None,  # No hypotheses in INQUIRY phase
        )

    @classmethod
    def from_evidence(
        cls, evidence, case_id: str, hypotheses: Optional[dict] = None
    ) -> "UploadedFileDetails":
        """Convert Evidence to UploadedFileDetails with full analysis (INVESTIGATING phase)."""
        # Start with base metadata
        base = UploadedFileMetadata.from_evidence(evidence)

        # Build full analysis
        full_analysis = FileAnalysis(
            key_findings=[evidence.summary] if evidence.summary else [],
            relevance=evidence.analysis if evidence.analysis else None,
        )

        # Build hypothesis relationships if hypotheses provided
        hypothesis_relationships = None
        if hypotheses and evidence.primary_purpose:
            # Find hypotheses related to this evidence
            relationships = []
            for hyp_id, hypothesis in hypotheses.items():
                if not hasattr(hypothesis, "evidence_links"):
                    continue
                link = next(
                    (
                        l
                        for l in hypothesis.evidence_links
                        if l.evidence_id == evidence.evidence_id
                    ),
                    None,
                )
                if link is not None:
                    relationships.append(
                        HypothesisRelationship(
                            hypothesis_id=hyp_id,
                            hypothesis_description=hypothesis.statement,
                            stance=link.stance.value,
                            reasoning=link.reasoning,
                        )
                    )
            if relationships:
                hypothesis_relationships = relationships

        return cls(
            **base.model_dump(),
            full_analysis=full_analysis,
            hypothesis_relationships=hypothesis_relationships,
        )


class UploadedFilesList(BaseModel):
    """Paginated list of uploaded files."""

    files: List[UploadedFileMetadata]
    total_count: int = Field(description="Total number of files")
    limit: int
    offset: int


# ============================================================
# Evidence-to-File Linkage API Models (Phase 2)
# ============================================================


class DerivedEvidenceSummary(BaseModel):
    """Summary of evidence derived from an uploaded file."""

    evidence_id: str
    summary: str = Field(max_length=500)
    category: str = Field(
        description="SYMPTOM_EVIDENCE | CAUSAL_EVIDENCE | SYMPTOM_ABSENCE_EVIDENCE | CAUSAL_ABSENCE_EVIDENCE | OTHER"
    )
    collected_at_turn: int
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `collected_at_turn` keeps its meaning as the message clock and is "
            "what anchors and jump-to-turn are keyed on, so ADDRESS a turn "
            "with that and DISPLAY this one. Null when the server predates "
            "the field."
        ),
    )
    source_type: str = Field(
        description="LOGS | METRICS | CONFIGURATION | CODE | TEXT | IMAGE"
    )
    primary_purpose: Optional[str] = None
    related_hypothesis_ids: List[str] = Field(default_factory=list)


class UploadedFileDetailsResponse(BaseModel):
    """Detailed information about an uploaded file with evidence linkage."""

    file_id: str
    filename: str
    size_bytes: int
    size_display: str
    content_type: Optional[str] = Field(
        default=None, description="MIME type as reported on upload"
    )
    content_hash: Optional[str] = Field(
        default=None, description="SHA-256 of file contents (storage-backend dedup)"
    )
    uploaded_at_turn: int
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `uploaded_at_turn` keeps its meaning as the message clock and is "
            "what anchors and jump-to-turn are keyed on, so ADDRESS a turn "
            "with that and DISPLAY this one. Null when the server predates "
            "the field."
        ),
    )
    uploaded_at: datetime
    upload_source: str = Field(
        description="Provenance: file_upload | paste | screenshot | page_capture | agent_generated | conversion_source"
    )
    summary: Optional[str] = Field(
        default=None,
        description="File-level preprocessing summary, set by the ingestion pipeline.",
    )

    # Evidence linkage
    derived_evidence: List[DerivedEvidenceSummary] = Field(default_factory=list)
    evidence_count: int = Field(ge=0)


class UploadedFilesListResponse(BaseModel):
    """List of uploaded files with evidence counts."""

    case_id: str
    total_count: int
    files: List[UploadedFileMetadata]


class SourceFileReference(BaseModel):
    """Reference to source file that evidence was derived from."""

    file_id: str
    filename: str
    uploaded_at_turn: int
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `uploaded_at_turn` keeps its meaning as the message clock and is "
            "what anchors and jump-to-turn are keyed on, so ADDRESS a turn "
            "with that and DISPLAY this one. Null when the server predates "
            "the field."
        ),
    )


class RelatedHypothesis(BaseModel):
    """Hypothesis linked to this evidence."""

    hypothesis_id: str
    statement: str
    stance: str = Field(description="SUPPORTS | REFUTES | NEUTRAL")


class EvidenceDetailsResponse(BaseModel):
    """Detailed evidence information with source and hypothesis linkage."""

    evidence_id: str
    case_id: str
    summary: str = Field(max_length=500)
    category: str
    primary_purpose: str

    collected_at_turn: int
    investigation_turn: Optional[int] = Field(
        default=None,
        description=(
            "Which turn OF THE INVESTIGATION this row sits on "
            "(#1387/#1391): the message clock at that turn minus the "
            "out-of-band turns at or before it. An aside does not advance "
            "it. `collected_at_turn` keeps its meaning as the message clock and is "
            "what anchors and jump-to-turn are keyed on, so ADDRESS a turn "
            "with that and DISPLAY this one. Null when the server predates "
            "the field."
        ),
    )
    collected_at: datetime
    collected_by: str

    # Source file linkage
    source_file: Optional[SourceFileReference] = Field(
        None,
        description=(
            "Source file this evidence was derived from. NULL only on an "
            "inference the engine recorded (source_type=engine_inference); "
            "every other row is data the user submitted."
        ),
    )

    # Hypothesis linkage
    related_hypotheses: List[RelatedHypothesis] = Field(default_factory=list)

    # Content
    extract: Optional[str] = Field(
        default=None,
        description=(
            "Optional verbatim quote backing the summary. NULL when the "
            "LLM omitted it (the summary is self-contained)."
        ),
    )
    analysis: Optional[str] = None


class CaseEvidenceListResponse(BaseModel):
    """All evidence records for a case, each with source and hypothesis linkage."""

    case_id: str
    total_count: int
    evidence: List[EvidenceDetailsResponse]
