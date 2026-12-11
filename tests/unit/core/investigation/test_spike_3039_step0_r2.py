"""SPIKE #3039 R2 Step 0: a reworded registration of a reported change.

``case_cfc0f65f5ce8`` (A): the fix M5 downgraded while the why was open
(``act_2349c8d7dfb0``) is reported carried out and stamped; the cause is
identified later; at turn 14 the fix registers as a SOLUTION under another
wording (``act_756c8be147a3``, ``accepted_fix_reported_in=previous_message``
so ``accepted_in_turn`` 13). The ruling names three facts that follow on main.
Each is written here as the assertion R2's acceptance makes, so on main it
FAILS; ``test_b_*`` records what a ref to the stamped DIAGNOSTIC does today.

Through the real apply path (``_apply_investigation_updates``), chain emission
stubbed as the #3039 tests do (R2 does not touch the chain). No model call.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.milestone_engine import response_application
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    is_workaround_downgrade,
    solution_licence_leg,
)
from faultmaven.core.investigation.milestone_engine.terminal_proposals import (
    _refuse_deferral_over_applied_fix,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    USER_CHANGES_REGISTER_LINE,
    user_changes_block,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates
from faultmaven.modules.case.contracts import (
    SolutionFeasible,
    reported_change_turns,
    unregistered_reported_changes,
)
from faultmaven.modules.case.domain.models.solution import (
    InvestigationActionType,
    fix_identity,
)
from tests.unit.core.investigation.test_m5_recovery_1679 import (
    _downgraded_case,
    _meta,
)
from tests.unit.core.investigation.test_user_reported_changes_3039 import (
    _absence_row,
    _apply,
    _diagnostic,
    _fix_entry,
    _Fold,
    _notices,
    _verified_on,
)

pytestmark = pytest.mark.unit

#: A's two wordings (``act_2349c8d7dfb0`` / ``act_756c8be147a3``), shortened.
_REPORTED = (
    "Correct the local systemd unit ExecStart to /usr/bin/billing-exporter and "
    "restart billing-exporter; reported as carried out with active service and "
    "target afterward."
)
_REGISTERED = (
    "Correct the local systemd unit ExecStart to /usr/bin/billing-exporter and "
    "restart billing-exporter"
)


@pytest.fixture(autouse=True)
def _stub_chain_emission(monkeypatch):
    monkeypatch.setattr(
        response_application, "_apply_chain_emission", lambda *a, **k: None
    )
    monkeypatch.setattr(
        response_application, "_nudge_ambiguous_orphan_chains", lambda *a, **k: None
    )


def _rcc():
    return SimpleNamespace(
        root_cause="ExecStart points at a binary the upgrade moved",
        mechanism="systemd cannot exec the configured path (203/EXEC)",
        evidence_ids=["ev_000000000001"],
        likelihood=0.85,
    )


async def _a_reported(case=None):
    """A through turn 4: the why-open DIAGNOSTIC under the reported wording,
    reported carried out by ref (stamped), and the symptom seen gone after."""
    case = case or _downgraded_case()  # current_turn 5, DIAGNOSTIC from t4
    _verified_on(case)
    action = _diagnostic(case)
    action.description = _REPORTED
    action.downgrade_reason = WHY_OPEN_DOWNGRADE_REASON
    case.current_turn = 4
    await _apply(
        case,
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=action.action_id
        ),
    )
    assert action.reported_done_in_turn == 4, "premise: stamped"
    _absence_row(case, turn=4)  # A's symptom_absence row, turn 4
    return case, action


async def _a_t14(wording: str = _REGISTERED):
    """A's turn 14: the cause established, the change re-proposed under the
    shorter wording and accepted by new_index_0, declared previous_message."""
    case, reported = await _a_reported()
    case.current_turn = 14
    metadata = await _apply(
        case,
        root_cause_conclusion=_rcc(),
        solutions_to_add=_fix_entry(wording),
        milestones=MilestoneUpdates(
            solution_accepted=True,
            accepted_action_ref="new_index_0",
            accepted_fix_reported_in="previous_message",
        ),
    )
    (registered,) = [
        a
        for a in case.proposed_actions
        if a.action_type == InvestigationActionType.SOLUTION
    ]
    # Premise: A's end state for the two actions.
    assert registered.state == "accepted"
    assert (registered.accepted_in_turn, registered.registered_in_turn) == (13, 14)
    assert reported.reported_done_in_turn == 4
    assert reported.state != "accepted"
    return case, reported, registered, metadata


def _state(case, reported, registered):
    return {
        "reported": (
            reported.action_id,
            reported.state,
            reported.reported_done_in_turn,
        ),
        "registered": (
            registered.action_id,
            registered.state,
            registered.accepted_in_turn,
            registered.registered_in_turn,
        ),
        "reported_change_turns": reported_change_turns(case),
        "unregistered": [a.action_id for a in unregistered_reported_changes(case)],
    }


@pytest.mark.asyncio
class TestATurn14Facts:
    async def test_fact_1_the_change_is_listed_once_and_no_report_stays_open(self):
        case, reported, registered, _ = await _a_t14()
        block = user_changes_block(case, _Fold(leg="chain"))
        print("STATE", _state(case, reported, registered))
        print("BLOCK\n" + block)
        unmet = [
            clause
            for clause, ok in (
                ("reported_change_turns empty", reported_change_turns(case) == []),
                (
                    "<user_changes> lists one change",
                    block.count("Correct the local systemd unit ExecStart") == 1,
                ),
            )
            if not ok
        ]
        assert unmet == [], (unmet, _state(case, reported, registered), block)

    async def test_fact_2_the_register_line_is_gone(self):
        case, reported, registered, _ = await _a_t14()
        block = user_changes_block(case, _Fold(leg="chain"))
        assert USER_CHANGES_REGISTER_LINE not in block, block

    async def test_fact_3_the_deferral_refusal_reads_one_fix(self):
        """The t4 report is seen working (absence row at t4, bound to the
        problem); the registration at 13 has no row after it. Read as one
        fix, its run is seen working and nothing blocks: refused (NOW). Read
        as two, the registered wording blocks: DEFERRED stands."""
        # Positive control: the same turn under the reported wording verbatim
        # (one fix identity) is refused, so the machinery can refuse here.
        control, _r, _g, _ = await _a_t14(wording=_REPORTED)
        control.progress.solution_feasible = SolutionFeasible.DEFERRED
        _refuse_deferral_over_applied_fix(control, _meta())
        assert control.progress.solution_feasible == SolutionFeasible.NOW, "control"

        case, reported, registered, _ = await _a_t14()
        bearers = {
            fix_identity(a.description)
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.SOLUTION
            or (
                a.action_type == InvestigationActionType.DIAGNOSTIC
                and a.downgrade_reason
                and not is_workaround_downgrade(a)
            )
        }
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        metadata = _meta()
        _refuse_deferral_over_applied_fix(case, metadata)
        observed = {
            "fix_identities_read": len(bearers),
            "solution_feasible": case.progress.solution_feasible,
            "notices": _notices(case, metadata),
            **_state(case, reported, registered),
        }
        print("OBSERVED", observed)
        unmet = [
            clause
            for clause, ok in (
                ("one fix identity read", len(bearers) == 1),
                (
                    "deferral refused",
                    case.progress.solution_feasible == SolutionFeasible.NOW,
                ),
            )
            if not ok
        ]
        assert unmet == [], (unmet, observed)


@pytest.mark.asyncio
async def test_b_a_ref_naming_the_stamped_diagnostic_while_the_licence_holds():
    """R2 (b), observation only: the cause is established (rcc leg, which
    licenses a SOLUTION this turn — the control below shows it), and the
    response sets solution_accepted naming the stamped DIAGNOSTIC by id."""
    case, reported = await _a_reported()
    case.current_turn = 14
    metadata = await _apply(
        case,
        root_cause_conclusion=_rcc(),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=reported.action_id
        ),
    )
    text = _notices(case, metadata)
    licence = solution_licence_leg(case)
    observed = {
        "licence_leg": licence,
        "solution_accepted": case.progress.solution_accepted,
        "reported": (
            reported.action_type,
            reported.state,
            reported.reported_done_in_turn,
            reported.accepted_in_turn,
        ),
        "actions": [
            (a.action_id, a.action_type, a.state) for a in case.proposed_actions
        ],
        "attempts": case.action_attempts,
        "reported_change_turns": reported_change_turns(case),
        "cause_state": case.progress.cause_state,
        "notices": text,
    }
    print("OBSERVED", observed)
    assert licence is not None, observed  # the licence holds on this state
    # R2 spike: the ref registers the stamped DIAGNOSTIC by name, in place:
    # one action, a SOLUTION accepted at this turn, its stamp kept.
    assert case.progress.solution_accepted is True, observed
    assert (reported.action_type, reported.state, reported.accepted_in_turn) == (
        InvestigationActionType.SOLUTION,
        "accepted",
        14,
    )
    assert reported.reported_done_in_turn == 4
    assert reported.downgrade_reason is None
    assert [a.action_id for a in case.action_attempts] == [reported.action_id]
    assert [a.action_id for a in case.proposed_actions] == [reported.action_id]
    assert reported_change_turns(case) == []
    assert "'solution_accepted' was not registered" not in text

    # Control: the licence does hold this turn — the same fix re-proposed
    # verbatim by new_index_0 registers.
    control, creported = await _a_reported()
    control.current_turn = 14
    await _apply(
        control,
        root_cause_conclusion=_rcc(),
        solutions_to_add=_fix_entry(_REPORTED),
        milestones=MilestoneUpdates(
            solution_accepted=True, accepted_action_ref="new_index_0"
        ),
    )
    assert control.progress.solution_accepted is True
    assert reported_change_turns(control) == []
