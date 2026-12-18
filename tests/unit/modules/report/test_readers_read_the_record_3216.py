"""The report, its causal map and the ``/ui`` response read the cause's grade,
and every reader of ``executed_actions`` the accepted mitigations, off the
outcome record (#3216 S6b, stage S6 of #2615).

The round condition: what each reader returns for a record below the current
shape, set by ``None`` on a shape-11 record (never by lowering the shape), and
with no record, as ruled. No grade: the report's note reads
``_Assurance: not recorded for this case._``, logged and counted when a record
exists (no record is counted once, by ``_terminal_record``), and the map is
omitted; ``/ui`` publishes ``unrecorded`` with no overclaim. No mitigation
ids: no mitigation ran, the attempts still did, and the report counts the
read once. The cases are the report corpus (``report_outcome_cases_3140``),
built through the real write paths. No live LLM.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from faultmaven.core.investigation import lifecycle_metrics
from faultmaven.modules.case.contracts import (
    AttemptOutcome,
    CaseOutcome,
    InvestigationActionType,
    ProposedAction,
    Solution,
    SolutionType,
    WritePoint,
    executed_actions,
)
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from faultmaven.modules.knowledge.domain.models.conversion import (
    CaseConversionRequest,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.modules.report import report_outcome_cases_3140 as corpus
from tests.unit.modules.report.test_report_reads_outcome_3140 import _case, _Counted

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[4]
_NOTE = "_Assurance: not recorded for this case._\n"
_MAP = "## Causal Map"


def _counted(monkeypatch) -> _Counted:
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    return counter


def _no_grade(case):
    """``case`` with a shape-11 record that holds no grade."""
    record = case.progress.outcome
    assert record.shape == 11, "premise: the current shape"
    record.cause = record.cause.model_copy(update={"grade": None, "overclaims": None})
    return case


def _under_the_cause(report: str, case) -> bool:
    """The note directly under the Root Cause section's cause."""
    cause = case.root_cause_conclusion.root_cause
    return f"## Root Cause\n\n{cause}\n\n{_NOTE}" in report


def _ui_grade(case) -> tuple:
    root_cause = transform_case_for_ui(case).root_cause
    return root_cause.cause_assurance, root_cause.cause_overclaim


# ---------------------------------------------------------------------------
# The grade: the report's note, its map and the /ui response
# ---------------------------------------------------------------------------


def test_a_record_without_a_grade_states_it_unrecorded(monkeypatch):
    case = _case("resolved_two_roots_2500")
    counter = _counted(monkeypatch)
    full = corpus.render(case)["report"]
    assert _MAP in full and "Assurance:" not in full, "premise: CONFIRMED, a map"
    assert _ui_grade(case) == ("confirmed", False)
    assert counter.at == []

    report = corpus.render(_no_grade(case))["report"]

    assert _under_the_cause(report, case)
    assert _MAP not in report
    assert counter.at == [WritePoint.READ]
    assert _ui_grade(case) == ("unrecorded", False)


def test_with_no_record_the_note_is_unrecorded_and_counted_once(monkeypatch):
    case = _case("unread_resolved_no_record")
    assert case.progress.outcome is None and case.root_cause_conclusion
    counter = _counted(monkeypatch)

    report = corpus.render(case)["report"]

    assert _under_the_cause(report, case)
    assert _MAP not in report
    assert counter.at == [WritePoint.READ], "``_terminal_record``'s, alone"
    assert _ui_grade(case) == ("unrecorded", False)


def test_the_ui_reads_no_record_folded_under_another_state():
    """The record of a fold that raised at the close: folded open."""
    case = _case("unread_declined_raised_fold")
    record = case.progress.outcome
    assert record.cause.grade is not None and record.folded_under != case.state
    assert _ui_grade(case) == ("unrecorded", False)


# ---------------------------------------------------------------------------
# The accepted mitigations
# ---------------------------------------------------------------------------


def _action(kind, state: str = "accepted") -> ProposedAction:
    return ProposedAction(
        case_id="case_m",
        action_type=kind,
        description=f"{kind.value} {state}",
        proposed_in_turn=1,
        state=state,
    )


def test_executed_actions_reads_the_mitigations_the_record_holds():
    """An accepted MITIGATION whose id the record holds ran; one it does not
    hold (a fold before its acceptance) or ids None did not. An accepted
    SOLUTION ran by its attempt, whatever the ids."""
    held, unheld, fix = (
        _action(InvestigationActionType.MITIGATION),
        _action(InvestigationActionType.MITIGATION),
        _action(InvestigationActionType.SOLUTION),
    )
    pending = _action(InvestigationActionType.MITIGATION, "pending")
    actions = [held, unheld, fix, pending]

    def ran(ids) -> list:
        record = CaseOutcome.model_construct(
            attempts=[AttemptOutcome(action_id=fix.action_id)],
            accepted_mitigation_ids=ids,
        )
        return executed_actions(record, actions)

    assert ran([held.action_id, pending.action_id]) == [held, fix]
    assert ran([]) == [fix]
    assert ran(None) == [fix]
    assert executed_actions(None, actions) == []


def _no_ids(case):
    case.progress.outcome.accepted_mitigation_ids = None
    return case


def test_the_report_lists_no_mitigation_without_ids_and_counts_once(monkeypatch):
    case = _case("resolved_mitigated")
    (mitigation,) = case.proposed_actions
    entries = ReportGenerationService._fix_entries(case, case.progress.outcome)
    assert [a for a, _ in entries.applied] == [mitigation] and entries.mitigated
    counter = _counted(monkeypatch)

    _no_ids(case)
    entries = ReportGenerationService._fix_entries(case, case.progress.outcome)
    report = corpus.render(case)["report"]

    assert entries.applied == [] and not entries.mitigated
    assert "## Solution Applied" not in report
    assert counter.at == [WritePoint.READ] * 2, "one per call: the entries, the report"


def test_without_ids_the_attempts_still_list():
    """The report's Solution Applied and the UI's executed fix."""
    case = _case("resolved_applied")
    want = corpus.render(case)["report"], transform_case_for_ui(case)
    assert corpus.FIX in want[0].split("## Solution Applied")[1], "premise"

    _no_ids(case)

    assert corpus.render(case)["report"] == want[0]
    got = transform_case_for_ui(case).solution_applied.description
    assert (
        got
        == want[1].solution_applied.description
        != ("No fix was recorded as executed.")
    )


def test_the_harvest_reads_a_mitigation_the_record_does_not_hold_as_proposed():
    """``CaseConversionRequest.from_case``: applied while the record holds
    its id; proposed with ids None, or ids a fold wrote before it was
    accepted."""
    case = _case("resolved_mitigated")
    (mitigation,) = case.proposed_actions
    case.solutions = [
        Solution(
            solution_type=SolutionType.WORKAROUND,
            title="Stop-gap",
            immediate_action=mitigation.description,
            commands=list(mitigation.commands),
        )
    ]
    record = case.progress.outcome
    applied = CaseConversionRequest.from_case(case)
    assert applied.applied_solutions and not applied.proposed_solutions

    for ids in (None, []):
        record.accepted_mitigation_ids = ids
        request = CaseConversionRequest.from_case(case)
        assert not request.applied_solutions
        (block,) = request.proposed_solutions
        assert block.startswith("Outcome: proposed")


# ---------------------------------------------------------------------------
# The graph queries' leaf (critique amendment 1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module",
    [
        "faultmaven.core.investigation.root_position",
        "faultmaven.core.investigation.cause_assurance",
        "faultmaven.core.investigation.causal_map",
    ],
)
def test_a_cold_import_succeeds(module):
    """Each module imported first, in a fresh interpreter: no import cycle."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
