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
cause was not established. The API contract and the reason are unchanged.

The gone check is dated by the first check of the trailing run of gone
observations (``ProblemOutcome.gone_run_turns``, record shape 10, which any
symptom reading ends), not by the last one: the re-opened Run B
(``case_5bb00e895e2a``) said "checked gone at turn 21" of a problem first seen
gone at turn 7. A check before the report, or in its turn, is stated so. The
reason's label claims nothing a case of it contradicts ("Closed — not
resolved").
"""

import pytest

from faultmaven.core.investigation.cause_assurance import (
    SUBJECT_UNBOUND,
    subject_index,
)
from faultmaven.core.investigation.narration.replies import (
    changed_then_gone,
    closure_statement,
)
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.modules.case.contracts import (
    CLOSURE_REASON_LABELS,
    CauseState,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation.bound_rows import hold_by_mechanism
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _UNNAMED,
    VERIFYING_ID,
    _identified_case,
    _recompute_at,
    _row,
)

pytestmark = pytest.mark.unit

_GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
_PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE
_LINE = (
    "The user reported carrying out an action at turn 5, and the problem was "
    "checked gone at turn 6; no root cause was established."
)


def _run_b(*, held=True, reported=True):
    """The root validated, its why open (held) or answered; the fix, M5
    downgraded, reported carried out at 5; the problem gone at 6."""
    case, root, _hyp = _identified_case()
    if held:
        root.metadata.clear()
        hold_by_mechanism(case, root, turn=3)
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
    assert "fix" not in statement.lower(), "claims no fix, no causation"


async def test_the_closure_summary_says_it_and_never_resuming_can_resolve(monkeypatch):
    case = _run_b()
    record = _closed(case)
    monkeypatch.setattr(
        ReportGenerationService, "_terminal_record", staticmethod(lambda case: record)
    )
    summary = await ReportGenerationService()._generate_closure_summary(case, {})
    # The label stays the reason's table entry, the one the API states; the
    # Data Boundary and the Recommendation say what happened.
    assert CLOSURE_REASON_LABELS[ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE] in summary
    assert _LINE in summary
    # Beside the gone check, the label claims no fix outcome (Run B's
    # "no fix was confirmed to work").
    assert "no fix was confirmed" not in summary
    assert "can resolve this" not in summary
    assert "start from the action reported carried out" in summary


def test_the_problem_seen_again_keeps_the_ordinary_close():
    case = _run_b()
    case.evidence.append(_row("again", _PRESENT, 7, "503s", rechecks=VERIFYING_ID))
    case.current_turn = 7
    record = _closed(case)
    assert changed_then_gone(record.closure.reason, record) is None
    assert "reported carrying out an action" not in closure_statement(record)


def test_present_and_gone_at_the_same_turn_is_not_gone():
    case = _run_b()
    case.evidence.append(_row("again", _PRESENT, 6, "503s", rechecks=VERIFYING_ID))
    assert "reported carrying out an action" not in closure_statement(_closed(case))


def test_no_reported_change_keeps_the_ordinary_close():
    assert "reported carrying out an action" not in closure_statement(
        _closed(_run_b(reported=False))
    )


def test_an_identified_cause_keeps_its_own_close():
    """#2419's shape (a cause on record, no fix confirmed) is its own line."""
    statement = closure_statement(_closed(_run_b(held=False)))
    assert "reported carrying out an action" not in statement


def test_the_latest_report_before_the_gone_reading_is_cited():
    """Reports at 2 and 5, the problem gone at 6: the action nearest the gone
    reading is named, never an earlier one a later reading outlived."""
    case = _run_b()
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="restart the exporter",
            proposed_in_turn=1,
            reported_done_in_turn=2,
            state="pending",
            downgrade_reason="M5: the cause is not established",
        )
    )
    record = _closed(case)
    assert sorted(record.reported_change_turns) == [2, 5], "premise"
    assert "an action at turn 5" in closure_statement(record)


def test_a_problem_never_verified_keeps_the_ordinary_close():
    """ "Checked gone" presumes a problem the record established."""
    case = _run_b()
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    assert "reported carrying out an action" not in closure_statement(_closed(case))


def _gone_at(case, *turns):
    for turn in turns:
        case.evidence.append(
            _row(f"gone{turn}", _GONE, turn, "target health=up", rechecks=VERIFYING_ID)
        )
    case.current_turn = max(case.current_turn, *turns)
    return case


def test_later_gone_checks_keep_the_first_date():
    """Run B re-opened: gone at 6, again at 7 and 9. The check is dated 6,
    with the later ones stated, never "checked gone at turn 9"."""
    record = _closed(_gone_at(_run_b(), 7, 9))
    assert record.problem.gone_run_turns[-3:] == [6, 7, 9], "premise"
    assert closure_statement(record) == (
        "Case closed — not resolved. The user reported carrying out an action "
        "at turn 5, and the problem was checked gone at turn 6 and at every "
        "check since, through turn 9; no root cause was established."
    )


def test_a_present_reading_restarts_the_run():
    """Gone at 6, present at 7, gone at 8: only 8 has nothing present since."""
    case = _run_b()
    case.evidence.append(_row("again", _PRESENT, 7, "503s", rechecks=VERIFYING_ID))
    record = _closed(_gone_at(case, 8))
    assert record.problem.gone_run_turns == [8]
    assert "checked gone at turn 8; no root cause" in closure_statement(record)


def _reported_at(case, turn, label="restart the exporter"):
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description=label,
            proposed_in_turn=1,
            reported_done_in_turn=turn,
            state="pending",
            downgrade_reason="M5: the cause is not established",
        )
    )
    return case


def test_a_run_begun_before_the_report_says_so():
    """Gone at 4, the report at 5, gone at 6 and 7: the record shows the
    problem gone before the report, and the sentence says so, never dating
    the check from the report on."""
    record = _closed(_gone_at(_run_b(), 4, 7))
    assert record.problem.gone_run_turns[-3:] == [4, 6, 7], "premise"
    assert closure_statement(record).endswith(
        "action at turn 5, and the problem was checked gone at turn 4, before "
        "that report, and at every check since, through turn 7; no root cause "
        "was established."
    )


def test_the_report_named_is_the_latest_before_the_first_gone_check():
    """Reports at 3 and 5, gone at 4, 6 and 7: the report at 3 precedes the
    first gone check, so it is the one named; never "gone at 4, before the
    report at 5", which would hide it."""
    record = _closed(_reported_at(_gone_at(_run_b(), 4, 7), 3))
    assert sorted(record.reported_change_turns) == [3, 5], "premise"
    assert closure_statement(record).endswith(
        "action at turn 3, and the problem was checked gone at turn 4 and at "
        "every check since, through turn 7; no root cause was established."
    )


def test_a_gone_check_in_the_reports_turn_is_named_so():
    """The report and a gone row at 5, gone again at 6: one turn does not
    order the reading and the change, so the sentence says only that they
    share it."""
    record = _closed(_gone_at(_run_b(), 5))
    assert closure_statement(record).endswith(
        "action at turn 5, and the problem was checked gone at turn 5, the turn "
        "of that report, and at every check since, through turn 6; no root "
        "cause was established."
    )


def test_a_later_symptom_reading_after_the_last_gone_check_drops_the_shape():
    """Gone at 6, a symptom row bound to nothing at 7, nothing bound after
    it: the run is empty, so the close states no gone check at all."""
    case = _run_b()
    case.evidence.append(_row("later", _PRESENT, 7, "503s", rechecks=_UNNAMED))
    case.current_turn = 7
    record = _closed(case)
    assert record.problem.last_observed_gone_row_id, "premise: 6 is the last bound"
    assert record.problem.gone_run_turns == []
    assert changed_then_gone(record.closure.reason, record) is None
    assert "reported carrying out an action" not in closure_statement(record)


def test_a_record_older_than_the_run_dates_by_the_last_check():
    """A shape-9 record holds no run: its last observation dates the check,
    with no "every check since" it cannot back."""
    record = _closed(_gone_at(_run_b(), 9)).model_copy(update={"shape": 9})
    assert closure_statement(record).endswith(
        "checked gone at turn 9; no root cause was established."
    )


def test_the_label_claims_only_what_every_case_of_the_reason_holds():
    assert (
        CLOSURE_REASON_LABELS[ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE]
        == "Closed — not resolved"
    )


def test_an_unbound_symptom_reading_ends_the_run_too():
    """Gone at 6, a symptom row at 7 bound to nothing, gone at 8: the case
    holds a reading of the problem present at 7, so the check is dated 8 and
    no "every check since" spans it."""
    case = _run_b()
    unbound = _row("unbound", _PRESENT, 7, "503s", rechecks=_UNNAMED)
    case.evidence.append(unbound)
    assert subject_index(case).subject(unbound) == SUBJECT_UNBOUND, "premise"
    record = _closed(_gone_at(case, 8))
    assert record.problem.gone_run_turns == [8]
    assert closure_statement(record) == (
        "Case closed — not resolved. The user reported carrying out an action "
        "at turn 5, and the problem was checked gone at turn 8; no root cause "
        "was established."
    )
