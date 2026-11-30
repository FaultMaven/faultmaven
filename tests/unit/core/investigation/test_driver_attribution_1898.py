"""Code that records an ACTOR records the actor, not the creator (ADR-020 D6).

Only the case's effective driver may submit a turn, so on any turn the driver
is who acted. Each site here used to read ``case.user_id`` — the creator — and
would have credited the creator with the driver's work once the two differ:

- evidence ``collected_by`` (``response_application``);
- the confirming user of a pending terminal transition, both on the engine's
  0b confirm (``transition_turns``) and on step 0 of
  ``check_automatic_transitions`` (``transitions``) — the action history's
  ``triggered_by``;
- the resolution view's ``solution_applied.applied_by``
  (``case_ui_adapter``), always the effective driver (#3140 S4c-3).

What stays with the creator (the runbook destination, the title sequence, the
active-case limit, the Slack auto-share, the billing stamp) is not exercised
here: those describe the case, not the act.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from faultmaven.modules.case.contracts import CaseState, EvidenceCategory
from tests.unit.core.investigation.test_cause_work_requires_verified_problem import (
    _DSU,
    _apply,
    _row,
)
from tests.unit.core.investigation.test_cause_work_requires_verified_problem import (
    _case as _verified_case,
)
from tests.unit.core.investigation.test_cause_work_requires_verified_problem import (
    _engine as _bare_engine,
)
from tests.unit.core.investigation.test_every_card_names_its_offer_1812 import (
    _engine,
    _pending,
)

pytestmark = [pytest.mark.unit]

CREATOR = "user_1812"
DRIVER = "user_driver_1898"


def _closed_by(case) -> str:
    closures = [a for a in case.action_history if a.to_state == CaseState.CLOSED]
    assert closures, "premise: the case closed"
    return closures[-1].triggered_by


async def test_a_confirmed_close_credits_the_driver_on_the_engine_confirm():
    case = _pending("closed")
    case.driver_id = DRIVER
    assert case.user_id == CREATOR

    await _engine().process_turn(
        case=case,
        user_message="Yes, close it.",
        intent_type="confirmation",
        intent_data={
            "value": True,
            "proposal_id": case.offer_record.open.proposal_id,
        },
        user_id=DRIVER,
        redaction_ctx=None,
    )

    assert case.state == CaseState.CLOSED
    assert _closed_by(case) == DRIVER


async def test_a_typed_yes_credits_the_driver_and_records_them_on_the_answer():
    """A bare typed "yes" at the gate: the close is credited to the effective
    driver, and the answer on the offer record names them (ruling 7)."""
    case = _pending("closed")
    case.driver_id = DRIVER

    await _engine().process_turn(
        case=case, user_message="yes", user_id=DRIVER, redaction_ctx=None
    )

    assert case.state == CaseState.CLOSED
    assert _closed_by(case) == DRIVER
    accepted = case.offer_record.answers[-1]
    assert (accepted.answer, accepted.via, accepted.answered_by) == (
        "accepted",
        "token",
        DRIVER,
    )


async def test_evidence_the_driver_supplies_is_collected_by_the_driver():
    from faultmaven.modules.case.contracts import ProblemStatus

    eng, case = _bare_engine(), _verified_case(ProblemStatus.VERIFIED)
    case.driver_id = DRIVER

    await _apply(
        eng,
        case,
        _DSU(evidence_to_add=[_row(EvidenceCategory.SYMPTOM_EVIDENCE, "d1")]),
    )

    assert [ev.collected_by for ev in case.evidence] == [DRIVER]


@pytest.mark.parametrize(
    "applied_by, expected",
    [(None, DRIVER), ("user_who_applied", DRIVER), ("none", DRIVER)],
    ids=[
        "an-unrecorded-applier-is-the-driver",
        # #3140 S4c-3 (ruling Q2): ``Solution.applied_at`` is never written in
        # production, so the view no longer reads a stamped row's applier.
        "a-stamped-solution-row-is-not-read",
        "no-applied-solution-is-the-driver",
    ],
)
def test_the_resolution_view_names_the_driver(applied_by, expected):
    from faultmaven.modules.case.contracts import Solution, SolutionType
    from faultmaven.modules.case.domain.services.case_ui_adapter import (
        transform_case_for_ui,
    )
    from tests.unit.modules.case.domain.services.test_case_ui_adapter import (
        _make_resolved_case,
    )

    solutions = (
        []
        if applied_by == "none"
        else [
            Solution(
                solution_type=SolutionType.CONFIG_CHANGE,
                title="Restore the checkout pool size",
                longterm_fix="Set max connections back to 50.",
                applied_at=datetime.now(UTC),
                applied_by=applied_by,
            )
        ]
    )
    case = _make_resolved_case(driver_id=DRIVER, solutions=solutions)
    assert case.user_id != DRIVER

    view = transform_case_for_ui(case)

    assert view.solution_applied.applied_by == expected
