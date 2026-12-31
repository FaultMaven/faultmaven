"""A registration can name the reported change it registers (#3039 R2).

``case_cfc0f65f5ce8`` (A): the fix M5 downgraded while the cause was not
established was reported carried out and stamped; the cause was identified
later; the fix then registered as a SOLUTION under another wording, so the
record held one change as two fixes. A ref naming the recorded action's
ACTION_ID now registers it by name, on a live turn while the licence holds
(``registers_by_name``): one fix on the record, its report turn kept as when
it was carried out, the registration dated at its own turn (#3047).

Every row runs through ``_apply_investigation_updates`` (chain emission not
stubbed), and the fix is minted by a real apply with the licence down, so its
``Solution`` row is the mint's. No model call.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.cause_assurance import fix_windows, reported_turn
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    FIX_JUSTIFICATION_KEY,
    _downgraded_fix,
    _solution_cause_validated,
    registers_by_name,
)
from faultmaven.core.investigation.milestone_engine.statement_revision import (
    confirm_revision,
)
from faultmaven.core.investigation.milestone_engine.terminal_proposals import (
    _refuse_deferral_over_applied_fix,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _final_recompute,
)
from faultmaven.core.investigation.narration.replies import closed_line
from faultmaven.core.investigation.narration.statement import (
    Change,
    OutcomeChange,
    _clause,
)
from faultmaven.core.investigation.outcome import (
    WritePoint,
    compute_case_outcome,
    record_case_outcome,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    USER_CHANGES_REGISTER_LINE,
    build_investigation_context,
    user_changes_block,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates, SolutionToAdd
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    AnswerVia,
    ClosureReason,
    EvidenceCategory,
    HypothesisState,
    InvestigationActionType,
    ProblemStatus,
    ProblemVerification,
    ProposedAction,
    SolutionFeasible,
    SolutionType,
    UploadedFile,
    reported_change_turns,
    unregistered_reported_changes,
)
from tests.case_builders import FIX_REPORT, user_said
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)
from tests.unit.core.investigation.bound_rows import _row
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_m5_final_state_3039 import (
    _apply,
    _held,
    _held_by_housekeeping,
    _identified,
    _record,
    _reopened,
    _terminal,
    _whole_turn,
)
from tests.unit.core.investigation.test_m5_recovery_1679 import _case, _meta, _Updates
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _engine,
)
from tests.unit.core.investigation.test_user_reported_changes_3039 import (
    _absence_row,
    _Fold,
    _presence_row,
    _verified_on,
)

pytestmark = pytest.mark.unit

_SOL = InvestigationActionType.SOLUTION
_DIAG = InvestigationActionType.DIAGNOSTIC
#: A's two wordings (``act_2349c8d7dfb0`` / ``act_756c8be147a3``), shortened.
_REPORTED = (
    "Correct the local systemd unit ExecStart to /usr/bin/billing-exporter and "
    "restart billing-exporter; reported as carried out with active service and "
    "target afterward."
)
_REWORDED = (
    "Correct the local systemd unit ExecStart to /usr/bin/billing-exporter and "
    "restart billing-exporter"
)
_OTHER = "Roll back the billing-exporter package"


def _entry(description: str = _REPORTED, node_ref=None) -> list[SolutionToAdd]:
    return [
        SolutionToAdd(
            description=description,
            solution_type=SolutionType.CONFIG_CHANGE,
            estimated_impact="the unit starts",
            risks="low",
            commands=["systemctl daemon-reload"],
            node_ref=node_ref,
        )
    ]


def _accept(ref, **fields) -> MilestoneUpdates:
    return MilestoneUpdates(solution_accepted=True, accepted_action_ref=ref, **fields)


def _rcc():
    return SimpleNamespace(
        root_cause="ExecStart points at a binary the upgrade moved",
        mechanism="systemd cannot exec the configured path (203/EXEC)",
        evidence_ids=["ev_000000000001"],
        likelihood=0.85,
    )


def _at(case, turn: int, **fields) -> dict:
    case.current_turn = turn
    return _apply(case, **fields)


def _minted(turn: int = 3, description: str = _REPORTED):
    """A's fix proposed before any cause: the real mint downgrades it (M5)
    and writes its ``Solution`` row."""
    case = _case(leading_likelihood=0.4)
    _verified_on(case)
    _at(case, turn, solutions_to_add=_entry(description))
    (x,) = case.proposed_actions
    assert (x.action_type, x.state) == (_DIAG, "pending") and x.downgrade_reason
    assert len(case.solutions) == 1, "premise: the mint's Solution row"
    return case, x


def _reported(report_turn: int = 4):
    """A through its report: reported carried out by ref, refused and
    stamped (the licence is down), and seen working after (A's row)."""
    case, x = _minted()
    _at(case, report_turn, milestones=_accept(x.action_id))
    assert x.reported_done_in_turn == report_turn, "premise: stamped"
    _absence_row(case, turn=report_turn)
    return case, x


def _quoted(case, turn: int, fields: dict) -> dict:
    """``fields``, a declared previous message quoting the user's report in
    it (#3652)."""
    if fields.get("accepted_fix_reported_in") != "previous_message":
        return fields
    user_said(case, turn - 1)
    return {**fields, "accepted_fix_report_quote": FIX_REPORT}


def _named(case, x, turn: int = 14, **fields) -> dict:
    """The cause established and the recorded fix named by its ACTION_ID."""
    return _at(
        case,
        turn,
        root_cause_conclusion=_rcc(),
        milestones=_accept(x.action_id, **_quoted(case, turn, fields)),
    )


def _verbatim(case, turn: int = 14, description: str = _REPORTED, **fields) -> dict:
    """The control: the same fix re-proposed verbatim and named by index."""
    return _at(
        case,
        turn,
        root_cause_conclusion=_rcc(),
        solutions_to_add=_entry(description),
        milestones=_accept("new_index_0", **_quoted(case, turn, fields)),
    )


def _notices(case, metadata) -> str:
    return "\n".join(narrated(case, metadata))


def _refuses_deferral(case) -> bool:
    case.progress.solution_feasible = SolutionFeasible.DEFERRED
    _refuse_deferral_over_applied_fix(case, {})
    return case.progress.solution_feasible == SolutionFeasible.NOW


# --- Row 1: A's shape by name --------------------------------------------


def test_row1_a_by_name_is_one_fix_carried_out_at_its_report_turn():
    """Reported at 4 with the licence down; identified and named at 14. One
    action, registered at 14, its report kept; listed once at 4 as
    registered; no register line; the deferral refusal reads one fix; every
    narration of when it was carried out gives 4."""
    case, x = _reported()
    metadata = _named(case, x)

    assert [a.action_id for a in case.proposed_actions] == [x.action_id]
    assert (x.action_type, x.state, x.accepted_in_turn) == (_SOL, "accepted", 14)
    assert (x.reported_done_in_turn, x.downgrade_reason) == (4, None)
    assert x.registered_in_turn is None
    assert [a.action_id for a in case.action_attempts] == [x.action_id]
    assert "not registered" not in _notices(case, metadata)
    assert reported_change_turns(case) == []

    block = user_changes_block(case, _Fold(leg="rcc"))
    assert block.count(x.action_id) == 1
    assert f"- [T4] {x.action_id}: " in block
    assert "registered as the fix at turn 14" in block
    assert USER_CHANGES_REGISTER_LINE not in block

    assert _refuses_deferral(case)

    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    (attempt,) = [a for a in record.attempts if a.action_id == x.action_id]
    assert (attempt.accepted_in_turn, attempt.reported_in_turn) == (14, 4)
    line = closed_line(ClosureReason.SOLUTION_DEFERRED, "rcc", record.attempts)
    assert "(turn 4)" in line and "(turn 14)" not in line
    assert _clause(Change(OutcomeChange.FIX_CARRIED_OUT, attempt)).endswith(
        "carried out (turn 4)"
    )
    context = "\n".join(str(v) for v in build_investigation_context(case, "x").values())
    assert f"executed turn 14 (reported carried out turn 4)" in context


# --- Row 2: with R1 --------------------------------------------------------


def test_row2_the_turn_that_establishes_the_cause_registers_the_named_fix():
    """The response that establishes the cause also names the recorded fix:
    decided on the state the apply's recompute leaves, so it registers."""
    case, x = _reported()
    _named(case, x, turn=5)
    assert (x.action_type, x.state, x.accepted_in_turn) == (_SOL, "accepted", 5)
    assert x.reported_done_in_turn == 4


def test_row2_a_fix_r1_left_a_solution_registers_by_its_action_id():
    case, x = _minted()
    _at(case, 5, root_cause_conclusion=_rcc(), solutions_to_add=_entry(_OTHER))
    fix = case.proposed_actions[-1]
    assert (fix.action_type, fix.state) == (_SOL, "pending"), "premise"
    _at(case, 6, milestones=_accept(fix.action_id))
    assert (fix.state, fix.accepted_in_turn) == ("accepted", 6)


# --- Row 3: the previous_message decider -----------------------------------


def test_row3_previous_message_over_an_older_report_is_ignored_with_its_line():
    case, x = _reported()
    metadata = _named(case, x, accepted_fix_reported_in="previous_message")
    assert (x.state, x.accepted_in_turn, x.registered_in_turn) == ("accepted", 14, None)
    assert (
        "accepted_fix_reported_in previous_message was ignored: the record holds "
        "the user's report of carrying it out at turn 4, before their previous "
        "message; the fix is dated to turn 14."
    ) in _notices(case, metadata)


def test_row3_control_a_report_in_the_previous_message_dates_there():
    case, x = _reported(report_turn=13)
    _named(case, x, accepted_fix_reported_in="previous_message")
    assert (x.accepted_in_turn, x.registered_in_turn) == (13, 14)


def test_row3_a_report_already_on_record_there_needs_no_quote():
    """#3652: the engine's own stamp places the report at 13."""
    case, x = _reported(report_turn=13)
    _at(
        case,
        14,
        root_cause_conclusion=_rcc(),
        milestones=_accept(x.action_id, accepted_fix_reported_in="previous_message"),
    )
    assert (x.accepted_in_turn, x.registered_in_turn) == (13, 14)


# --- Row 4: negatives ------------------------------------------------------


def test_row4_no_licence_at_turn_end_records_and_registers_nothing():
    case, x = _reported()
    case.current_turn = 14
    metadata = _apply(case, milestones=_accept(x.action_id))
    assert not _solution_cause_validated(case), "premise"
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", 4)
    assert case.action_attempts == []
    assert "'solution_accepted' was not registered" in _notices(case, metadata)


def test_row4_licensed_mid_apply_and_lost_at_turn_end_registers_nothing():
    """The turn starts identified (the gates would read the licence up) and
    its verdict reopens the root: decided on the final state, refused."""
    case, _root, hyp = _held()
    x = _fix_down(case)
    case.current_turn += 1
    _apply(case, hypotheses_to_update=_terminal(case, hyp))
    assert _solution_cause_validated(case), "premise: licensed at the start"
    case.current_turn += 1
    _apply(case, hypotheses_to_update=_reopened(case, hyp), milestones=_accept(x.action_id))  # fmt: skip
    assert not _solution_cause_validated(case), "premise: lost at turn end"
    assert (x.action_type, x.state) == (_DIAG, "pending")
    assert x.reported_done_in_turn == case.current_turn
    assert case.action_attempts == []


def _fix_down(case, node_ref=None):
    """A fix minted on ``case`` while its licence is down."""
    _apply(case, solutions_to_add=_entry(node_ref=node_ref))
    x = case.proposed_actions[-1]
    assert (x.action_type, x.downgrade_reason) == (_DIAG, WHY_OPEN_DOWNGRADE_REASON)
    return x


def test_row4_a_ref_to_a_3d_workaround_is_unchanged():
    case, x = _reported()
    x.downgrade_reason = NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON
    _named(case, x)
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", 4)
    assert case.action_attempts == []


def test_row4_the_stamp_is_kept_and_opens_no_window():
    case, x = _reported()
    _named(case, x)
    assert x.reported_done_in_turn == 4
    assert [w.fix_turn for w in fix_windows(case)][1:] == [14]


@pytest.mark.parametrize("state", ["accepted", "pending"])
def test_row4_a_registered_or_offered_fix_of_the_same_identity_takes_todays_path(state):
    """An older SOLUTION bearing the fix is registered or on offer: the copy
    registers nothing by name; the ref is refused as on main, its report kept."""
    case, x = _reported()
    older = ProposedAction(
        case_id=case.case_id,
        action_type=_SOL,
        description=_REPORTED,
        proposed_in_turn=2,
        state=state,
        accepted_in_turn=2 if state == "accepted" else None,
    )
    case.proposed_actions.insert(0, older)
    assert not registers_by_name(case, x)
    metadata = _named(case, x)
    assert (older.state, older.action_type) == (state, _SOL)
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", 4)
    assert f"accepted_action_ref {x.action_id} names" in _notices(case, metadata)


@pytest.mark.parametrize("withdrawn", [False, True], ids=["pending", "withdrawn"])
def test_row4_a_newer_solution_bearer_takes_todays_path(withdrawn):
    """A newer SOLUTION bears the fix: today's state rule on it decides.
    Pending, it registers; withdrawn ``license_lost``, nothing does."""
    case, x = _reported()
    newer = ProposedAction(
        case_id=case.case_id,
        action_type=_SOL,
        description=_REPORTED,
        proposed_in_turn=10,
    )
    if withdrawn:
        newer.state, newer.superseded_reason = "superseded", "license_lost"
        newer.superseded_in_turn = 11
    case.proposed_actions.append(newer)
    _named(case, x)
    if withdrawn:
        assert newer.state == "superseded" and x.action_type == _DIAG
        assert case.action_attempts == []
    else:
        assert (newer.state, newer.accepted_in_turn) == ("accepted", 14)
        assert (x.action_type, x.state) == (_DIAG, "superseded")


# --- Row 5: parity with the verbatim re-proposal ---------------------------


def _ask(case, turn: int = 10):
    """A DIAGNOSTIC ask pending since ``turn``: the registration retires it
    (INV-33) whichever route registers the fix."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=_DIAG,
            description="Share systemctl status billing-exporter",
            proposed_in_turn=turn,
        )
    )


def _fields(a) -> dict:
    return {
        k: getattr(a, k)
        for k in (
            "action_type", "state", "superseded_reason", "superseded_in_turn",
            "accepted_in_turn", "registered_in_turn", "reported_done_in_turn",
            "fix_kind", "target_ids", "target_named", "licence_ids",
            "licence_in_words", "downgrade_reason", "description",
        )
    }  # fmt: skip


def _same_labels(case, control) -> None:
    """Item 12: a deferred registration's attempt is minted by the cycle's
    fold (``cycle``), a gate-decided one's by the pre-chain fold
    (``pre_chain``). Set equal by field, after asserting that is all."""
    mine, theirs = case.progress.outcome, control.progress.outcome
    attempts = []
    for a, b in zip(mine.attempts, theirs.attempts, strict=True):
        update = {}
        if a.final_at is not None and b.final_at is not None:
            update["final_at"] = a.final_at.model_copy(update={"at": b.final_at.at})
        if a.window is not None and a.window.final_at and b.window.final_at:
            final = a.window.final_at.model_copy(update={"at": b.window.final_at.at})
            update["window"] = a.window.model_copy(update={"final_at": final})
        attempts.append(a.model_copy(update=update))
    case.progress.outcome = mine.model_copy(update={"attempts": attempts})


def _end(case, metadata, fix) -> dict:
    """The whole end record, but the documented differences: action ids, one
    action against two, one Solution row against two, ``proposed_in_turn``."""
    ids = sorted({a.action_id for a in case.proposed_actions}, key=len)
    ids += [s.solution_id for s in case.solutions]

    def scrub(value) -> str:
        text = repr(value)
        for i in ids:
            text = text.replace(i, "<id>")
        return re.sub(r"datetime\.datetime\([^)]*\)", "<when>", text)

    outcome = case.progress.outcome.model_dump(mode="json", exclude={"computed_at"})
    others = [
        a for a in case.proposed_actions if a is not fix and a.state != "superseded"
    ]
    fields = _fields(fix)
    del fields["reported_done_in_turn"]  # on the one action, or on the retired copy
    return {
        "fix": fields,
        "stamps": sorted(
            a.reported_done_in_turn
            for a in case.proposed_actions
            if a.reported_done_in_turn is not None
        ),
        "others": [_fields(a) for a in others],
        "windows": scrub(fix_windows(case)),
        "progress": scrub(case.progress.model_dump(mode="json", exclude={"outcome"})),
        "outcome": scrub(outcome),
        "offers": scrub(case.offer_record.model_dump(mode="json")),
        "attempts": len(case.action_attempts),
        "milestones": sorted(metadata["milestones_completed"]),
        "notices": scrub(_notices(case, metadata)),
        "reported_change_turns": reported_change_turns(case),
        "unregistered": len(unregistered_reported_changes(case)),
    }


def _cycle(case, metadata) -> None:
    asyncio.run(_final_recompute(_engine().responses, case, metadata))
    record_case_outcome(case, at=WritePoint.CYCLE)


def _a_pair(**fields):
    named, x = _reported()
    _ask(named)
    named_md = _named(named, x, **fields)
    _cycle(named, named_md)
    control, cx = _reported()
    _ask(control)
    control_md = _verbatim(control, **fields)
    _cycle(control, control_md)
    (fix,) = [a for a in control.proposed_actions if a.state == "accepted"]
    assert fix is not cx and x.state == "accepted", "premise: two routes"
    return (named, named_md, x), (control, control_md, fix)


@pytest.mark.parametrize("reported_in", [None, "previous_message"])
def test_row5_parity_with_the_verbatim_re_proposal(reported_in):
    (named, named_md, x), (control, control_md, fix) = _a_pair(
        accepted_fix_reported_in=reported_in
    )
    assert len(named.proposed_actions) + 1 == len(control.proposed_actions)
    assert len(named.solutions) + 1 == len(control.solutions)
    assert (x.proposed_in_turn, fix.proposed_in_turn) == (3, 14)
    _same_labels(named, control)
    mine, theirs = _end(named, named_md, x), _end(control, control_md, fix)
    assert mine == theirs


def _chain_pair(named: bool):
    """Item 18: reported at T-1 (licence down, the why open), and at T the
    cause identified, a re-check showing it gone and the problem still
    present, the fix registered with previous_message."""
    case, root, hyp = _held()
    turn = case.current_turn
    case.current_turn = turn - 2
    x = _fix_down(case, node_ref=root.node_id)
    case.current_turn = turn - 1
    _apply(case, milestones=_accept(x.action_id))
    assert x.reported_done_in_turn == turn - 1, "premise"
    case.current_turn = turn
    _row(case, EvidenceCategory.SYMPTOM_EVIDENCE, turn=1, evidence_id="ev_5e5e00000001", summary="checkout returns 503")  # fmt: skip
    case.problem_verification = case.problem_verification or ProblemVerification(
        symptom_statement=case.description or "x"
    )
    case.problem_verification.verifying_evidence_ids = ["ev_5e5e00000001"]
    _row(case, EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE, turn=turn, evidence_id="ev_5e5e00000002", summary="root datum now gone", rechecks="ev_418c79474eef")  # fmt: skip
    _row(case, EvidenceCategory.SYMPTOM_EVIDENCE, turn=turn, evidence_id="ev_5e5e00000003", summary="checkout returns 503 still", rechecks="ev_5e5e00000001")  # fmt: skip
    dated = "previous_message"
    if named:
        md = _whole_turn(
            case,
            hypotheses_to_update=_terminal(case, hyp),
            milestones=_accept(x.action_id, accepted_fix_reported_in=dated),
        )
        fix = x
    else:
        md = _whole_turn(
            case,
            hypotheses_to_update=_terminal(case, hyp),
            solutions_to_add=_entry(node_ref=root.node_id),
            milestones=_accept("new_index_0", accepted_fix_reported_in=dated),
        )
        (fix,) = [a for a in case.proposed_actions if a.state == "accepted"]
    record_case_outcome(case, at=WritePoint.CYCLE)
    return case, md, fix


def test_row5_parity_when_the_window_fails():
    case, md, x = _chain_pair(named=True)
    control, control_md, fix = _chain_pair(named=False)
    for c, f in ((case, x), (control, fix)):
        (window,) = [w for w in fix_windows(c) if w.fix_turn == f.accepted_in_turn]
        assert str(window.state) == "failed", "premise: the window reads FAILED"
    assert x.accepted_in_turn == case.current_turn - 1
    assert x.target_named and x.target_ids == fix.target_ids, "the mint's target"
    (a,), (b,) = (
        case.progress.outcome.attempts[-1:],
        control.progress.outcome.attempts[-1:],
    )
    # Both routes decide after the apply's recompute here (the turn identifies
    # the cause), so the cycle's fold mints both attempts: no label differs.
    assert (a.final_at.at, b.final_at.at) == ("cycle", "cycle")
    assert _end(case, md, x) == _end(control, control_md, fix)


# --- Rows 6 and 7: INV-32 --------------------------------------------------


def _other_pending(case):
    y = ProposedAction(
        case_id=case.case_id, action_type=_SOL, description=_OTHER, proposed_in_turn=10
    )
    case.proposed_actions.append(y)
    return y


def test_row6_a_pending_solution_of_another_identity_ends_as_in_the_control():
    case, x = _reported()
    y = _other_pending(case)
    _named(case, x)
    control, _cx = _reported()
    cy = _other_pending(control)
    _verbatim(control)
    assert _fields(y) == _fields(cy)
    assert (y.state, y.superseded_reason) == ("superseded", "reproposal")
    assert (x.action_type, x.state) == (_SOL, "accepted")
    assert not any(
        a.state == "pending" and a.action_type == _SOL for a in case.proposed_actions
    )


def test_row7_an_unjustified_named_registration_changes_nothing():
    """Registered only once certain: no upgrade, no stamp, Y untouched."""
    case, x = _minted()
    y = _other_pending(case)
    case.current_turn = 14
    metadata = {**_meta(), FIX_JUSTIFICATION_KEY: "no evidence shows it was run"}
    asyncio.run(
        _engine().responses._apply_investigation_updates(
            case,
            _Updates(root_cause_conclusion=_rcc(), milestones=_accept(x.action_id)),
            metadata,
        )
    )
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", None)
    assert x.downgrade_reason is not None
    assert (y.action_type, y.state) == (_SOL, "pending")
    assert case.action_attempts == []


# --- Row 8: a failed same-identity attempt between the stamp and the name ---


def test_row8_a_report_inside_a_failed_attempts_window_is_not_the_next_ones():
    """F, the same fix, ran at T and failed at T+2; its copy X was reported
    at T+1, inside F's window. A ref to X registers nothing (F is the
    registered fix); re-proposed at T+3 it is a new attempt with no earlier
    report of it, and previous_message is decided as for any fix."""
    case, _root, hyp = _held()
    turn = case.current_turn
    earlier = _standing(case, turn)
    x = _fix_down(case)
    case.current_turn = turn + 1
    _apply(case, milestones=_accept(x.action_id))
    assert x.reported_done_in_turn == turn + 1, "premise"
    _row(case, EvidenceCategory.SYMPTOM_EVIDENCE, turn=1, evidence_id="ev_5e5e00000001", summary="checkout returns 503")  # fmt: skip
    case.problem_verification = case.problem_verification or ProblemVerification(
        symptom_statement="x"
    )
    case.problem_verification.verifying_evidence_ids = ["ev_5e5e00000001"]
    _row(case, EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE, turn=turn + 2, evidence_id="ev_5e5e00000002", summary="root datum now gone", rechecks="ev_418c79474eef")  # fmt: skip
    _row(case, EvidenceCategory.SYMPTOM_EVIDENCE, turn=turn + 2, evidence_id="ev_5e5e00000003", summary="checkout returns 503 still", rechecks="ev_5e5e00000001")  # fmt: skip

    case.current_turn = turn + 3
    metadata = _whole_turn(
        case,
        hypotheses_to_update=_terminal(case, hyp),
        solutions_to_add=_entry(),
        milestones=_accept(
            "new_index_0",
            **_quoted(
                case, turn + 3, dict(accepted_fix_reported_in="previous_message")
            ),
        ),
    )
    windows = [(w.fix_turn, str(w.state), w.failure_turn) for w in fix_windows(case)]
    assert (turn, "failed", turn + 2) in windows, "premise: F failed"
    again = case.proposed_actions[-1]
    assert again is not x and again is not earlier
    assert (again.action_type, again.state, again.accepted_in_turn) == (_SOL, "accepted", turn + 3)  # fmt: skip
    assert (x.action_type, x.reported_done_in_turn) == (_DIAG, turn + 1)
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert record.attempts[-1].action_id == again.action_id
    assert record.attempts[-1].reported_in_turn is None
    notices = _notices(case, metadata)
    assert "was not seen failing before turn" in notices
    assert "before their previous message" not in notices


# --- Row 9: a hold turn ----------------------------------------------------


def _held_revision(case) -> None:
    """A revised statement proposed through the apply: the hold opens."""
    case.uploaded_files.append(
        UploadedFile(file_id=revision._FILE_ID, filename="g.log", size_bytes=1, uploaded_at_turn=13)  # fmt: skip
    )
    _at(
        case,
        13,
        evidence_to_add=[revision._row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1")],
        verification_updates=revision._revision_update("new_index_0"),
    )
    assert case.progress.problem_status == ProblemStatus.REVISION_PENDING, "premise"


def test_row9_a_hold_turn_records_the_name_and_the_turn_after_registers_it():
    """A hold turn registers nothing by name: the ref is refused and the
    report stamped at the hold turn; once confirmed, the ref registers it,
    the report kept. Its prompt holds today's texts: the licence is down
    while the statement waits, and ``mitigation_accepted`` is held."""
    case, x = _minted()
    _at(case, 12, root_cause_conclusion=_rcc())
    assert _solution_cause_validated(case), "premise: the cause is established"
    _held_revision(case)

    case.current_turn = 14
    prompt = "\n".join(str(v) for v in build_investigation_context(case, "x").values())
    (cue,) = [line for line in prompt.splitlines() if "IF_CARRIED_OUT" in line]
    assert cue == (
        f"IF_CARRIED_OUT: set solution_accepted, with accepted_action_ref: "
        f"{x.action_id}, when the user reports carrying this out: the report is "
        "recorded as carried out (<user_changes>); it registers no fix"
    )
    mitigation = _apply(
        _copy(case), milestones=MilestoneUpdates(mitigation_accepted=True)
    )
    assert "is a downgraded fix" not in _notices(case, mitigation)
    assert "mitigation_accepted held with the revised problem statement" in (
        "\n".join(mitigation["system_notices"])
    )

    hold = _apply(case, milestones=_accept(x.action_id))
    assert (x.action_type, x.state, x.reported_done_in_turn) == (_DIAG, "pending", 14)
    assert f"{x.action_id} is on record as carried out at turn 14" in _notices(
        case, hold
    )
    prompt = "\n".join(str(v) for v in build_investigation_context(case, "x").values())
    assert USER_CHANGES_REGISTER_LINE not in prompt

    case.current_turn = 15
    asyncio.run(
        confirm_revision(revision._engine().responses, case, {}, via=AnswerVia.CLICK)
    )
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert case.action_attempts == [] and x.action_type == _DIAG

    _at(case, 16, milestones=_accept(x.action_id))
    assert (x.action_type, x.state, x.accepted_in_turn) == (_SOL, "accepted", 16)
    assert x.reported_done_in_turn == 14


def _copy(case):
    return case.model_copy(deep=True)


# --- Row 10: the freeze ----------------------------------------------------


def test_row10_refused_on_the_apply_stands_and_registers_next_turn():
    """Named while the licence is down at the apply's recompute: refused and
    stamped. Housekeeping ends the hold; the record after the final
    recompute is the one after the apply. The next turn's ref registers it."""
    case, held_by = _held_by_housekeeping()
    x = _fix_down(case)
    case.current_turn += 1
    eng = _engine()
    metadata = _apply(case, eng, milestones=_accept(x.action_id))
    after_apply = _record(case, metadata)
    assert (x.action_type, x.reported_done_in_turn) == (_DIAG, case.current_turn)
    held_by.state = HypothesisState.RETIRED  # as ``retire_if_aged_out`` does
    asyncio.run(_final_recompute(eng.responses, case, metadata))
    assert _solution_cause_validated(case), "premise: the licence holds now"
    assert _record(case, metadata) == after_apply
    assert case.action_attempts == []

    case.current_turn += 1
    _apply(case, milestones=_accept(x.action_id))
    assert (x.action_type, x.state, x.accepted_in_turn) == (
        _SOL,
        "accepted",
        case.current_turn,
    )
    assert x.reported_done_in_turn == case.current_turn - 1
    assert [a.action_id for a in case.action_attempts] == [x.action_id]


# --- Row 11: Step 0's reworded facts, inverted -----------------------------


def test_row11_a_reworded_re_proposal_is_another_fix():
    """No name, another wording: the engine never infers the name (INV-49).
    The report stays unregistered and listed with the register line, and the
    deferral refusal reads two fixes."""
    case, x = _reported()
    _verbatim(case, description=_REWORDED, accepted_fix_reported_in="previous_message")
    (registered,) = [a for a in case.proposed_actions if a.state == "accepted"]
    assert registered is not x
    assert (registered.accepted_in_turn, registered.registered_in_turn) == (13, 14)
    assert reported_change_turns(case) == [4]
    block = user_changes_block(case, _Fold(leg="rcc"))
    assert block.count("Correct the local systemd unit ExecStart") == 2
    assert USER_CHANGES_REGISTER_LINE in block
    assert not _refuses_deferral(case)


# --- The mitigation clause on a deferred acceptance ------------------------


def test_the_clause_waits_for_a_named_registration_of_its_fix():
    """A response names the downgraded fix and reports a mitigation: the
    clause would name the fix the ref registers, so it is held back."""
    case, x = _minted()
    metadata = _at(
        case,
        14,
        root_cause_conclusion=_rcc(),
        milestones=_accept(x.action_id, mitigation_accepted=True),
    )
    assert (x.action_type, x.state) == (_SOL, "accepted")
    assert "is a downgraded fix" not in _notices(case, metadata)


# --- Review delta: a fix the record has registered or on offer ------------
_MIT = InvestigationActionType.MITIGATION


def _standing(case, turn):
    fix = ProposedAction(
        case_id=case.case_id,
        action_type=_SOL,
        description=_REPORTED,
        proposed_in_turn=turn - 1,
        state="accepted",
        accepted_in_turn=turn,
    )
    case.proposed_actions.append(fix)
    return fix


def _pending_action(case) -> str:
    context = "\n".join(str(v) for v in build_investigation_context(case, "x").values())
    start = context.find("<pending_action>")
    return context[start : context.find("</pending_action>")] if start >= 0 else ""


def test_delta1_a_copy_of_a_registered_fix_is_refused_and_recorded():
    """An accepted SOLUTION stands; its restatement with the licence down
    mints a copy; the cause is then established. The copy's cue never says
    the name registers it, and a ref to it is refused and stamped, so it
    leaves <pending_action> (#2256's loop)."""
    case, _root, hyp = _held()
    fix = _standing(case, case.current_turn)
    copy = _fix_down(case)
    assert case.proposed_actions.index(fix) < case.proposed_actions.index(copy)
    case.current_turn += 1
    _apply(case, hypotheses_to_update=_terminal(case, hyp))
    assert _solution_cause_validated(case), "premise: licensed"
    assert not registers_by_name(case, copy)
    assert _downgraded_fix(case) is None
    cue = _pending_action(case)
    assert copy.action_id in cue, "premise: the copy is the pending action"
    assert "it registers no fix" in cue and "registers it as the fix" not in cue

    case.current_turn += 1
    metadata = _apply(case, milestones=_accept(copy.action_id))

    assert (copy.action_type, copy.state) == (_DIAG, "pending")
    assert copy.reported_done_in_turn == case.current_turn
    assert [a for a in case.proposed_actions if a.state == "accepted"] == [fix]
    assert f"accepted_action_ref {copy.action_id} names" in _notices(case, metadata)
    assert _pending_action(case) == ""


def test_delta3_a_sibling_copy_of_a_registered_fix_registers_no_second_attempt():
    """Two copies of one fix; one registers by name; another fix then ends
    its standing. A ref to the retired sibling is refused and stamped: to be
    run again the fix is proposed again (INV-49)."""
    case, first = _minted()
    _at(case, 4, solutions_to_add=_entry())
    sibling = case.proposed_actions[-1]
    assert sibling is not first, "premise: a second copy"
    _at(case, 14, root_cause_conclusion=_rcc(), milestones=_accept(first.action_id))
    assert (first.state, sibling.superseded_reason) == ("accepted", "stale_pending")
    _at(case, 16, solutions_to_add=_entry(_OTHER), milestones=_accept("new_index_0"))
    assert [w.fix_turn for w in fix_windows(case)][1:] == [14, 16], "premise"
    assert _solution_cause_validated(case), "premise: licensed"

    metadata = _at(case, 17, milestones=_accept(sibling.action_id))

    assert (sibling.action_type, sibling.state) == (_DIAG, "superseded")
    assert sibling.reported_done_in_turn == 17
    assert sorted(
        a.accepted_in_turn for a in case.proposed_actions if a.state == "accepted"
    ) == [14, 16]
    assert f"accepted_action_ref {sibling.action_id} names" in _notices(case, metadata)


def _restart(case, **fields) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id, description="Restart billing-exporter", **fields
    )
    case.proposed_actions.append(action)
    return action


@pytest.mark.parametrize(
    "other, expected",
    [
        ({"action_type": _DIAG, "downgrade_reason": NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON}, None),
        ({"action_type": _DIAG}, None),
        ({"action_type": _MIT}, None),
        ({"action_type": _DIAG, "downgrade_reason": "the cause was open"}, 3),
        ({"action_type": _SOL, "state": "superseded", "superseded_reason": "license_lost"}, 3),
    ],
    ids=["workaround", "ask", "mitigation", "downgraded_fix", "withdrawn_solution"],
)  # fmt: skip
def test_delta2_only_a_bearer_of_the_fix_dates_when_it_was_carried_out(other, expected):
    """A fix is borne by a SOLUTION or a DIAGNOSTIC downgraded from one, not
    a workaround (INV-49): no other action's stamp dates it."""
    case, _first = _minted()
    case.proposed_actions.clear()
    _restart(case, proposed_in_turn=2, reported_done_in_turn=3, **other)
    fix = _restart(case, action_type=_SOL, proposed_in_turn=5, state="accepted", accepted_in_turn=6)  # fmt: skip
    assert reported_turn(case, fix) == expected
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert record.attempts[-1].reported_in_turn == expected


def test_delta2_an_accepted_mitigation_of_the_same_wording_bounds_no_report():
    case, _first = _minted()
    case.proposed_actions.clear()
    _restart(case, action_type=_DIAG, downgrade_reason="the cause was open", proposed_in_turn=2, reported_done_in_turn=3)  # fmt: skip
    _restart(case, action_type=_MIT, proposed_in_turn=4, state="accepted", accepted_in_turn=5)  # fmt: skip
    fix = _restart(case, action_type=_SOL, proposed_in_turn=7, state="accepted", accepted_in_turn=8)  # fmt: skip
    assert reported_turn(case, fix) == 3


def test_delta4_a_plain_ask_is_never_cued_to_register():
    """A DIAGNOSTIC ask that is no downgraded fix, pending with the cause
    established: no ref registers it, so its cue never says one does."""
    case, x = _reported()
    _named(case, x)
    ask = ProposedAction(
        case_id=case.case_id,
        action_type=_DIAG,
        description="Share systemctl status billing-exporter",
        proposed_in_turn=15,
    )
    case.proposed_actions.append(ask)
    case.current_turn = 15
    cue = _pending_action(case)
    assert ask.action_id in cue, "premise: the ask is the pending action"
    assert "it registers no fix" in cue and "registers it as the fix" not in cue
