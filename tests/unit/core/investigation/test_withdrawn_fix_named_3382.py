"""A fix withdrawn before its cause was established, and shown nowhere else,
is named (#3382, Run A turns 3-16, ``case_8889fae2d03d``).

The model offered the fix at T3, before the root cause was established, so
M5 withdrew it ``license_lost`` in the same turn. The cause was identified at
T6. Nothing showed the withdrawn fix afterwards, so when the user said they
had carried it out (T9) the model had no ACTION_ID to name, the acceptance
was refused as naming "no action on this case", and the stall notice
(T13-T15) asked for a proposal in generic words.

THE rule (``stage_gates.unshown_withdrawn_fixes``): a fix (``fix_identity``)
is named while its newest SOLUTION bearer is superseded ``license_lost`` and
no action bearing it is shown to the model this turn (the one
``<pending_action>`` shows, the ``<user_changes>`` rows shown) or accepted.
"Shown" is read from the renderers' own selections and route lines, never
guessed from action states: four review rounds of state-based rules each
missed a case. The property: for every such fix, exactly one of its ids
reaches the model with a way to register it. A route that needs a fix's
exact text (a re-proposal registers by ``fix_identity``) shows it whole.
"""

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.milestone_engine import stage_gates
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    decide_fix_acceptance,
    shown_pending_action,
    shown_user_changes,
    unshown_withdrawn_fixes,
)
from faultmaven.core.investigation.progress_monitor import ProgressMonitor
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    _SYSTEM_FEEDBACK_CAP_FALLBACK,
    USER_CHANGES_REGISTER_LINE,
    USER_CHANGES_REPROPOSE_LINE,
    _if_carried_out,
    _whole_notices,
    _withdrawn_fixes_line,
    user_changes_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    CauseState,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    fix_identity,
)
from faultmaven.utils.token_estimation import estimate_tokens_fallback
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)

pytestmark = pytest.mark.unit

_FIX = "set ExecStart to /usr/bin/billing-exporter, reload systemd, restart"
_SOL = InvestigationActionType.SOLUTION
_DIAG = InvestigationActionType.DIAGNOSTIC
_MIT = InvestigationActionType.MITIGATION


def _act(case, kind=_SOL, description=_FIX, **fields) -> ProposedAction:
    fields.setdefault("proposed_in_turn", 3)
    fields.setdefault("state", "pending")
    action = ProposedAction(
        case_id=case.case_id, action_type=kind, description=description, **fields
    )
    case.proposed_actions.append(action)
    return action


def _withdrawn(case, description=_FIX, turn=3, **fields) -> ProposedAction:
    return _act(
        case,
        _SOL,
        description,
        state="superseded",
        superseded_reason="license_lost",
        superseded_in_turn=turn,
        **fields,
    )


def _identified():
    case, _root, _hyp = _identified_case()
    _recompute_at(case, 5)
    assert case.progress.cause_state == CauseState.IDENTIFIED, "premise"
    return case


def _unidentified():
    case, _root, _hyp = _identified_case()
    case.progress.cause_state = CauseState.CANDIDATES
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    return case


def _run_a():
    case = _identified()
    return case, _withdrawn(case)


def _ids_reaching_the_model(case) -> dict:
    """Each fix identity's ids the prompt shows with a way to register them:
    the ``<pending_action>`` action when its cue registers a fix (read from
    the rendered cue), the unregistered ``<user_changes>`` rows the rendered
    block's re-propose line (a SOLUTION row) or register line (a fix a ref
    registers by name) covers, and ``<withdrawn_fixes>``."""
    reached: dict = {}
    fold = NarrationFold(case)
    shown = []
    selected = shown_pending_action(case)
    if selected is not None and (
        selected.action_type == _SOL
        or "registers it as the fix" in _if_carried_out(case, selected, fold)
    ):
        shown.append(selected)
    block = user_changes_block(case, fold)
    for _turn, a, registered in shown_user_changes(case)[0]:
        if registered:
            continue
        if (a.action_type == _SOL and USER_CHANGES_REPROPOSE_LINE in block) or (
            a.action_type == _DIAG
            and not a.action_type == _SOL
            and USER_CHANGES_REGISTER_LINE in block
            and stage_gates.registers_by_name(case, a)
        ):
            shown.append(a)
    line = _withdrawn_fixes_line(case, fold)
    shown += [a for a in case.proposed_actions if a.action_id in line]
    for action in shown:
        reached.setdefault(fix_identity(action.description), set()).add(
            action.action_id
        )
    return reached


def _expects_one(case) -> set:
    """The fixes the rule covers: newest SOLUTION bearer withdrawn
    ``license_lost``, none accepted."""
    solutions: dict = {}
    for a in case.proposed_actions:
        if a.action_type == _SOL:
            solutions.setdefault(fix_identity(a.description), []).append(a)
    accepted = {
        fix_identity(a.description)
        for a in case.proposed_actions
        if a.state == "accepted" and a.action_type == _SOL
    }
    return {
        identity
        for identity, bearers in solutions.items()
        if bearers[-1].superseded_reason == "license_lost"
        and bearers[-1].state == "superseded"
        and identity not in accepted
    }


# ---------------------------------------------------------------------------
# The matrix of bearer sequences (the four review rounds and the ruling)
# ---------------------------------------------------------------------------


def _shape_run_a(case):
    _withdrawn(case)


def _shape_unrelated_later_pending(case):
    _withdrawn(case)
    _act(case, _SOL, "raise RestartSec to 10", proposed_in_turn=7)


def _shape_unrelated_later_accepted(case):
    _withdrawn(case)
    _act(case, _SOL, "raise RestartSec to 10", state="accepted", accepted_in_turn=8)


def _shape_earlier_accepted(case):
    _act(case, _SOL, state="accepted", proposed_in_turn=2, accepted_in_turn=2)
    _withdrawn(case, turn=8)


def _shape_earlier_reported(case):
    _act(
        case, _DIAG, proposed_in_turn=2, reported_done_in_turn=9, downgrade_reason="M5"
    )
    _withdrawn(case, turn=8)


def _shape_older_retired_copy(case):
    _act(
        case,
        _DIAG,
        proposed_in_turn=2,
        state="superseded",
        superseded_reason="stale_pending",
        downgrade_reason="M5",
    )
    _withdrawn(case, turn=8)


def _shape_replaced_by_the_model(case):
    _withdrawn(case)
    _act(
        case,
        _SOL,
        proposed_in_turn=8,
        state="superseded",
        superseded_reason="reproposal",
        superseded_in_turn=10,
    )
    _act(case, _SOL, "raise RestartSec to 10", proposed_in_turn=10)


def _shape_same_mitigation_selected(case):
    _act(case, _MIT, proposed_in_turn=2)
    _withdrawn(case, turn=5)


def _shape_same_mitigation_shadowed(case):
    _act(case, _MIT, proposed_in_turn=2)
    _withdrawn(case, turn=5)
    _act(case, _MIT, "restart the exporter", proposed_in_turn=6)


def _shape_newest_stale_copy(case):
    _withdrawn(case)
    _act(
        case,
        _DIAG,
        proposed_in_turn=4,
        state="superseded",
        superseded_reason="stale_pending",
        downgrade_reason="M5",
    )


def _shape_pending_copy_selected(case):
    _withdrawn(case)
    _act(case, _DIAG, proposed_in_turn=4, downgrade_reason="M5")


def _shape_pending_copy_shadowed(case):
    _withdrawn(case)
    _act(case, _DIAG, proposed_in_turn=4, downgrade_reason="M5")
    _act(case, _MIT, "restart the exporter", proposed_in_turn=5)


def _shape_withdrawn_twice(case):
    _withdrawn(case, turn=3)
    _withdrawn(case, turn=9)


def _shape_reported_pushed_out(case):
    _withdrawn(case, reported_done_in_turn=4)
    for i in range(9):
        _act(
            case,
            _DIAG,
            f"step {i}",
            proposed_in_turn=5 + i,
            reported_done_in_turn=5 + i,
            downgrade_reason="M5",
        )


def _shape_declined_relief_same_words(case):
    _withdrawn(case)
    _act(case, _MIT, proposed_in_turn=6, state="rejected")


def _shape_accepted_mitigation_same_words(case):
    _act(case, _MIT, state="accepted", proposed_in_turn=2, accepted_in_turn=2)
    _withdrawn(case, turn=5)


def _shape_reported_workaround_same_words(case):
    _act(
        case,
        _DIAG,
        proposed_in_turn=2,
        reported_done_in_turn=3,
        downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    )
    _withdrawn(case, turn=5)


def _shape_copy_selected_but_shadowed_by_the_withdrawal(case):
    """An M5 copy proposed the same turn, before the SOLUTION: it is the
    pending action shown, but the newer SOLUTION bears its fix, so its cue
    registers no fix (round 6)."""
    _act(case, _DIAG, proposed_in_turn=3, downgrade_reason="M5")
    _withdrawn(case, turn=3)


_SHAPES = [
    _shape_run_a,
    _shape_unrelated_later_pending,
    _shape_unrelated_later_accepted,
    _shape_earlier_accepted,
    _shape_earlier_reported,
    _shape_older_retired_copy,
    _shape_replaced_by_the_model,
    _shape_same_mitigation_selected,
    _shape_same_mitigation_shadowed,
    _shape_newest_stale_copy,
    _shape_pending_copy_selected,
    _shape_pending_copy_shadowed,
    _shape_withdrawn_twice,
    _shape_reported_pushed_out,
    _shape_declined_relief_same_words,
    _shape_accepted_mitigation_same_words,
    _shape_reported_workaround_same_words,
    _shape_copy_selected_but_shadowed_by_the_withdrawal,
]


@pytest.mark.parametrize("shape", _SHAPES, ids=lambda f: f.__name__[7:])
def test_every_withdrawn_fix_reaches_the_model_exactly_once(shape):
    case = _identified()
    shape(case)
    reached = _ids_reaching_the_model(case)
    for identity in _expects_one(case):
        assert len(reached.get(identity, set())) == 1, (identity, reached)
    named = {fix_identity(a.description) for a in unshown_withdrawn_fixes(case)}
    assert named <= _expects_one(case)


def test_the_model_s_replacement_names_nothing():
    case = _identified()
    _shape_replaced_by_the_model(case)
    assert unshown_withdrawn_fixes(case) == []


def test_withdrawn_twice_names_the_newest():
    case = _identified()
    _shape_withdrawn_twice(case)
    (named,) = unshown_withdrawn_fixes(case)
    assert named.superseded_in_turn == 9


# ---------------------------------------------------------------------------
# The three sites, their gates and their parity
# ---------------------------------------------------------------------------


def _accept(case, metadata, ref, held=None):
    m = SimpleNamespace(
        solution_accepted=True, accepted_action_ref=ref, accepted_fix_reported_in=None
    )
    return decide_fix_acceptance(case, m, metadata, held=held)


def _feedback(metadata) -> str:
    return "\n".join(str(v) for v in metadata.values())


def test_run_a_the_route_is_shown_before_and_after_the_done():
    case, action = _run_a()
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    assert action.action_id in line and _FIX in line
    assert "re-propose it, with its description unchanged" in line
    assert "accepted_fix_reported_in previous_message" in line
    assert "established now" not in line
    for ref in ("<pending_action action id not given>", None):
        metadata: dict = {}
        assert _accept(case, metadata, ref) is None
        assert action.action_id in _feedback(metadata)
    stall = ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed")
    assert action.action_id in stall


@pytest.mark.parametrize("shape", _SHAPES, ids=lambda f: f.__name__[7:])
def test_the_refusal_and_the_stall_text_name_what_the_block_names(shape):
    case = _identified()
    shape(case)
    ids = {a.action_id for a in unshown_withdrawn_fixes(case)[-3:]}
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    stall = ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed") or ""
    metadata: dict = {}
    _accept(case, metadata, "<no such action>")
    refusal = _feedback(metadata)
    for action in case.proposed_actions:
        expected = action.action_id in ids
        assert (action.action_id in line) == expected, action.action_id
        assert (action.action_id in stall) == expected, action.action_id
        if expected:
            assert action.action_id in refusal


def test_nothing_is_named_while_the_cause_is_not_established():
    case, _root, _hyp = _identified_case()
    _withdrawn(case)
    case.progress.cause_state = CauseState.CANDIDATES
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    assert unshown_withdrawn_fixes(case), "premise: the rule alone names it"
    assert _withdrawn_fixes_line(case, NarrationFold(case)) == ""
    assert (
        ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed") is None
    )
    metadata: dict = {}
    _accept(case, metadata, "act_unknown")
    assert "Withdrawn while" not in _feedback(metadata)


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


def test_the_list_is_bounded():
    case = _identified()
    for i in range(5):
        _withdrawn(case, description=f"fix number {i} " + "x" * 400, turn=3 + i)
    line = _withdrawn_fixes_line(case, NarrationFold(case))
    assert "(and 2 earlier)" in line and "fix number 4" in line
    assert "fix number 1" not in line and "..." not in line


def _nine_later_reports(case, start=5):
    for i in range(9):
        _act(
            case,
            _DIAG,
            f"step {i}",
            proposed_in_turn=start + i,
            reported_done_in_turn=start + i,
            downgrade_reason="M5",
        )


def test_a_reported_withdrawal_pushed_out_of_user_changes_is_named():
    """``<user_changes>`` shows the newest eight rows: a withdrawn fix whose
    report row fell off is shown nowhere, so it is named."""
    case = _identified()
    withdrawn = _withdrawn(case, reported_done_in_turn=4)
    _nine_later_reports(case)
    assert unshown_withdrawn_fixes(case) == [withdrawn]


def test_a_registered_fix_pushed_out_of_user_changes_is_still_not_named():
    """Registered (accepted) is a record whatever the list shows."""
    case = _identified()
    _act(case, _SOL, state="accepted", proposed_in_turn=2, accepted_in_turn=2)
    _withdrawn(case, turn=4)
    _nine_later_reports(case)
    assert unshown_withdrawn_fixes(case) == []


@pytest.mark.parametrize(
    "shape",
    [
        _shape_same_mitigation_selected,
        _shape_accepted_mitigation_same_words,
        _shape_reported_workaround_same_words,
    ],
    ids=lambda f: f.__name__[7:],
)
def test_a_same_wording_relief_does_not_hide_the_fix(shape):
    """A MITIGATION or a workaround with the fix's words gives no way to
    register the fix, so the withdrawal is still named."""
    case = _identified()
    shape(case)
    assert len(unshown_withdrawn_fixes(case)) == 1


# ---------------------------------------------------------------------------
# A route that needs the exact text shows it whole (round 7)
# ---------------------------------------------------------------------------
_LONG = "set ExecStart to /usr/bin/billing-exporter " + " ".join(
    f"--flag-{i}=value-{i}" for i in range(100)
)


def test_a_long_withdrawn_fix_is_shown_whole_and_its_re_proposal_registers():
    case, action = _run_a()
    action.description = _LONG
    assert 1800 < len(_LONG) <= 2000, "premise: near the 2000-char bound"
    fold = NarrationFold(case)
    metadata: dict = {}
    _accept(case, metadata, None)
    surfaces = {
        "block": _withdrawn_fixes_line(case, fold),
        "stall": ProgressMonitor._withdrawn_fix_pending_text(case, "solution_proposed"),
        "refusal": _feedback(metadata),
    }
    for name, text in surfaces.items():
        assert _LONG in text, name
    re_proposal = _act(case, _SOL, _LONG, state="accepted", accepted_in_turn=10)
    assert fix_identity(re_proposal.description) == fix_identity(action.description)
    assert unshown_withdrawn_fixes(case) == []


def test_the_refusal_naming_a_long_fix_survives_the_feedback_cap():
    case, action = _run_a()
    action.description = _LONG
    metadata: dict = {}
    _accept(case, metadata, None)
    refusal = _feedback(metadata)
    kept = _whole_notices(
        [refusal],
        "SYSTEM FEEDBACK",
        "",
        _SYSTEM_FEEDBACK_CAP_FALLBACK,
        estimate_tokens_fallback,
    )
    assert refusal in kept


def test_a_downgraded_row_shadowed_by_the_withdrawal_leaves_the_fix_named():
    """The row's fix a newer SOLUTION bears is not registered by name, and
    the re-propose line is written for SOLUTION rows: the withdrawal is
    named, and the block prints no re-propose line."""
    case = _identified()
    _act(
        case, _DIAG, proposed_in_turn=2, reported_done_in_turn=9, downgrade_reason="M5"
    )
    withdrawn = _withdrawn(case, turn=8)
    fold = NarrationFold(case)
    assert withdrawn.action_id in _withdrawn_fixes_line(case, fold)
    block = user_changes_block(case, fold)
    assert USER_CHANGES_REPROPOSE_LINE not in block
    assert USER_CHANGES_REGISTER_LINE not in block


@pytest.mark.parametrize("identified", [True, False], ids=["cause", "no_cause"])
def test_a_long_unregistered_solution_row_is_whole_only_beside_its_line(identified):
    case = _identified() if identified else _unidentified()
    _act(case, _SOL, _LONG, proposed_in_turn=2, reported_done_in_turn=3)
    block = user_changes_block(case, NarrationFold(case))
    assert (USER_CHANGES_REPROPOSE_LINE in block) is identified
    assert (_LONG in block) is identified
