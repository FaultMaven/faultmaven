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

import pytest

from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _resolve_fix_identity,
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
    assert (
        _resolve_fix_identity(
            case, "<pending_action action id not given>", [], metadata, holding=False
        )
        is None
    )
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
    _resolve_fix_identity(case, "act_unknown", [], metadata, holding=False)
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
    assert _resolve_fix_identity(case, None, [], metadata, holding=False) is None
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
