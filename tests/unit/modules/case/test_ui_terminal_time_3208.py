"""A terminal case's ``/ui`` terminal time is ``resolved_at``, else
``closed_at`` (#3208, ruling of 2026-12-01).

``closed_at`` is required on every RESOLVED and CLOSED case and
``resolved_at`` exists only on a RESOLVED one, so a CLOSED case's duration
runs to its close and its published terminal time is the close, stable under
a later update (a driver handoff after the close). A RESOLVED case's
response is what ``main`` returned on the same input
(``ui_resolved_main_3208.json``, captured at 7435bb114 by
``transform_case_for_ui(terminal_case(CaseState.RESOLVED)).model_dump_json(indent=2)``
and a final newline).
"""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)

pytestmark = pytest.mark.unit

CREATED = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
RESOLVED = datetime(2026, 11, 30, 11, 30, tzinfo=timezone.utc)
CLOSED = datetime(2026, 11, 30, 11, 45, tzinfo=timezone.utc)
#: After the close, as a driver handoff leaves it.
UPDATED = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def terminal_case(state: CaseState) -> Case:
    """A terminal case with fixed ids and times, its last update after its
    close."""
    case = Case(
        case_id="case_3208000000a1",
        user_id="test-user",
        enterprise_id="test-org",
        title="DNS resolution failing",
        description="Production DNS failing",
    )
    case.inquiry.proposed_problem_statement = "DNS resolution failing on prod"
    case.inquiry.problem_statement_confirmed = True
    # Set together, past the validators that each read one field at a time.
    for name, value in {
        "state": state,
        "created_at": CREATED,
        "updated_at": UPDATED,
        "last_activity_at": UPDATED,
        "closed_at": CLOSED,
        "resolved_at": RESOLVED if state == CaseState.RESOLVED else None,
        "closure_reason": (
            None if state == CaseState.RESOLVED else "closed_insufficient_evidence"
        ),
    }.items():
        object.__setattr__(case, name, value)
    return case


def test_a_closed_case_ends_at_its_close():
    view = transform_case_for_ui(terminal_case(CaseState.CLOSED))
    assert view.resolved_at == CLOSED
    assert view.solution_applied.applied_at == CLOSED
    assert view.resolution_summary.total_duration_minutes == 165


def test_a_resolved_case_reads_as_main_did():
    """But for the grade: the case holds no record, so ``unrecorded`` where
    ``main`` graded the graph (#3216 S6b, ruled)."""
    main = (Path(__file__).parent / "ui_resolved_main_3208.json").read_text()
    grade = '"cause_assurance": "{}"'
    want = main.replace(grade.format("no_root"), grade.format("unrecorded"))
    assert want.count(grade.format("unrecorded")) == 1, "premise: one grade"
    view = transform_case_for_ui(terminal_case(CaseState.RESOLVED))
    assert view.model_dump_json(indent=2) + "\n" == want
    assert view.resolved_at == view.solution_applied.applied_at == RESOLVED, "premise"
    assert view.resolution_summary.total_duration_minutes == 150, "premise"
