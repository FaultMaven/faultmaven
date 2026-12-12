"""A close after a reported change and the problem gone says so (#3382).

Run B (``case_af71661f6c1d``): the root validated but its why stayed open, so
identification was held and the case could only close
(``closed_insufficient_evidence``). The user had carried out the fix (a
downgraded DIAGNOSTIC, reported done at T5) and the problem was checked gone
after it, yet the stored close said "Closed — not resolved; no fix was
confirmed to work" and "Resuming the investigation … can resolve this", and
never mentioned the change.

When the record holds no identification leg, a change the user reported
carrying out, and the problem's last observation since gone with nothing at
that turn present (``replies.changed_then_gone``), the closing line and the
closure summary state the change, its turn and the gone re-check, and that the
cause was not established. Copy only: the reason, the record and the API
contract are unchanged.
"""

import pytest

from faultmaven.core.investigation.narration.replies import (
    changed_then_gone,
    closure_statement,
)
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.modules.case.contracts import (
    CauseState,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    ProposedAction,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _identified_case,
    _recompute_at,
    _row,
)

pytestmark = pytest.mark.unit

_GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
_PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE
_LINE = (
    "A change was carried out (reported at turn 5) and the problem was checked "
    "gone at turn 6; how the state came to be was not established, so no root "
    "cause is recorded."
)


def _run_b(*, held=True, reported=True):
    """The root validated, its why open (held) or answered; the fix, M5
    downgraded, reported carried out at 5; the problem gone at 6."""
    case, root, _hyp = _identified_case()
    if held:
        root.metadata.clear()
        root.record_root_terminal(False, None, 3)
    _recompute_at(case, 5)
    assert (case.progress.cause_state == CauseState.IDENTIFIED) != held, "premise"
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="set ExecStart to the installed binary, reload, restart",
            proposed_in_turn=4,
            reported_done_in_turn=5 if reported else None,
            state="pending",
            downgrade_reason="M5: the cause is not established",
        )
    )
    case.evidence.append(
        _row("gone", _GONE, 6, "target health=up", rechecks=VERIFYING_ID)
    )
    case.current_turn = 6
    return case


def _closed(case):
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    closure = record.closure.model_copy(
        update={"reason": ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE}
    )
    return record.model_copy(update={"closure": closure})


def test_the_closing_line_states_the_change_and_the_problem_gone():
    record = _closed(_run_b())
    assert record.reported_change_turns == [5], "premise"
    statement = closure_statement(record)
    assert statement == f"Case closed — not resolved. {_LINE}"
    assert "no fix was confirmed" not in statement


async def test_the_closure_summary_says_it_and_never_resuming_can_resolve(monkeypatch):
    case = _run_b()
    record = _closed(case)
    monkeypatch.setattr(
        ReportGenerationService, "_terminal_record", staticmethod(lambda case: record)
    )
    summary = await ReportGenerationService()._generate_closure_summary(case, {})
    assert "a change was carried out and the problem was checked gone" in summary
    assert _LINE in summary
    assert "no fix was confirmed to work" not in summary
    assert "can resolve this" not in summary
    assert "start from what re-created the state" in summary


def test_the_problem_seen_again_keeps_the_ordinary_close():
    case = _run_b()
    case.evidence.append(_row("again", _PRESENT, 7, "503s", rechecks=VERIFYING_ID))
    case.current_turn = 7
    record = _closed(case)
    assert (
        changed_then_gone(
            record.closure.reason,
            record.cause.identification_leg,
            record.reported_change_turns,
            record.problem,
        )
        is None
    )
    assert "A change was carried out" not in closure_statement(record)


def test_present_and_gone_at_the_same_turn_is_not_gone():
    case = _run_b()
    case.evidence.append(_row("again", _PRESENT, 6, "503s", rechecks=VERIFYING_ID))
    assert "A change was carried out" not in closure_statement(_closed(case))


def test_no_reported_change_keeps_the_ordinary_close():
    assert "A change was carried out" not in closure_statement(
        _closed(_run_b(reported=False))
    )


def test_an_identified_cause_keeps_its_own_close():
    """#2419's shape (a cause on record, no fix confirmed) is its own line."""
    statement = closure_statement(_closed(_run_b(held=False)))
    assert "A change was carried out" not in statement
