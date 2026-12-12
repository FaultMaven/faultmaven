"""Once a change was carried out and the problem re-checked gone, the held
root's stall text stops pushing for provenance (#3382, Run B).

In ``case_af71661f6c1d`` the root validated with its why open. The user
carried out the fix (an M5-downgraded DIAGNOSTIC, reported done at T5) and
the problem was checked gone (T6, T8), yet the ``root_cause_identified``
stall text kept asking how the state came to be until the reply limit.

Once a change the user reported carrying out (targeting the root or naming
no target) is followed by the verified problem's last observation gone, the
text offers the verdict's routes instead: ``true`` citing a row that shows
how the state came to be, a re-root onto a mechanism, or stop asking and
offer to close with the change documented. It reads the honest close's one
core (``reported_then_gone``) over the same inputs, so the notice holds on
the turn the close's shape does.
"""

import pytest

from faultmaven.core.investigation.cause_assurance import subject_index
from faultmaven.core.investigation.narration.replies import changed_then_gone
from faultmaven.core.investigation.outcome import (
    compute_case_outcome,
    problem_last_observation,
)
from faultmaven.core.investigation.progress_monitor import (
    CHANGED_THEN_GONE_ROUTES,
    ProgressMonitor,
    _changed_then_gone_for,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    WritePoint,
    reported_then_gone,
    unregistered_reported_changes,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _identified_case,
    _recompute_at,
    _row,
)

pytestmark = pytest.mark.unit

_STALL = "root_cause_identified"
_PUSH = "re-send root_is_terminal true"


def _held(targets=()):
    """The root validated with its why open (``False``); the fix, M5
    downgraded, reported carried out at 5."""
    case, root, _hyp = _identified_case()
    root.metadata.clear()
    root.record_root_terminal(False, None, 3)
    _recompute_at(case, 5)
    assert case.progress.cause_state == CauseState.CANDIDATES, "premise: held"
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="set ExecStart to the installed binary, reload, restart",
            proposed_in_turn=4,
            reported_done_in_turn=5,
            state="pending",
            target_ids=list(targets),
            downgrade_reason="M5: the cause is not established",
        )
    )
    return case, root


def _gone(case, turn):
    case.evidence.append(
        _row(
            f"gone{turn}",
            EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
            turn,
            "health=up",
            rechecks=VERIFYING_ID,
        )
    )
    case.current_turn = turn


def _text(case):
    return ProgressMonitor._held_open_pending_text(case, _STALL)


def test_the_push_stops_once_the_problem_is_checked_gone_after_the_change():
    case, _root = _held()
    assert _PUSH in _text(case), "before: the provenance push"
    _gone(case, 6)
    text = _text(case)
    assert text == CHANGED_THEN_GONE_ROUTES
    assert _PUSH not in text
    assert "set root_is_terminal true citing it" in text
    assert "offer to close with the change documented" in text


def test_the_problem_present_at_the_last_turn_keeps_the_push():
    case, _root = _held()
    _gone(case, 6)
    case.evidence.append(
        _row(
            "again", EvidenceCategory.SYMPTOM_EVIDENCE, 6, "503s", rechecks=VERIFYING_ID
        )
    )
    assert _PUSH in _text(case)


def test_a_change_of_another_root_keeps_the_push():
    case, _root = _held(targets=["cn_000000000other"])
    _gone(case, 6)
    assert _PUSH in _text(case)


def test_a_change_naming_this_root_moves_it():
    case, root = _held(targets=[root_id := "cn_000000001927"])
    assert root.node_id == root_id
    _gone(case, 6)
    assert _text(case) == CHANGED_THEN_GONE_ROUTES


def test_an_unverified_problem_keeps_the_push():
    case, root = _held()
    _gone(case, 6)
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    assert not _changed_then_gone_for(case, root)


def test_the_notice_and_the_close_read_one_core_on_the_same_turn():
    """The live notice and the honest close agree on the fixture."""
    case, root = _held()
    _gone(case, 6)
    turn, gone, present = problem_last_observation(case, subject_index(case))
    live = reported_then_gone(
        [a.reported_done_in_turn for a in unregistered_reported_changes(case)],
        case.progress.problem_status,
        turn,
        gone,
        present,
    )
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert (
        live
        == changed_then_gone(
            ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE,
            record.cause.identification_leg,
            record.reported_change_turns,
            record.problem,
        )
        == (5, 6)
    )
    assert _changed_then_gone_for(case, root)
