"""Registration by name (#3039 R2): a route the prompt gives while the problem
is on hold, and the target a fix registered by name takes (#3388).

1. On a false alarm (INVALIDATED), ``refuse_on_invalidated`` strips
   ``solution_accepted`` and ``mitigation_accepted``, so a turn honours no
   register or record route: the IF_CARRIED_OUT cue and ``<user_changes>``'
   register lines state none then, as ``<withdrawn_fixes>`` states none
   (#3385). A revision hold is unchanged: its record names no cause, and the
   cue's record-only route is what a hold turn does (R2 row 9).
2. A fix M5 downgraded is named at its mint as its SOLUTION would be: its own
   ``node_ref``, or none. A registration by name keeps that target; it no
   longer takes the node of the oldest ``Solution`` row of its content key,
   which an older send of the fix may have written.
"""

from unittest.mock import patch

import pytest

from faultmaven.core.investigation.milestone_engine import stage_gates
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    USER_CHANGES_REGISTER_LINE,
    USER_CHANGES_REPROPOSE_LINE,
    _if_carried_out,
    user_changes_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)
from tests.unit.core.investigation.test_solution_attempts_2105 import (
    _FIRST,
    _accepted,
    _fix,
    _identified,
    _refute_the_cause,
    _turn,
)

pytestmark = pytest.mark.unit

_DIAGNOSTIC = InvestigationActionType.DIAGNOSTIC


def _downgraded(case, **fields) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        action_type=_DIAGNOSTIC,
        description=_FIRST,
        proposed_in_turn=4,
        **{"downgrade_reason": "M5", **fields},
    )
    case.proposed_actions.append(action)
    return action


def _case_with_a_downgraded_fix():
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    return case, _downgraded(case)


# ---------------------------------------------------------------------------
# 1. No route on a false alarm
# ---------------------------------------------------------------------------
def _workaround(case) -> ProposedAction:
    return _downgraded(case, downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON)


def test_otherwise_the_cues_and_the_register_line_name_the_route():
    case, d = _case_with_a_downgraded_fix()
    workaround = _workaround(case)
    fold = NarrationFold(case)
    assert "which registers it as the fix" in _if_carried_out(case, d, fold)
    assert "set mitigation_accepted" in _if_carried_out(case, workaround, fold)
    d.reported_done_in_turn = 5
    assert USER_CHANGES_REGISTER_LINE in user_changes_block(case, NarrationFold(case))


def test_on_a_false_alarm_the_cues_state_no_route():
    case, d = _case_with_a_downgraded_fix()
    workaround = _workaround(case)
    case.progress.problem_status = ProblemStatus.INVALIDATED
    fold = NarrationFold(case)
    assert _if_carried_out(case, d, fold) == ""
    assert _if_carried_out(case, workaround, fold) == ""


def test_on_a_false_alarm_user_changes_states_no_register_line():
    case, d = _case_with_a_downgraded_fix()
    d.reported_done_in_turn = 5
    case.progress.problem_status = ProblemStatus.INVALIDATED
    block = user_changes_block(case, NarrationFold(case))
    assert d.action_id in block, "the report itself still renders"
    assert USER_CHANGES_REGISTER_LINE not in block
    assert USER_CHANGES_REPROPOSE_LINE not in block


async def test_on_a_false_alarm_naming_records_nothing():
    """What the cue no longer promises: the report is stripped."""
    eng, case = _identified()
    await _refute_the_cause(eng, case, 5)
    await _turn(eng, case, 6, solutions_to_add=[_fix(_FIRST)])
    d = case.proposed_actions[-1]
    assert d.action_type == _DIAGNOSTIC, "premise"
    case.progress.problem_status = ProblemStatus.INVALIDATED
    await _turn(eng, case, 7, milestones=_accepted(d.action_id))
    assert d.reported_done_in_turn is None and d.accepted_in_turn is None


# ---------------------------------------------------------------------------
# 2. A fix registered by name keeps its own target
# ---------------------------------------------------------------------------
def _licence_back():
    return patch.object(stage_gates, "_solution_cause_validated", lambda *a, **k: True)


async def _two_sends():
    """D1 sent at 6 naming the root, D2 the same fix sent at 7 with no
    ``node_ref``: both M5-downgraded while the cause is refuted."""
    eng, case = _identified()
    root = next(n for n in case.causal_nodes.values() if n.node_type.value == "root")
    await _refute_the_cause(eng, case, 5)
    named = _fix(_FIRST).model_copy(update={"node_ref": root.node_id})
    await _turn(eng, case, 6, solutions_to_add=[named])
    await _turn(eng, case, 7, solutions_to_add=[_fix(_FIRST)])
    d1, d2 = case.proposed_actions[-2:]
    assert (d1.action_type, d2.action_type) == (_DIAGNOSTIC, _DIAGNOSTIC), "premise"
    return eng, case, root, d1, d2


async def test_a_downgraded_fix_is_named_at_its_mint():
    _eng, _case, root, d1, d2 = await _two_sends()
    assert (d1.target_ids, d1.target_named) == ([root.node_id], True)
    assert (d2.target_ids, d2.target_named) == ([], False)


async def test_a_copy_sent_without_a_node_ref_takes_no_older_sends_target():
    eng, case, root, _d1, d2 = await _two_sends()
    with _licence_back():
        await _turn(eng, case, 8, milestones=_accepted(d2.action_id))
    assert d2.state == "accepted"
    assert not d2.target_named and root.node_id not in d2.target_ids


async def test_a_copy_named_keeps_its_own_target():
    eng, case, root, d1, _d2 = await _two_sends()
    with _licence_back():
        await _turn(eng, case, 8, milestones=_accepted(d1.action_id))
    assert d1.state == "accepted"
    assert (d1.target_ids, d1.target_named) == ([root.node_id], True)
