"""A fix withdrawn before its cause was established is named once the cause
is (#3382, Run A turns 3-16, ``case_8889fae2d03d``).

The model offered the fix at T3, before the root cause was established, so
M5 withdrew it ``license_lost`` in the same turn. The cause was identified at
T6. Nothing rendered the withdrawn fix afterwards: it was neither pending nor
a change the user reported, so when the user said they had carried it out
(T9) the model had no ACTION_ID to name, the acceptance was refused as naming
"no action on this case", and the stall notice (T13-T15) asked for a
proposal in generic words.

While M5's licence holds, a SOLUTION withdrawn ``license_lost`` that nothing
has carried since (``withdrawn_for_licence``) is named by its ACTION_ID with
its re-proposal route (a ref to it never registers it, ruled 2026-10-21):
beside ``<pending_action>``, in that refusal, and in the ``solution_proposed``
stall text.
"""

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.milestone_engine import stage_gates
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    decide_fix_acceptance,
)
from faultmaven.core.investigation.progress_monitor import ProgressMonitor
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    _withdrawn_fixes_line,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    withdrawn_for_licence,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)

pytestmark = pytest.mark.unit

_FIX = "set ExecStart to /usr/bin/billing-exporter, reload systemd, restart"


def _withdrawn(case, **overrides) -> ProposedAction:
    fields = dict(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description=_FIX,
        proposed_in_turn=3,
        state="superseded",
        superseded_reason="license_lost",
        superseded_in_turn=3,
    )
    fields.update(overrides)
    action = ProposedAction(**fields)
    case.proposed_actions.append(action)
    return action


def _run_a():
    """The cause identified at 5, the T3 fix withdrawn ``license_lost``."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    assert case.progress.cause_state == CauseState.IDENTIFIED, "premise"
    return case, _withdrawn(case)


def _accept(case, metadata, ref, held=None):
    """A response setting solution_accepted with ``ref``, through THE
    acceptance decision; ``held``: a hold turn's staged entries."""
    m = SimpleNamespace(
        solution_accepted=True, accepted_action_ref=ref, accepted_fix_reported_in=None
    )
    return decide_fix_acceptance(case, m, metadata, held=held)


def _feedback(metadata) -> str:
    return "\n".join(str(v) for v in metadata.values())


def test_the_withdrawn_fix_is_named_beside_the_pending_action():
    case, action = _run_a()
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    assert action.action_id in line and _FIX in line
    assert "re-propose it, with its description unchanged" in line
    assert "accepted_action_ref new_index_N" in line


def test_a_done_naming_nothing_is_told_the_withdrawn_fix():
    """T9: the ref names no action on the case; the refusal names the
    withdrawn fix and how its report registers."""
    case, action = _run_a()
    metadata: dict = {}
    assert _accept(case, metadata, "<pending_action action id not given>") is None
    text = _feedback(metadata)
    assert "names no action on this case" in text
    assert action.action_id in text and "new_index_N" in text


def test_the_solution_proposed_stall_names_it():
    case, action = _run_a()
    text = ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed")
    assert action.action_id in text
    assert (
        ProgressMonitor._withdrawn_fix_pending_text(case, "solution_accepted") is None
    )


def test_nothing_is_named_while_the_licence_is_down():
    case, _root, _hyp = _identified_case()
    _withdrawn(case)
    # The cause not established, and the symptom unverified, which every
    # backstop leg of M5's licence needs.
    case.progress.cause_state = CauseState.CANDIDATES
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    assert withdrawn_for_licence(case), "premise: withdrawn"
    assert _withdrawn_fixes_line(case, NarrationFold(case)) == ""
    assert (
        ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed") is None
    )
    metadata: dict = {}
    _accept(case, metadata, "act_unknown")
    assert "Withdrawn while" not in _feedback(metadata)


@pytest.mark.parametrize("later", ["pending", "accepted", "stale", "reported"])
def test_a_later_copy_of_the_same_fix_ends_the_naming(later):
    """Re-proposed, downgraded and retired, registered, or reported carried
    out under a later action: that action carries the fix now."""
    case, _action = _run_a()
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=(
                InvestigationActionType.SOLUTION
                if later in ("pending", "accepted")
                else InvestigationActionType.DIAGNOSTIC
            ),
            description=_FIX,
            proposed_in_turn=7,
            state={"stale": "superseded", "reported": "superseded"}.get(later, later),
            superseded_reason={"stale": "stale_pending", "reported": "reproposal"}.get(
                later
            ),
            accepted_in_turn=8 if later == "accepted" else None,
            reported_done_in_turn=9 if later == "reported" else None,
            downgrade_reason="M5" if later in ("stale", "reported") else None,
        )
    )
    assert withdrawn_for_licence(case) == []
    assert _withdrawn_fixes_line(case, NarrationFold(case)) == ""


def test_an_unrelated_later_fix_does_not_hide_it():
    """A different fix offered later is no carrier of this one: Run A's
    failure would come back the moment the model offered anything else."""
    case, action = _run_a()
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description="raise RestartSec to 10",
            proposed_in_turn=7,
            state="pending",
        )
    )
    assert withdrawn_for_licence(case) == [action]


def test_the_list_is_bounded_and_claims_nothing_about_the_cause():
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    for i in range(5):
        _withdrawn(case, description=f"fix number {i} " + "x" * 400)
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    assert "(and 2 earlier)" in line and "fix number 4" in line
    assert "fix number 1" not in line and "..." in line
    assert "established now" not in line
    assert "accepted_fix_reported_in previous_message" in line


def test_a_done_with_no_ref_is_told_the_withdrawn_fix():
    """The model had nothing to name, so it may send no ref at all."""
    case, action = _run_a()
    metadata: dict = {}
    assert _accept(case, metadata, None) is None
    text = _feedback(metadata)
    assert action.action_id in text and "new_index_N" in text


def test_a_withdrawn_fix_the_user_reported_is_left_to_user_changes():
    """A report of carrying it out is stamped and rendered in <user_changes>,
    whose re-proposal line names the route already."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    _withdrawn(case, reported_done_in_turn=9)
    assert withdrawn_for_licence(case) == []


def test_a_reproposal_withdrawn_or_a_mitigation_is_not_named():
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    _withdrawn(case, superseded_reason="reproposal")
    _withdrawn(case, action_type=InvestigationActionType.MITIGATION)
    assert withdrawn_for_licence(case) == []


@pytest.mark.parametrize("held", [None, []], ids=["live", "hold"])
def test_only_a_live_turn_names_it_in_a_refusal(monkeypatch, held):
    """On a hold turn nothing registers (INV-49), so the refusal offers no
    route; on a live turn the decision's licence decides."""
    case, _action = _run_a()
    seen = {}

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return None

    monkeypatch.setattr(stage_gates, "_resolve_fix_identity", spy)
    _accept(case, {}, None, held=held)
    assert seen["name_withdrawn"] is (held is None)


@pytest.mark.parametrize("bearer", ["reported_earlier", "rejected_later"])
def test_a_fix_with_a_record_elsewhere_is_not_named(bearer):
    """Reported carried out on an earlier bearer (``<user_changes>`` names
    it), or re-proposed and declined by the user: whatever the position."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    if bearer == "reported_earlier":
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description=_FIX,
                proposed_in_turn=2,
                reported_done_in_turn=9,
                state="pending",
                downgrade_reason="M5",
            )
        )
    _withdrawn(case)
    if bearer == "rejected_later":
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=7,
                state="rejected",
            )
        )
    assert withdrawn_for_licence(case) == []


def test_a_fix_withdrawn_again_is_named_as_the_newest():
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    _withdrawn(case, description="fix A", superseded_in_turn=3)
    for turn, name in ((4, "B"), (5, "C"), (6, "D")):
        _withdrawn(case, description=f"fix {name}", superseded_in_turn=turn)
    again = _withdrawn(case, description="fix A", superseded_in_turn=10)
    withdrawn = withdrawn_for_licence(case)
    assert withdrawn[-1] is again
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    assert again.action_id in line and "(and 1 earlier)" in line


def test_an_earlier_copy_is_history_a_later_one_is_the_record():
    """An earlier retired DIAGNOSTIC copy (M5 downgraded, shadow-retired
    ``stale_pending``) leaves the newer withdrawal named; a later copy
    superseded by a re-proposal (the model replaced the fix) ends it."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description=_FIX,
            proposed_in_turn=2,
            state="superseded",
            superseded_reason="stale_pending",
            downgrade_reason="M5",
        )
    )
    withdrawn = _withdrawn(case, superseded_in_turn=8)
    assert withdrawn_for_licence(case) == [withdrawn]
    _withdrawn(case, superseded_reason="reproposal", superseded_in_turn=10)
    assert withdrawn_for_licence(case) == []


def test_a_registered_fix_withdrawn_again_is_not_named():
    """Registered earlier (accepted), re-offered and withdrawn later: the fix
    is on record as registered, so no re-proposal is asked for."""
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description=_FIX,
            proposed_in_turn=2,
            accepted_in_turn=3,
            state="accepted",
        )
    )
    _withdrawn(case, superseded_in_turn=8)
    assert withdrawn_for_licence(case) == []
