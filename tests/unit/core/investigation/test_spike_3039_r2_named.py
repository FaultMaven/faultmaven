"""SPIKE #3039 R2: a ref naming an M5-downgraded fix registers it by name.

Rows: the parity row (named registration vs the verbatim re-proposal
control, whole end record), critique row 6 (INV-32: a pending SOLUTION of
another identity) and row 10 (freeze: refused at the apply's recompute,
licence raised by housekeeping). Through ``_apply_investigation_updates``,
chain emission stubbed as the #3039 tests do. No model call.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from faultmaven.core.investigation.cause_assurance import fix_windows
from faultmaven.core.investigation.milestone_engine import response_application
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _solution_cause_validated,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _final_recompute,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates
from faultmaven.modules.case.contracts import (
    HypothesisState,
    InvestigationActionType,
    ProposedAction,
    reported_change_turns,
    unregistered_reported_changes,
)
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_m5_final_state_3039 import (
    _held_by_housekeeping,
)
from tests.unit.core.investigation.test_m5_final_state_3039 import (
    _record as _r1_record,
)
from tests.unit.core.investigation.test_m5_recovery_1679 import _fix, _meta
from tests.unit.core.investigation.test_spike_3039_step0_r2 import (
    _REPORTED,
    _a_reported,
    _rcc,
)
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _engine,
)
from tests.unit.core.investigation.test_user_reported_changes_3039 import (
    _apply,
    _fix_entry,
)

pytestmark = pytest.mark.unit

_SOL = InvestigationActionType.SOLUTION
_DIAG = InvestigationActionType.DIAGNOSTIC


@pytest.fixture(autouse=True)
def _stub_chain_emission(monkeypatch):
    monkeypatch.setattr(
        response_application, "_apply_chain_emission", lambda *a, **k: None
    )
    monkeypatch.setattr(
        response_application, "_nudge_ambiguous_orphan_chains", lambda *a, **k: None
    )


def _fix_fields(a):
    return {
        "type": a.action_type,
        "state": a.state,
        "superseded_reason": a.superseded_reason,
        "superseded_in_turn": a.superseded_in_turn,
        "accepted_in_turn": a.accepted_in_turn,
        "registered_in_turn": getattr(a, "registered_in_turn", None),
        "fix_kind": a.fix_kind,
        "target_ids": a.target_ids,
        "target_named": a.target_named,
        "licence_ids": a.licence_ids,
        "licence_in_words": a.licence_in_words,
        "downgrade_reason": a.downgrade_reason,
        "fix_identity_desc": a.description,
    }


def _end_record(case, metadata, fix) -> dict:
    """Everything but the allowed differences: the registered fix's fields
    (no id, no ``proposed_in_turn``), and the case-level record with ids
    replaced by a token."""
    ids = {a.action_id for a in case.proposed_actions}
    ids |= {s.solution_id for s in case.solutions}

    def scrub(text: str) -> str:
        for i in ids:
            text = text.replace(i, "<id>")
        text = re.sub(r"datetime\.datetime\([^)]*\)", "<dt>", text)
        text = re.sub(r"(file|att)_[0-9a-f]{12}", "<fid>", text)
        return re.sub(r"act_[0-9a-f]{12}", "<id>", text)

    progress = case.progress.model_dump(mode="json")

    def flat(value, prefix=""):
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                out.update(flat(v, f"{prefix}{k}."))
            return out
        return {prefix.rstrip("."): scrub(repr(value))}

    return {
        "fix": _fix_fields(fix),
        "windows": [scrub(repr(w)) for w in fix_windows(case)],
        "cause_state": case.progress.cause_state,
        "progress": flat(progress),
        "stamps": sorted(
            a.reported_done_in_turn
            for a in case.proposed_actions
            if a.reported_done_in_turn is not None
        ),
        "offer_record": scrub(repr(case.offer_record.model_dump(mode="json"))),
        "attempts": len(case.action_attempts),
        "attempt_actions": [x.action_id == fix.action_id for x in case.action_attempts],
        "milestones": sorted(metadata["milestones_completed"]),
        "notices": scrub("\n".join(narrated(case, metadata))),
        "reported_change_turns": reported_change_turns(case),
        "unregistered": len(unregistered_reported_changes(case)),
        "pending": [
            (a.action_type, a.description)
            for a in case.proposed_actions
            if a.state == "pending"
        ],
        "accepted": [
            (a.action_type, a.description)
            for a in case.proposed_actions
            if a.state == "accepted"
        ],
        "solution_node_ids": sorted({s.node_id or "" for s in case.solutions}),
    }


def _minted_row(case, x):
    """The ``Solution`` row the t4 mint wrote beside X (#1136): every
    ``SolutionToAdd`` mints one, a downgraded copy's included."""
    from faultmaven.modules.case.contracts import Solution, SolutionType

    x.commands = ["systemctl daemon-reload"]  # the control's entry's content
    case.solutions.append(
        Solution(
            solution_id="sol_0000000000a4",
            solution_type=SolutionType.CONFIG_CHANGE,
            title="Solution: config_change",
            immediate_action=x.description,
            commands=list(x.commands),
            risks=["low"],
        )
    )


async def _named():
    case, x = await _a_reported()
    _minted_row(case, x)
    case.current_turn = 14
    metadata = await _apply(
        case,
        root_cause_conclusion=_rcc(),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=x.action_id
        ),
    )
    return case, metadata, x


async def _verbatim():
    case, x = await _a_reported()
    _minted_row(case, x)
    case.current_turn = 14
    metadata = await _apply(
        case,
        root_cause_conclusion=_rcc(),
        solutions_to_add=_fix_entry(_REPORTED),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref="new_index_0"
        ),
    )
    (fix,) = [a for a in case.proposed_actions if a.state == "accepted"]
    return case, metadata, x, fix


def _diff(a: dict, b: dict) -> dict:
    out = {}
    for key in a.keys() | b.keys():
        if a.get(key) != b.get(key):
            if isinstance(a.get(key), dict) and isinstance(b.get(key), dict):
                out[key] = _diff(a[key], b[key])
            else:
                out[key] = {"named": a.get(key), "verbatim": b.get(key)}
    return out


async def _cycle_end(case, metadata):
    """The rest of a live turn's cycle the record depends on: the final
    recompute and the cycle's outcome fold."""
    from faultmaven.core.investigation.outcome import WritePoint, record_case_outcome

    await _final_recompute(_engine().responses, case, metadata)
    record_case_outcome(case, at=WritePoint.CYCLE)


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle", [False, True], ids=["apply", "cycle"])
async def test_parity_named_registration_vs_verbatim_reproposal(cycle):
    case, metadata, x = await _named()
    control, cmeta, cx, cfix = await _verbatim()
    if cycle:
        await _cycle_end(case, metadata)
        await _cycle_end(control, cmeta)
    named = _end_record(case, metadata, x)
    verbatim = _end_record(control, cmeta, cfix)
    print(
        "NAMED_ACTIONS",
        [(a.action_type, a.state, a.proposed_in_turn) for a in case.proposed_actions],
    )
    print(
        "VERBATIM_ACTIONS",
        [
            (a.action_type, a.state, a.superseded_reason, a.proposed_in_turn)
            for a in control.proposed_actions
        ],
    )
    print("SOLUTIONS", len(case.solutions), len(control.solutions))
    diff = _diff(named, verbatim)
    print("DIFF", diff)
    # One Solution row vs two (here none vs one): allowed.
    diff.pop("solution_node_ids", None)
    # Allowed: ids, one action vs two, one Solution row vs two, proposed_in_turn.
    assert x.action_type == _SOL and x.state == "accepted"
    assert cx.state != "accepted" and cfix is not cx
    if not cycle:
        # The apply alone: the outcome record was folded at PRE_CHAIN, before
        # the deferred decision; the cycle's fold carries it (variant below).
        stale = {k for k in diff.get("progress", {}) if k.startswith("outcome.")}
        assert stale <= {
            "outcome.attempts",
            "outcome.reported_change_turns",
            "outcome.milestones_shown",
        }, diff
        diff.pop("progress", None)
        assert diff == {}, diff
        return
    # FLAGGED, outside change 11's list: the attempt's ``final_at`` write
    # point is ``cycle`` (decided after PRE_CHAIN) vs ``pre_chain``. Every
    # R1 deferred registration carries the same label on 06fbfafee
    # (probe/r1_final_at.py), so it is R1's deferral, not R2's route.
    assert set(diff) == {"progress"}, diff
    assert set(diff["progress"]) == {"outcome.attempts"}, diff
    a = diff["progress"]["outcome.attempts"]
    assert a["named"].replace("'at': 'cycle'", "'at': 'pre_chain'") == a["verbatim"]


@pytest.mark.asyncio
async def test_row6_inv32_a_pending_solution_of_another_identity():
    """Named X with a pending SOLUTION Y of another identity: Y ends as in
    the verbatim control; X is never left a pending SOLUTION."""

    def _add_y(case):
        y = ProposedAction(
            case_id=case.case_id,
            action_type=_SOL,
            description="Roll back the billing-exporter package",
            proposed_in_turn=10,
        )
        case.proposed_actions.append(y)
        return y

    case, x = await _a_reported()
    case.current_turn = 14
    y = _add_y(case)
    metadata = await _apply(
        case,
        root_cause_conclusion=_rcc(),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=x.action_id
        ),
    )
    control, cx = await _a_reported()
    control.current_turn = 14
    cy = _add_y(control)
    await _apply(
        control,
        root_cause_conclusion=_rcc(),
        solutions_to_add=_fix_entry(_REPORTED),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref="new_index_0"
        ),
    )
    print("Y", _fix_fields(y), "CY", _fix_fields(cy))
    assert _fix_fields(y) == _fix_fields(cy)
    assert (x.action_type, x.state) == (_SOL, "accepted")
    assert not any(
        a.action_type == _SOL and a.state == "pending" for a in case.proposed_actions
    ), _notices_of(case, metadata)


def _notices_of(case, metadata):
    return "\n".join(narrated(case, metadata))


def _apply_sync(case, eng, **fields):
    from tests.unit.core.investigation.test_m5_recovery_1679 import _Updates

    metadata = _meta()
    asyncio.run(
        eng.responses._apply_investigation_updates(case, _Updates(**fields), metadata)
    )
    return metadata


def test_row10_freeze_refused_at_the_apply_then_registers_next_turn():
    """X downgraded on an earlier turn under a hold; this turn names X while
    the licence is still down at the apply's recompute: refused and stamped.
    Housekeeping ends the hold; the final recompute leaves the record equal
    to the one after the apply. The next turn's ref registers X by name."""
    case, held_by = _held_by_housekeeping()
    eng = _engine()
    _apply_sync(case, eng, solutions_to_add=_fix())
    (x,) = case.proposed_actions
    assert (x.action_type, x.downgrade_reason) == (_DIAG, WHY_OPEN_DOWNGRADE_REASON)

    case.current_turn += 1
    eng = _engine()
    metadata = _apply_sync(
        case,
        eng,
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=x.action_id
        ),
    )
    after_apply = _r1_record(case, metadata)
    assert (x.action_type, x.state, x.reported_done_in_turn) == (
        _DIAG,
        "pending",
        case.current_turn,
    )
    held_by.state = HypothesisState.RETIRED  # as ``retire_if_aged_out`` does
    asyncio.run(_final_recompute(eng.responses, case, metadata))
    assert _solution_cause_validated(case), "premise: the licence holds now"
    assert _r1_record(case, metadata) == after_apply
    assert case.action_attempts == []

    case.current_turn += 1
    metadata = _apply_sync(
        case,
        _engine(),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=x.action_id
        ),
    )
    assert (x.action_type, x.state, x.accepted_in_turn) == (
        _SOL,
        "accepted",
        case.current_turn,
    ), _notices_of(case, metadata)
    assert x.reported_done_in_turn == case.current_turn - 1  # kept
    assert [a.action_id for a in case.action_attempts] == [x.action_id]
    assert len(case.proposed_actions) == 1


@pytest.mark.asyncio
async def test_row7_an_unjustified_named_registration_changes_nothing(monkeypatch):
    """Critique row 7: no upgrade, no stamp, a pending Y untouched."""
    from faultmaven.core.investigation.milestone_engine.stage_gates import (
        FIX_JUSTIFICATION_KEY,
    )

    case, x = await _a_reported()
    case.current_turn = 14
    x.reported_done_in_turn = None  # unstamped: the route must not stamp it
    y = ProposedAction(
        case_id=case.case_id,
        action_type=_SOL,
        description="Roll back the billing-exporter package",
        proposed_in_turn=10,
    )
    case.proposed_actions.append(y)
    metadata = _meta()
    metadata[FIX_JUSTIFICATION_KEY] = "no evidence shows the fix was run"
    await _apply(
        case,
        metadata,
        root_cause_conclusion=_rcc(),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=x.action_id
        ),
    )
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", None)
    assert x.downgrade_reason is not None
    assert (y.state, y.action_type) == ("pending", _SOL)
    assert case.action_attempts == []
