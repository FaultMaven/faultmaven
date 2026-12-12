"""A fix action's named target is its own send's node_ref, never another
action's (#3388 item 2).

M5's mint names an M5-downgraded fix copy from its own ``node_ref``, as it
names a SOLUTION. An upgrade (by name, #3039 R2, or by ``_rejudge_m5_types``)
changes the type only, and drops a name whose node has left the graph. Main
gave a copy registered by name the node of the first ``Solution`` row of its
content key ever written: a node another send of the fix named, possibly of
an offer that ended long before. An unnamed fix fails safe: it is kinded
against the cause when it runs (``_unnamed_target``).
"""

from unittest.mock import patch

import pytest

from faultmaven.core.investigation.milestone_engine import (
    response_application,
    stage_gates,
)
from faultmaven.core.investigation.schemas import RootCauseConclusionUpdate
from faultmaven.modules.case.contracts import InvestigationActionType
from tests.unit.core.investigation.test_solution_attempts_2105 import (
    _FIRST,
    _PRESENT,
    _accepted,
    _cause_and_problem_gone,
    _confirm,
    _ev,
    _fix,
    _identified,
    _license_down,
    _refute_the_cause,
    _revise,
    _turn,
)

pytestmark = pytest.mark.unit

_DIAGNOSTIC = InvestigationActionType.DIAGNOSTIC
_SOLUTION = InvestigationActionType.SOLUTION


def _licence_back():
    return patch.object(stage_gates, "_solution_cause_validated", lambda *a, **k: True)


def _rejudge_licensed():
    """The rejudge sees the licence back on the turn's final state, so it
    upgrades the copy this apply's mint downgraded."""
    return patch.object(
        response_application, "_solution_cause_validated", lambda *a, **k: True
    )


def _nodes(case):
    root = next(n for n in case.causal_nodes.values() if n.node_type.value == "root")
    other = next(n for n in case.causal_nodes.values() if n is not root)
    return {"root": root.node_id, "other": other.node_id}


def _sent(node_ref=None):
    fix = _fix(_FIRST)
    return fix.model_copy(update={"node_ref": node_ref}) if node_ref else fix


def _name(action):
    return action.target_ids, action.target_named


async def _copies(*refs):
    """The cause refuted at 5, then the fix sent once per ref ("root",
    "other" or None) from 6, each M5-downgraded."""
    eng, case = _identified()
    nodes = _nodes(case)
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
    return _name(action)


# ---------------------------------------------------------------------------
# Each copy is named from its own send
# ---------------------------------------------------------------------------
async def test_a_downgraded_fix_is_named_at_its_mint():
    _eng, _case, (d1, d2), n = await _copies("root", None)
    assert _name(d1) == ([n["root"]], True)
    assert _name(d2) == ([], False)


async def test_a_copy_registered_by_name_keeps_its_own_name():
    eng, case, (d1, _d2), n = await _copies("root", None)
    assert await _named(eng, case, d1, 8) == ([n["root"]], True)


@pytest.mark.parametrize("order", [("root", None), (None, "other")])
async def test_an_unnamed_copy_takes_no_other_sends_name(order):
    eng, case, copies, _n = await _copies(*order)
    unnamed = next(c for c in copies if not c.target_named)
    assert await _named(eng, case, unnamed, 8) == ([], False)


async def test_a_named_copy_keeps_its_own_name_over_an_earlier_sends():
    eng, case, (_x1, x2), n = await _copies("root", "other")
    assert await _named(eng, case, x2, 8) == ([n["other"]], True)


async def test_a_copy_upgraded_by_the_rejudge_keeps_its_own_name():
    eng, case, (_x1,), n = await _copies("root")
    with _rejudge_licensed():
        await _turn(eng, case, 7, solutions_to_add=[_sent()])
    x2 = case.proposed_actions[-1]
    assert x2.action_type == _SOLUTION, "premise"
    assert _name(x2) == ([], False)


async def test_a_name_whose_node_left_the_graph_is_dropped_at_the_upgrade():
    eng, case, (d1,), n = await _copies("other")
    del case.causal_nodes[n["other"]]
    assert await _named(eng, case, d1, 7) == ([], False)


# ---------------------------------------------------------------------------
# An ended SOLUTION offer lends no name
# ---------------------------------------------------------------------------
async def test_an_ended_solution_lends_no_name():
    """S0 named the root and was withdrawn when the cause was refuted; the
    fix re-sent with no node_ref is unnamed."""
    eng, case = _identified()
    n = _nodes(case)
    await _turn(eng, case, 5, solutions_to_add=[_sent(n["root"])])
    s0 = case.proposed_actions[-1]
    assert s0.target_named, "premise"
    await _refute_the_cause(eng, case, 6)
    assert s0.superseded_reason == "license_lost", "premise"
    await _turn(eng, case, 7, solutions_to_add=[_sent()])
    x1 = case.proposed_actions[-1]
    assert x1.action_type == _DIAGNOSTIC, "premise"
    assert await _named(eng, case, x1, 8) == ([], False)


async def test_a_withdrawn_solution_registered_by_name_keeps_its_own_name():
    """S0 unnamed, withdrawn; a copy x1 names a node; S0 registered by name
    stays unnamed, and so does a new attempt after S0 fails."""
    eng, case = _identified()
    n = _nodes(case)
    await _turn(eng, case, 5, solutions_to_add=[_sent()])
    s0 = case.proposed_actions[-1]
    await _refute_the_cause(eng, case, 6)
    await _turn(eng, case, 7, solutions_to_add=[_sent(n["other"])])
    assert case.proposed_actions[-1].target_named, "premise: a named copy after"
    assert await _named(eng, case, s0, 8) == ([], False)
    await _turn(eng, case, 9, _ev(_PRESENT, "checkout still returns 503"))
    with _rejudge_licensed():
        await _turn(eng, case, 10, solutions_to_add=[_sent()])
    assert _name(case.proposed_actions[-1]) == ([], False)


async def test_a_new_attempt_after_a_copy_registered_by_name_takes_only_its_own():
    """x_older registers by name at 8, upgraded where it was sent; the fix
    fails at 9; a new send naming the root at 10 keeps the root."""
    eng, case, (x_older, _x_old), n = await _copies(None, "other")
    assert await _named(eng, case, x_older, 8) == ([], False)
    await _turn(eng, case, 9, _ev(_PRESENT, "checkout still returns 503"))
    with _rejudge_licensed():
        await _turn(eng, case, 10, solutions_to_add=[_sent(n["root"])])
    x_new = case.proposed_actions[-1]
    assert x_new.action_type == _SOLUTION, "premise"
    assert _name(x_new) == ([n["root"]], True)


@pytest.mark.parametrize("copy_ref", ["other", None])
async def test_a_replayed_copy_lends_no_name_to_a_new_attempt(copy_ref):
    """X registered through a revision hold (carried at the hold turn, the
    replay minting the hold's re-send as a copy at the confirmation turn);
    the fix fails; a new unnamed attempt stays unnamed."""
    eng, case = _identified()
    n = _nodes(case)
    await _turn(eng, case, 5, solutions_to_add=[_sent()])
    x = case.proposed_actions[-1]
    _revise(case)
    await _turn(eng, case, 6, solutions_to_add=[_sent(n.get(copy_ref))])
    rcc = RootCauseConclusionUpdate(
        root_cause="Connection pool exhaustion under load",
        mechanism="Pool capped at 5; traffic saturated it",
        likelihood=0.85,
        names_root_node_id=n["root"],
    )
    _license_down(case)
    await _turn(
        eng, case, 7, root_cause_conclusion=rcc, milestones=_accepted(x.action_id)
    )
    await _confirm(eng, case, 8)
    assert x.state == "accepted", "premise"
    await _cause_and_problem_gone(eng, case, 9)
    await _turn(eng, case, 10, _ev(_PRESENT, "checkout returns 503 again"))
    _license_down(case)
    with _rejudge_licensed():
        await _turn(eng, case, 11, solutions_to_add=[_sent()])
    x_new = case.proposed_actions[-1]
    assert x_new is not x and x_new.action_type == _SOLUTION, "premise"
    assert _name(x_new) == ([], False)
