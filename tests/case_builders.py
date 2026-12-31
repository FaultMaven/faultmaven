"""Shared ``Case`` builders for unit tests (#2171).

Plain keyword-only functions with no hidden state: every call builds fresh
objects, and a sub-object a caller passes in is copied before a builder sets
anything on it. A test file's own ``_case()`` helper calls one of these with
the values that make its case its own.

- :func:`make_case` builds a ``Case`` from the fields given.
- :func:`inquiry_case` is a ``make_case`` in INQUIRY.
- :func:`investigating_case` confirms the problem statement and builds the case
  in INVESTIGATING.
- :func:`with_open_offer` opens a resolve or close offer on a case.
- :func:`with_declined_offer` opens one and records the user's decline of it.

Any keyword a signature does not name is a ``Case`` field, passed to the
constructor as given.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from faultmaven.modules.case.contracts import (
    AnswerKind,
    AnswerVia,
    CaseState,
    InquiryData,
    MessageRowKind,
    Offer,
    OfferAnswer,
    OfferBasis,
    OfferKind,
    ProblemStatus,
    ProblemVerification,
    append_message_row,
)
from faultmaven.modules.case.domain.models.case import Case


def make_case(
    *,
    user_id: Optional[str] = "u",
    enterprise_id: str = "o",
    title: str = "t",
    **fields: Any,
) -> Case:
    """A ``Case`` with ``fields``; ``Case`` mints the ``case_id`` unless one
    is given."""
    return Case(user_id=user_id, enterprise_id=enterprise_id, title=title, **fields)


def _own_inquiry(fields: dict[str, Any]) -> Optional[InquiryData]:
    given = fields.pop("inquiry", None)
    return None if given is None else given.model_copy(deep=True)


def inquiry_case(*, statement: Optional[str] = None, **fields: Any) -> Case:
    """A case in INQUIRY. ``statement`` is proposed (not confirmed) on the
    case's inquiry after construction."""
    inquiry = _own_inquiry(fields)
    if inquiry is not None:
        fields["inquiry"] = inquiry
    case = make_case(state=CaseState.INQUIRY, **fields)
    if statement is not None:
        case.inquiry.proposed_problem_statement = statement
    return case


def _confirm(
    inquiry: InquiryData,
    statement: Optional[str],
    confirmed_at: Optional[datetime],
    description: str,
) -> None:
    """Confirm ``statement``, else the statement already proposed, else the
    case's ``description``: production copies the confirmed statement into the
    description. ``InquiryData`` refuses a confirmed statement that is empty."""
    if statement is not None:
        inquiry.proposed_problem_statement = statement
    elif not inquiry.proposed_problem_statement:
        inquiry.proposed_problem_statement = description
    if not inquiry.proposed_problem_statement:
        raise ValueError(
            "a confirmed problem statement needs a statement or description"
        )
    inquiry.problem_statement_confirmed = True
    if confirmed_at is not None:
        inquiry.problem_statement_confirmed_at = confirmed_at
    elif inquiry.problem_statement_confirmed_at is None:
        inquiry.problem_statement_confirmed_at = datetime.now(timezone.utc)


def investigating_case(
    *,
    statement: Optional[str] = None,
    confirmed_at: Optional[datetime] = None,
    confirm_after_build: bool = False,
    symptom: Optional[str] = None,
    severity: Optional[str] = "HIGH",
    temporal_state: Optional[str] = None,
    urgency: Optional[str] = None,
    problem_status: Optional[ProblemStatus] = None,
    description: str = "d",
    state: CaseState = CaseState.INVESTIGATING,
    **fields: Any,
) -> Case:
    """A case whose problem statement is confirmed, in ``state``.

    ``statement`` becomes the proposed statement (the one the inquiry already
    proposes, else ``description``, when not given) and ``confirmed_at`` the
    confirmation time (now, unless given or already set). The statement is
    confirmed on the inquiry before the case is built, so the confirmation
    precedes the case's own timestamps. With ``confirm_after_build`` the case
    is built in INQUIRY first, then confirmed and moved to INVESTIGATING, the
    way Gate 1 moves a live case; any other ``state`` is refused.

    ``symptom`` builds the ``problem_verification``, with ``severity``,
    ``temporal_state`` and ``urgency`` (its ``urgency_level``).
    ``problem_status`` is set on the case's progress after construction.
    """
    if symptom is not None:
        given = {"temporal_state": temporal_state, "urgency_level": urgency}
        fields["problem_verification"] = ProblemVerification(
            symptom_statement=symptom,
            severity=severity,
            **{name: value for name, value in given.items() if value is not None},
        )
    if confirm_after_build and state is not CaseState.INVESTIGATING:
        raise ValueError("confirm_after_build moves the case to INVESTIGATING only")
    inquiry = _own_inquiry(fields)
    if confirm_after_build:
        if inquiry is not None:
            fields["inquiry"] = inquiry
        case = make_case(description=description, **fields)
        _confirm(case.inquiry, statement, confirmed_at, description)
        case.state = state
    else:
        inquiry = InquiryData() if inquiry is None else inquiry
        _confirm(inquiry, statement, confirmed_at, description)
        case = make_case(
            description=description, state=state, inquiry=inquiry, **fields
        )
    if problem_status is not None:
        case.progress.problem_status = problem_status
    return case


#: A user message reporting a fix as carried out: what a declaration of
#: ``previous_message`` quotes (#3652).
FIX_REPORT = "I've applied the fix you suggested, output below"


#: A user message that reports no fix: the one after ``FIX_REPORT``, when the
#: fix is dated back to that report (#2427).
AFTER_THE_REPORT = "Here is the check you asked for."


def user_said(case: Case, turn: int, text: str = FIX_REPORT) -> None:
    """Write the user's message of ``turn``, unless the case holds one."""
    if turn >= 1 and not any(
        m["turn_number"] == turn and m["role"] == "user" for m in case.messages
    ):
        append_message_row(case, MessageRowKind.USER_TURN, text, turn_number=turn)


def with_open_offer(
    case: Case,
    *,
    kind: str = "resolve",
    basis: str = "model",
    summary: str = "Shall I?",
) -> Offer:
    """Open a ``kind`` offer ("resolve" or "close") on ``case`` as ``basis``
    opens it, through the record's writer, and return it. A close offer's
    ``closure_reason`` derives from the case as it stands. Refuses (an
    ``AssertionError``) when a standing decline binds the offer."""
    from faultmaven.core.investigation.terminal_transitions import (
        open_disposition_offer,
    )

    record = open_disposition_offer(
        case, kind=OfferKind(kind), basis=OfferBasis(basis), summary=summary
    )
    assert record is not None, f"a standing decline binds a {basis} {kind} offer"
    case.offer_record = record
    return record.open


def with_declined_offer(
    case: Case, *, kind: str = "resolve", basis: str = "backstop"
) -> OfferAnswer:
    """Open a ``kind`` offer as ``basis`` opens it and record the user's
    decline of it, as a "Not yet" click records it, against the case as it
    stands. Returns the answer."""
    from faultmaven.core.investigation.offers import answer_offer

    offer = with_open_offer(case, kind=kind, basis=basis)
    case.offer_record = answer_offer(
        case,
        proposal_id=offer.proposal_id,
        answer=AnswerKind.DECLINED,
        via=AnswerVia.CLICK,
    )
    return case.offer_record.answers[-1]
