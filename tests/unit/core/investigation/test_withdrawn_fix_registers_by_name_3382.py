"""A fix withdrawn before its cause was established registers by its
ACTION_ID, and every fix a ref registers by name has its ACTION_ID in the
prompt (#3382, Run A, ``case_8889fae2d03d``).

The model offered the fix at T3, before the root cause was established, so
M5 withdrew it ``license_lost``. The cause was identified at T6. Nothing
showed the withdrawn fix afterwards, so when the user said they had carried
it out the model had no ACTION_ID to name, and the acceptance was refused.

A SOLUTION withdrawn ``license_lost`` registers by name as an M5-downgraded
fix DIAGNOSTIC does (``registers_by_name``, #3039 R2): on a live turn, while
the licence holds, justified, when no SOLUTION of its fix is pending or
accepted and none newer bears it. ``<withdrawn_fixes>`` lists every action
``registers_by_name`` admits that is not reported carried out.
"""

import pytest

from faultmaven.core.investigation.milestone_engine.stage_gates import (
    registers_by_name,
)
from faultmaven.core.investigation.narration.notices import _licence_refused_line
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    WITHDRAWN_FIXES_MAX,
    withdrawn_fixes_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates
from faultmaven.modules.case.contracts import (
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
)
from tests.case_builders import FIX_REPORT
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

_NOT_ESTABLISHED = ": its root cause was not established then"
_REGISTERS = "when the user reports carrying it out registers it as the fix."
_RECORDS = "it registers no fix until the root cause is established."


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


def _action(case, description, turn, **fields) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        description=description,
        proposed_in_turn=turn,
        **{"action_type": InvestigationActionType.SOLUTION, **fields},
    )
    case.proposed_actions.append(action)
    return action


# ---------------------------------------------------------------------------
# Run A: listed, named, registered in place
# ---------------------------------------------------------------------------
async def test_run_a_the_withdrawn_fix_is_listed_and_its_name_registers_it():
    eng, case, x = await _withdrawn_with_the_licence_back()
    assert registers_by_name(case, x)
    block = _block(case)
    assert f"- {x.action_id} (proposed turn 5): " in block

    await _turn(
        eng,
        case,
        8,
        milestones=MilestoneUpdates(
            solution_accepted=True,
            accepted_action_ref=x.action_id,
            accepted_fix_reported_in="previous_message",
            accepted_fix_report_quote=FIX_REPORT,
        ),
    )
    # Dated to the user's report, their previous message (#2427).
    assert (x.state, x.accepted_in_turn) == ("accepted", 7)
    assert _accepted_turns(case) == [7]
    assert len(_solutions(case)) == 1, "registered in place: no copy"
    assert _block(case) == ""


async def test_with_the_licence_down_the_name_records_the_report_only():
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    await _refute_the_cause(eng, case, 6)
    assert (x.state, x.superseded_reason) == ("superseded", "license_lost")
    assert x.action_id in _block(case)

    meta = await _turn(eng, case, 7, milestones=_accepted(x.action_id))
    assert x.state == "superseded" and x.accepted_in_turn is None
    assert f"{x.action_id} {_LICENSE}" in _said(case, meta)
    assert x.reported_done_in_turn == 7, "the report is recorded (INV-49)"
    assert x.action_id not in _block(case), "reported: a <user_changes> row"


async def test_a_hold_turn_registers_nothing_by_name():
    eng, case, x = await _withdrawn_with_the_licence_back()
    _revise(case)
    await _turn(eng, case, 8, milestones=_accepted(x.action_id))
    assert x.accepted_in_turn is None
    assert _accepted_turns(case) == []


async def test_a_newer_solution_of_the_fix_is_what_registers():
    """A newer SOLUTION of the same fix bears it: the withdrawn one is not
    admitted, so not listed."""
    eng, case, x = await _withdrawn_with_the_licence_back()
    await _turn(eng, case, 8, solutions_to_add=[_fix(_FIRST)])
    copy = _solutions(case)[-1]
    assert copy.state == "pending" and copy is not x
    assert not registers_by_name(case, x)
    assert x.action_id not in _block(case)


# ---------------------------------------------------------------------------
# The block: every admitted fix, each sentence true
# ---------------------------------------------------------------------------
async def test_a_masked_downgraded_fix_is_listed():
    """An M5-downgraded fix DIAGNOSTIC retired ``stale_pending`` is shown in
    no ``<pending_action>``: the block gives its ACTION_ID."""
    _eng, case, _x = await _withdrawn_with_the_licence_back()
    d = _action(
        case,
        "another fix",
        6,
        action_type=InvestigationActionType.DIAGNOSTIC,
        downgrade_reason="M5",
        state="superseded",
        superseded_reason="stale_pending",
    )
    assert registers_by_name(case, d)
    assert (
        f"- {d.action_id} (proposed turn 6): another fix — downgraded when "
        f"proposed{_NOT_ESTABLISHED}"
    ) in _block(case)


async def test_a_fix_withdrawn_after_its_turn_says_when():
    """Proposed at 5 with the cause established, withdrawn at 6 when it fell:
    the row dates the withdrawal, never "when proposed"."""
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    await _refute_the_cause(eng, case, 6)
    assert (x.proposed_in_turn, x.superseded_in_turn) == (5, 6)
    assert (
        f"- {x.action_id} (proposed turn 5): {_FIRST} — withdrawn at turn 6"
        f"{_NOT_ESTABLISHED}"
    ) in _block(case)


async def test_the_registering_route_once_a_cause_is_named():
    _eng, case, _x = await _withdrawn_with_the_licence_back()
    block = _block(case)
    assert _REGISTERS in block and _RECORDS not in block


async def test_with_no_cause_named_the_route_records_only():
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    await _refute_the_cause(eng, case, 6)
    block = _block(case)
    assert _RECORDS in block and _REGISTERS not in block


async def test_during_a_revision_hold_the_block_states_facts_only():
    _eng, case, x = await _withdrawn_with_the_licence_back()
    _revise(case)
    block = _block(case)
    assert x.action_id in block
    assert _REGISTERS not in block and _RECORDS not in block


async def test_on_a_false_alarm_the_block_states_facts_only():
    """An INVALIDATED problem strips solution_accepted: no report is
    recorded, so no route is stated."""
    eng, case = _identified()
    await _turn(eng, case, 5, solutions_to_add=[_fix(_FIRST)])
    (x,) = _solutions(case)
    await _refute_the_cause(eng, case, 6)
    case.progress.problem_status = ProblemStatus.INVALIDATED
    block = _block(case)
    assert x.action_id in block
    assert _REGISTERS not in block and _RECORDS not in block


async def test_the_block_lists_the_newest_and_counts_the_rest():
    _eng, case, _x = await _withdrawn_with_the_licence_back()
    for i in range(WITHDRAWN_FIXES_MAX):
        _action(
            case,
            f"fix {i} " + "x" * 400,
            6,
            state="superseded",
            superseded_reason="license_lost",
            superseded_in_turn=6,
        )
    block = _block(case)
    assert "[... 1 earlier omitted ...]" in block
    assert block.count("\n- ") == WITHDRAWN_FIXES_MAX
    # A description is cut as <user_changes> cuts it.
    assert "x" * 400 not in block and "x" * 280 + "... — withdrawn at turn 6" in block


def test_the_withdrawn_refusal_no_longer_says_the_name_never_registers():
    line = _licence_refused_line({"variant": "withdrawn"}, "act_x")
    assert "does not register by its ACTION_ID" not in line
    assert "re-propose it, with its description unchanged" in line
