"""Registration by name (#3039 R2): a route the prompt gives while the problem
is on hold, and the target a fix registered by name takes (#3388).

1. On a false alarm (INVALIDATED), ``refuse_on_invalidated`` strips
   ``solution_accepted`` and ``mitigation_accepted``, so a turn honours no
   register or record route: the IF_CARRIED_OUT cue and ``<user_changes>``'
   register lines state none then, as ``<withdrawn_fixes>`` states none
   (#3385). A revision hold is unchanged: its record names no cause, and the
   cue's record-only route is what a hold turn does (R2 row 9).
2. The M5-downgraded copies of one fix sent since its last SOLUTION action
   are one offer, as a restated SOLUTION is one action: each copy is named
   at its mint from its own ``node_ref``, and a copy upgraded takes the
   offer's first name. An earlier SOLUTION offer of the fix that ended no
   longer lends its row's node (main read the first ``Solution`` row of the
   content key ever written).
"""

from unittest.mock import patch

import pytest

from faultmaven.core.investigation.milestone_engine import (
    response_application,
    stage_gates,
)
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
    _PRESENT,
    _accepted,
    _ev,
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
# 2. A copy upgraded takes its offer's first name
# ---------------------------------------------------------------------------
def _licence_back():
    return patch.object(stage_gates, "_solution_cause_validated", lambda *a, **k: True)


def _nodes(case):
    root = next(n for n in case.causal_nodes.values() if n.node_type.value == "root")
    other = next(n for n in case.causal_nodes.values() if n is not root)
    return root.node_id, other.node_id


def _sent(node_ref=None):
    fix = _fix(_FIRST)
    return fix.model_copy(update={"node_ref": node_ref}) if node_ref else fix


async def _copies(*refs):
    """The cause refuted at 5, then the fix sent once per ref ("root",
    "other" or None) from 6, each M5-downgraded. Returns the two node ids."""
    eng, case = _identified()
    nodes = dict(zip(("root", "other"), _nodes(case)))
    await _refute_the_cause(eng, case, 5)
    for turn, ref in enumerate(refs, start=6):
        await _turn(eng, case, turn, solutions_to_add=[_sent(nodes.get(ref))])
    copies = case.proposed_actions[-len(refs) :]
    assert all(c.action_type == _DIAGNOSTIC for c in copies), "premise"
    return eng, case, copies, nodes


async def _named(eng, case, action, turn):
    with _licence_back():
        await _turn(eng, case, turn, milestones=_accepted(action.action_id))
    assert action.state == "accepted", "premise: registered by name"
    return action.target_ids, action.target_named


async def test_a_downgraded_fix_is_named_at_its_mint():
    _eng, _case, (d1, d2), n = await _copies("root", None)
    root = n["root"]
    assert (d1.target_ids, d1.target_named) == ([root], True)
    assert (d2.target_ids, d2.target_named) == ([], False)


async def test_a_copy_named_keeps_its_own_target():
    eng, case, (d1, _d2), n = await _copies("root", None)
    root = n["root"]
    assert await _named(eng, case, d1, 8) == ([root], True)


async def test_a_later_unnamed_copy_takes_the_offers_name():
    eng, case, (_d1, d2), n = await _copies("root", None)
    root = n["root"]
    assert await _named(eng, case, d2, 8) == ([root], True)


async def test_an_earlier_unnamed_copy_takes_a_later_sends_name():
    """As a SOLUTION restated with a node_ref names the pending fix it keeps."""
    eng, case, (x1, _x2), n = await _copies(None, "other")
    assert await _named(eng, case, x1, 8) == ([n["other"]], True)


async def test_the_first_name_wins():
    eng, case, (_x1, x2), n = await _copies("root", "other")
    assert await _named(eng, case, x2, 8) == ([n["root"]], True)


async def test_an_ended_solution_offer_lends_no_name():
    """S0, a SOLUTION named the root, is withdrawn when the cause is refuted;
    the fix re-sent with no node_ref is a new offer: unnamed."""
    eng, case = _identified()
    root, _other = _nodes(case)
    await _turn(eng, case, 5, solutions_to_add=[_sent(root)])
    s0 = case.proposed_actions[-1]
    assert s0.target_named, "premise"
    await _refute_the_cause(eng, case, 6)
    assert s0.superseded_reason == "license_lost", "premise"
    await _turn(eng, case, 7, solutions_to_add=[_sent()])
    x1 = case.proposed_actions[-1]
    assert x1.action_type == _DIAGNOSTIC, "premise"
    assert await _named(eng, case, x1, 8) == ([], False)


async def test_a_withdrawn_solution_registered_by_name_keeps_its_own_name():
    eng, case = _identified()
    root, _other = _nodes(case)
    await _turn(eng, case, 5, solutions_to_add=[_sent()])
    s0 = case.proposed_actions[-1]
    await _refute_the_cause(eng, case, 6)
    await _turn(eng, case, 7, solutions_to_add=[_sent(root)])
    assert case.proposed_actions[-1].target_named, "premise: a named copy after"
    assert await _named(eng, case, s0, 8) == ([], False)


async def test_a_copy_upgraded_in_its_own_apply_takes_the_offers_name():
    """``_rejudge_m5_types``: x2 sent with no node_ref on the turn the
    licence returns is upgraded by the rejudge, and takes x1's name."""
    eng, case, (x1,), n = await _copies("root")
    root = n["root"]
    with patch.object(
        response_application, "_solution_cause_validated", lambda *a, **k: True
    ):
        await _turn(eng, case, 7, solutions_to_add=[_sent()])
    x2 = case.proposed_actions[-1]
    assert x2 is not x1 and x2.action_type == InvestigationActionType.SOLUTION
    assert (x2.target_ids, x2.target_named) == ([root], True)


async def test_a_new_attempt_after_a_registered_copy_is_a_new_offer():
    """x_older registers by name at 8, upgraded where it was sent, taking
    x_old's name; the fix fails at 9. A new send naming the root at 10 is a
    new offer: x_old, sent before x_older registered, lends it nothing."""
    eng, case, (x_older, _x_old), n = await _copies(None, "other")
    assert await _named(eng, case, x_older, 8) == ([n["other"]], True)
    await _turn(eng, case, 9, _ev(_PRESENT, "checkout still returns 503"))
    with patch.object(
        response_application, "_solution_cause_validated", lambda *a, **k: True
    ):
        await _turn(eng, case, 10, solutions_to_add=[_sent(n["root"])])
    x_new = case.proposed_actions[-1]
    assert x_new.action_type == InvestigationActionType.SOLUTION, "premise"
    assert (x_new.target_ids, x_new.target_named) == ([n["root"]], True)
