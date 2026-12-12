"""Once a change was carried out and the problem checked gone, the held
root's note names the exit to close (#3382, Run B).

In ``case_af71661f6c1d`` the root validated with its why open. The user
carried out the fix (an M5-downgraded DIAGNOSTIC, reported done at T5) and
the problem was checked gone (T6, T8), yet every turn's graph note ended
"The cause is not identified until one of them is done" and nothing said
that closing was a legitimate exit, so the model asked for provenance until
the reply limit.

One record fact (``changed_then_gone_while_held``: identification held open,
and a change the user reported carrying out followed by the verified
problem's last observation gone, the core #3386's honest close reads), one
wording owner (the graph block's why-open note, which renders every held
turn), and no exception in any other reader. The note's variant offers
three routes: ``true`` citing a row, a re-root, or, when how the state came
to be was asked for and no row shows it, stop asking and offer to close with
the change documented. The stall text points at the note.
"""

import pytest

from faultmaven.core.investigation.narration.replies import changed_then_gone
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.progress_monitor import ProgressMonitor
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _RECOVERY_NOTES,
    _root_recovery_reasons,
)
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    CauseState,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    InvestigationStage,
    ProposedAction,
    WritePoint,
    changed_then_gone_while_held,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _identified_case,
    _recompute_at,
    _row,
)

pytestmark = pytest.mark.unit


def _held(reason="M5: the cause is not established"):
    """The root validated with its why open (``False``); a change the user
    reported carrying out at 5."""
    case, root, hyp = _identified_case()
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
            downgrade_reason=reason,
        )
    )
    return case, root, hyp


def _gone(case, turn=6):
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


def _record(case):
    return compute_case_outcome(None, case, at=WritePoint.CYCLE)


def _note(case, root_id):
    return _root_recovery_reasons(case, _record(case))[root_id]


def test_the_note_names_the_exit_once_the_problem_is_checked_gone():
    case, root, _hyp = _held()
    assert _note(case, root.node_id) == ["why_open"], "before: the hold's note"
    _gone(case)
    assert changed_then_gone_while_held(_record(case))
    assert _note(case, root.node_id) == ["why_open_after_change"]
    text = _RECOVERY_NOTES["why_open_after_change"]
    assert "do not ask again" in text
    assert "offer to close the case with the change documented" in text
    assert "not identified until" not in text
    assert "validated" not in text, "holds on both why-open slices"


def test_the_problem_present_at_the_last_turn_keeps_the_hold_s_note():
    case, root, _hyp = _held()
    _gone(case)
    case.evidence.append(
        _row(
            "again", EvidenceCategory.SYMPTOM_EVIDENCE, 6, "503s", rechecks=VERIFYING_ID
        )
    )
    assert not changed_then_gone_while_held(_record(case))
    assert _note(case, root.node_id) == ["why_open"]


def test_every_held_root_carries_it():
    """The fact is the case's, as the close's is: no per-root narrowing."""
    case, root, hyp = _held()
    other = root.model_copy(deep=True)
    other.node_id = "cn_00000000other"
    other.statement = "the exporter binary was removed by an unattended upgrade"
    case.causal_nodes[other.node_id] = other
    second = hyp.model_copy(deep=True)
    second.hypothesis_id = "hyp_00000000other"
    second.root_node_id = other.node_id
    case.hypotheses[second.hypothesis_id] = second
    _gone(case)
    reasons = _root_recovery_reasons(case, _record(case))
    for root_id in (root.node_id, other.node_id):
        assert "why_open_after_change" in reasons[root_id], root_id


def test_a_reported_workaround_counts():
    """The same set the close counts: a workaround reported carried out,
    then the problem gone, names the exit (it claims no cause, and the exit
    holds only once how the state came to be was asked for)."""
    case, root, _hyp = _held(reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON)
    _gone(case)
    assert _note(case, root.node_id) == ["why_open_after_change"]


def test_no_reported_change_keeps_the_hold_s_note():
    case, root, _hyp = _identified_case()
    root.metadata.clear()
    root.record_root_terminal(False, None, 3)
    _recompute_at(case, 5)
    _gone(case)
    assert _note(case, root.node_id) == ["why_open"]


def test_the_stall_text_points_at_the_note_not_at_more_evidence():
    injection = ProgressMonitor()._build_prompt_injection(
        stage=InvestigationStage.DIAGNOSIS,
        milestone_name="root_cause_identified",
        milestone_info={"description": "Validate a hypothesis"},
        investigative_turns=5,
        repair=None,
        pending_text="A validated root stands and its why-stopping verdict is pending",
    )
    assert "Follow the held root's note in the causal graph." in injection
    assert "name specific files" not in injection
    generic = ProgressMonitor()._build_prompt_injection(
        stage=InvestigationStage.DIAGNOSIS,
        milestone_name="solution_proposed",
        milestone_info={"description": "Propose a fix"},
        investigative_turns=5,
        repair=None,
    )
    assert "name specific files" in generic


def test_the_note_and_the_close_hold_on_the_same_turn():
    case, _root, _hyp = _held()
    _gone(case)
    record = _record(case)
    assert changed_then_gone_while_held(record)
    assert changed_then_gone(
        ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE,
        record.cause.identification_leg,
        record.reported_change_turns,
        record.problem,
    ) == (5, 6)


def test_the_fact_needs_the_hold():
    """An identified cause holds nothing open: its close has its own line."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="restart the exporter",
            proposed_in_turn=4,
            reported_done_in_turn=5,
            state="pending",
            downgrade_reason="M5",
        )
    )
    _gone(case)
    assert not changed_then_gone_while_held(_record(case))
