"""A fix withdrawn before its cause was established registers by its
ACTION_ID, and is listed where the model can name it (#3382, Run A,
``case_8889fae2d03d``).

The model offered the fix at T3, before the root cause was established, so
M5 withdrew it ``license_lost`` in the same turn. The cause was identified at
T6. Nothing showed the withdrawn fix afterwards, so when the user said they
had carried it out (T9) the model had no ACTION_ID to name, the acceptance
was refused as naming "no action on this case", and the stall notice asked
for a proposal in generic words.

A SOLUTION withdrawn ``license_lost`` is a fix offered before its cause was
established, as an M5-downgraded fix DIAGNOSTIC is. So it registers by name
under the same conditions (``registers_by_name``, #3039 R2): on a live turn,
while the licence holds, justified, when no SOLUTION of its fix is pending or
accepted and none newer bears it. This supersedes the 2026-10-21 ruling's
live-turn refusal, whose protection (a fix needs an established cause) the
licence already gives. ``<withdrawn_fixes>`` lists each one not yet reported
carried out; one reported is a ``<user_changes>`` row under its register
line.
"""

from unittest.mock import patch

import pytest

from faultmaven.core.investigation.milestone_engine import stage_gates
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _withdrawn_route,
    registers_by_name,
)
from faultmaven.core.investigation.narration.notices import _licence_refused_line
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    AFTER_HOLD_REGISTER_LINE,
    USER_CHANGES_REGISTER_LINE,
    WITHDRAWN_FIXES_MAX,
    _if_carried_out,
    user_changes_block,
    withdrawn_fixes_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates
from faultmaven.modules.case.contracts import (
    InvestigationActionType,
    ProposedAction,
    fix_identity,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)
from tests.unit.core.investigation.test_solution_attempts_2105 import (
    _FIRST,
    _LICENSE,
    _accepted,
    _accepted_turns,
    _confirm,
    _fix,
    _identified,
    _refute_the_cause,
    _revise,
    _said,
    _solutions,
    _turn,
)

pytestmark = pytest.mark.unit

_ROUTE = "which registers it as the fix"
_SOLUTION = InvestigationActionType.SOLUTION


def _licence_back():
    """The M5 licence holds again (the cause re-established), as the 2105
    hold tests restore it."""
    return patch.object(stage_gates, "_solution_cause_validated", lambda *a, **k: True)


_RECORDED_ONLY = "it registers no fix until the root cause is established"


async def _withdrawn_with_the_licence_back():
    """X offered at 5, withdrawn ``license_lost`` by a revision hold, the
    licence back once the revision is confirmed at 7 (the hold's recompute
    withdraws every pending fix)."""
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    _revise(case)
    await _turn(eng, case, 6)
    await _confirm(eng, case, 7)
    assert (x.state, x.superseded_reason) == ("superseded", "license_lost")
    return eng, case, x


def _block(case) -> str:
    return withdrawn_fixes_block(case, NarrationFold(case))


# ---------------------------------------------------------------------------
# Run A: listed, named, registered
# ---------------------------------------------------------------------------
async def test_run_a_the_withdrawn_fix_is_listed_and_its_name_registers_it():
    eng, case, x = await _withdrawn_with_the_licence_back()
    block = _block(case)
    assert x.action_id in block and _ROUTE in block

    await _turn(
        eng,
        case,
        8,
        milestones=MilestoneUpdates(
            solution_accepted=True,
            accepted_action_ref=x.action_id,
            accepted_fix_reported_in="previous_message",
        ),
    )
    # Dated to the user's report, their previous message (#2427).
    assert (x.state, x.accepted_in_turn) == ("accepted", 7)
    assert _accepted_turns(case) == [7]
    assert len(_solutions(case)) == 1, "registered in place: no copy"
    assert _block(case) == ""


# ---------------------------------------------------------------------------
# The conditions: licence, hold turn, a newer bearer, the target
# ---------------------------------------------------------------------------
async def test_with_the_licence_down_the_name_records_the_report_only():
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    await _refute_the_cause(eng, case, 6)
    assert (x.state, x.superseded_reason) == ("superseded", "license_lost")
    block = _block(case)
    assert x.action_id in block and _RECORDED_ONLY in block

    meta = await _turn(eng, case, 7, milestones=_accepted(x.action_id))
    assert x.accepted_in_turn is None
    assert f"{x.action_id} {_LICENSE}" in _said(case, meta)
    assert x.reported_done_in_turn == 7, "the report is recorded (INV-49)"
    assert _block(case) == "", "reported: a <user_changes> row now"


async def test_a_hold_turn_registers_nothing_by_name():
    eng, case, x = await _withdrawn_with_the_licence_back()
    _revise(case)
    await _turn(eng, case, 8, milestones=_accepted(x.action_id))
    assert x.accepted_in_turn is None
    assert _accepted_turns(case) == []


async def test_a_pending_copy_of_the_fix_is_what_registers():
    """A newer SOLUTION of the same fix bears it: the withdrawn one is not
    listed, and does not register by name."""
    eng, case, x = await _withdrawn_with_the_licence_back()
    await _turn(eng, case, 8, solutions_to_add=[_fix(_FIRST)])
    copy = _solutions(case)[-1]
    assert copy.state == "pending" and copy is not x
    assert not registers_by_name(case, x)
    assert x.action_id not in _block(case)


async def _withdrawn_targeting_the_root():
    """As ``_withdrawn_with_the_licence_back``, the fix proposed with
    ``node_ref`` naming the root: its mint names it, and so does its
    ``Solution`` row."""
    eng, case = _identified()
    root = next(n for n in case.causal_nodes.values() if n.node_type.value == "root")
    fix = _fix(_FIRST).model_copy(update={"node_ref": root.node_id})
    await _turn(eng, case, 5, solutions_to_add=[fix])
    (x,) = _solutions(case)
    assert (x.target_ids, x.target_named) == ([root.node_id], True), "premise"
    _revise(case)
    await _turn(eng, case, 6)
    await _confirm(eng, case, 7)
    assert (x.state, x.superseded_reason) == ("superseded", "license_lost")
    return eng, case, x


async def test_the_registered_fix_is_kinded_as_its_re_proposal_would_be():
    """A withdrawn SOLUTION's mint-time target, and its Solution row's, named
    the cause as it stood when it was offered: neither is restored, so the
    fix is kinded as a verbatim re-proposal without a node ref would be."""
    eng, case, x = await _withdrawn_targeting_the_root()
    await _turn(eng, case, 8, milestones=_accepted(x.action_id))

    eng2, twin, _x2 = await _withdrawn_targeting_the_root()
    await _turn(
        eng2,
        twin,
        8,
        solutions_to_add=[_fix(_FIRST)],
        milestones=_accepted("new_index_0"),
    )
    re_proposal = next(a for a in _solutions(twin) if a.state == "accepted")
    assert x.state == "accepted" and not x.target_named
    assert (x.target_ids, x.target_named, x.fix_kind) == (
        re_proposal.target_ids,
        re_proposal.target_named,
        re_proposal.fix_kind,
    )


# ---------------------------------------------------------------------------
# The block: one place each, bounded
# ---------------------------------------------------------------------------
def _withdrawn(case, i, turn, reported=None) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description=f"fix number {i}",
        proposed_in_turn=turn,
        state="superseded",
        superseded_reason="license_lost",
        superseded_in_turn=turn,
        reported_done_in_turn=reported,
    )
    case.proposed_actions.append(action)
    return action


async def test_each_registrable_withdrawn_fix_is_in_exactly_one_place():
    _eng, case, x = await _withdrawn_with_the_licence_back()
    reported = _withdrawn(case, 1, 4, reported=6)
    fold = NarrationFold(case)
    block, changes = withdrawn_fixes_block(case, fold), user_changes_block(case, fold)
    for action in (x, reported):
        assert registers_by_name(case, action)
        assert (action.action_id in block) != (action.action_id in changes)
    assert reported.action_id in changes and USER_CHANGES_REGISTER_LINE in changes


async def test_the_block_names_the_newest_and_counts_the_rest():
    _eng, case, _x = await _withdrawn_with_the_licence_back()
    for i in range(WITHDRAWN_FIXES_MAX + 1):
        _withdrawn(case, i, 2 + i)
        _withdrawn(case, f"{i} " + "x" * 400, 2 + i)
    block = _block(case)
    assert "earlier omitted" in block
    assert block.count("\n- ") == WITHDRAWN_FIXES_MAX
    # A description is cut as <user_changes> cuts it.
    assert "x" * 400 not in block and "x" * 280 + "...\n" in block


# ---------------------------------------------------------------------------
# Round 1: one ACTION_ID per fix, and a refusal's route that works
# ---------------------------------------------------------------------------
async def _withdrawn_then_a_copy():
    """W offered at 5 and withdrawn when the cause was refuted at 6; re-sent
    at 7 while the licence is down, so M5 mints D, a downgraded copy."""
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (w,) = _solutions(case)
    await _refute_the_cause(eng, case, 6)
    await _turn(eng, case, 7, solutions_to_add=[_fix(_FIRST)])
    d = case.proposed_actions[-1]
    assert d.action_type == InvestigationActionType.DIAGNOSTIC, "premise"
    return eng, case, w, d


async def test_a_withdrawn_fix_and_its_copy_are_two_names_that_converge():
    """W stays listed beside a newer downgraded copy D, pending or retired:
    either name registers the fix, and then the other no longer does."""
    _eng, case, w, d = await _withdrawn_then_a_copy()
    assert registers_by_name(case, w) and registers_by_name(case, d)
    assert w.action_id in _block(case)
    d.state, d.superseded_reason = "superseded", "stale_pending"
    assert w.action_id in _block(case), "D retired: W is still a name"

    w_accepted = d.model_copy(update={"action_type": _SOLUTION, "state": "pending"})
    case.proposed_actions.append(w_accepted)
    assert not registers_by_name(case, w), "a newer SOLUTION bears it"


async def test_naming_the_withdrawn_one_leaves_no_pending_copy():
    eng, case, w, d = await _withdrawn_then_a_copy()
    with _licence_back():
        await _turn(eng, case, 8, milestones=_accepted(w.action_id))
    assert (w.state, w.accepted_in_turn) == ("accepted", 8)
    assert d.state != "pending"
    assert not registers_by_name(case, d)


@pytest.mark.parametrize(
    "route, says",
    [
        ("name", "which registers it as the fix"),
        ("after_hold", "only on a turn after the revised statement is confirmed"),
        ("repropose", "re-propose it, with its description unchanged"),
    ],
)
def test_the_withdrawn_refusal_names_the_route_that_registers(route, says):
    line = _licence_refused_line({"variant": "withdrawn", "route": route}, "act_x")
    assert "act_x, withdrawn while its root cause" in line and says in line


async def test_a_standing_registered_fix_absorbs_a_ref_to_its_withdrawn_offer():
    """An accepted SOLUTION of the same fix stands: it outranks the newer
    withdrawn offer, so a ref to either is a re-assertion, absorbed, never a
    refusal whose route loops."""
    eng, case, x = await _withdrawn_with_the_licence_back()
    standing = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description=_FIRST,
        proposed_in_turn=2,
        state="accepted",
        accepted_in_turn=2,
    )
    case.proposed_actions.insert(0, standing)
    assert not registers_by_name(case, x)
    meta = await _turn(eng, case, 8, milestones=_accepted(x.action_id))
    assert "withdrawn while its root cause" not in _said(case, meta)
    assert x.state == "superseded" and standing.accepted_in_turn == 2
    # Live only: the carried path's bearer is still the withdrawn offer, which
    # the replay registers when the hold withdrew it.
    assert stage_gates._newest_fix_bearer(case, fix_identity(_FIRST)) is x


async def test_during_a_hold_the_route_is_after_the_confirmation():
    _eng, case, x = await _withdrawn_with_the_licence_back()
    assert _withdrawn_route(case, x, held=False) == "name"
    assert _withdrawn_route(case, x, held=True) == "after_hold"
    _revise(case)
    block = _block(case)
    assert x.action_id in block
    assert AFTER_HOLD_REGISTER_LINE in block and _ROUTE not in block
    # The report is set now, and kept: the fix registers after.
    assert "naming its ACTION_ID now, and the report is kept" in (
        AFTER_HOLD_REGISTER_LINE
    )


async def test_d_named_beside_a_withdrawn_offer_takes_no_fallen_target():
    """D's fix had a SOLUTION withdrawn when its cause fell: the Solution row
    W's mint wrote names that cause, so D is kinded with no named target."""
    eng, case = _identified()
    root = next(n for n in case.causal_nodes.values() if n.node_type.value == "root")
    fix = _fix(_FIRST).model_copy(update={"node_ref": root.node_id})
    await _turn(eng, case, 5, solutions_to_add=[fix])
    await _refute_the_cause(eng, case, 6)
    await _turn(eng, case, 7, solutions_to_add=[_fix(_FIRST)])
    d = case.proposed_actions[-1]
    assert d.action_type == InvestigationActionType.DIAGNOSTIC, "premise"
    with _licence_back():
        await _turn(eng, case, 8, milestones=_accepted(d.action_id))
    assert d.state == "accepted"
    assert not d.target_named and d.target_ids == []


def test_during_a_hold_every_register_route_is_after_the_confirmation():
    """<user_changes>' register line and the IF_CARRIED_OUT cue say what
    <withdrawn_fixes> says: a hold registers nothing by name."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    d = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.DIAGNOSTIC,
        description=_FIRST,
        proposed_in_turn=4,
        downgrade_reason="M5",
    )
    case.proposed_actions.append(d)
    fold = NarrationFold(case)
    assert "registers it as the fix" in _if_carried_out(case, d, fold)
    d.reported_done_in_turn = 5
    assert USER_CHANGES_REGISTER_LINE in user_changes_block(case, fold)
    _revise(case)
    fold = NarrationFold(case)
    assert AFTER_HOLD_REGISTER_LINE in user_changes_block(case, fold)
    assert USER_CHANGES_REGISTER_LINE not in user_changes_block(case, fold)
    d.reported_done_in_turn = None
    assert AFTER_HOLD_REGISTER_LINE in _if_carried_out(case, d, fold)


async def test_a_fix_reported_through_its_copy_is_not_listed_as_unreported():
    _eng, case, w, d = await _withdrawn_then_a_copy()
    assert w.action_id in _block(case)
    d.reported_done_in_turn = 8
    assert _block(case) == "", "a <user_changes> row, through its copy"


def test_an_older_reported_copy_does_not_hide_the_withdrawn_name():
    """D was reported before the fix was offered again as W, later withdrawn:
    W is the only name that registers it, so W stays listed."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    d = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.DIAGNOSTIC,
        description=_FIRST,
        proposed_in_turn=3,
        reported_done_in_turn=3,
        downgrade_reason="M5",
    )
    w = ProposedAction(
        case_id=case.case_id,
        action_type=_SOLUTION,
        description=_FIRST,
        proposed_in_turn=4,
        state="superseded",
        superseded_reason="license_lost",
        superseded_in_turn=4,
    )
    case.proposed_actions += [d, w]
    assert registers_by_name(case, w) and not registers_by_name(case, d)
    assert w.action_id in _block(case)


async def test_a_fix_carried_on_the_hold_leaves_the_block():
    """X withdrawn by the hold, named on a hold turn: the hold carries it, so
    it is no longer listed as unreported, and the replay registers it."""
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    _revise(case)
    await _turn(eng, case, 6)
    assert (x.state, x.superseded_reason) == ("superseded", "license_lost")
    assert x.action_id in _block(case)
    await _turn(eng, case, 7, milestones=_accepted(x.action_id))
    assert x.reported_done_in_turn is None, "carried, not stamped"
    assert _block(case) == ""
    await _confirm(eng, case, 8)
    assert x.state == "accepted"
