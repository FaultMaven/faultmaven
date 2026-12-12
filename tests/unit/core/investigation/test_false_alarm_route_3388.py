"""On a false alarm the prompt gives no register or record route (#3388).

``refuse_on_invalidated`` strips ``solution_accepted``,
``mitigation_accepted`` and the ref while the problem is INVALIDATED, so a
turn honours no route then: the IF_CARRIED_OUT cue and ``<user_changes>``'
register lines state none on an INVALIDATED record, as ``<withdrawn_fixes>``
states none (#3385). A revision hold is unchanged: its record names no
cause, and the cue's record-only route is what a hold turn does (R2 row 9).
"""

import pytest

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
