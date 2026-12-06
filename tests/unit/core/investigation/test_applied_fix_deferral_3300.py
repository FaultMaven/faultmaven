"""A deferral over an applied fix, accepted or reported (#3300, INV-49).

#3302 refused ``solution_feasible: "deferred"`` over a reported fix the record
shows working; a registered (accepted) fix the record shows working still
opened the close saying the fix "can't be applied or verified during this
session". The census of the dev DB's deferral claims (11 cases) is one row per
cell here, each built from its case's shape, plus the grid's two added
dimensions (resolution readiness; a rejected other fix), the
``DEFERRED_RESOLVE`` → ``BACKSTOP_RESOLVE`` interplay, the runs of the
statement ruled on #3300 (a run is each acceptance and each report, never
merged), and the one close copy beside the closing line.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.terminal_proposals import (
    _refuse_deferral_over_applied_fix,
)
from faultmaven.core.investigation.narration.codes import OfferCode
from faultmaven.core.investigation.narration.offers import (
    _DEFERRED_CLOSE,
    narrated_params,
    render_offer,
)
from faultmaven.core.investigation.narration.replies import closed_line
from faultmaven.core.investigation.outcome import narration_outcome
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    MilestoneUpdates,
)
from faultmaven.modules.case.contracts import (
    ClosureEligibility,
    ClosureReason,
    FixWindowRecord,
    FixWindowState,
    InvestigationActionType,
    ProposedAction,
    SolutionFeasible,
)
from tests.case_builders import with_declined_offer
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_resolution_backstop_turn import (
    _confirmed_case,
    _engine,
)
from tests.unit.core.investigation.test_user_reported_changes_3039 import (
    _FIX,
    _absence_row,
    _apply,
    _deferral_case,
    _diagnostic,
    _fix_entry,
    _meta,
    _mitigation,
    _notices,
    _presence_row,
    _refusals,
    _refuse,
    _workaround,
)

pytestmark = pytest.mark.unit

#: ``case_360fea23ebff``'s registered fix (T7), after the downgraded fix of
#: another wording was superseded.
_ROTATE = "Generate a new AppRole secretId in Vault and update the vault-approle Secret"


def _accepted(case, turn: int | None, description: str = _ROTATE):
    """An accepted SOLUTION run at ``turn`` (None: no ``accepted_in_turn``)."""
    action = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description=description,
        proposed_in_turn=turn or 2,
        state="accepted",
        accepted_in_turn=turn,
    )
    case.proposed_actions.append(action)
    return action


def _registered_case(*, fix_turn: int = 7, turn: int = 14):
    """``case_360fea23ebff``: the downgraded fix superseded, the rotation
    registered at ``fix_turn``, and the deferral claimed at ``turn``."""
    case = _deferral_case(turn=turn)
    _diagnostic(case).state = "superseded"
    _accepted(case, fix_turn)
    return case


def _rotation_case():
    """``case_85bcb4450b32``: the certificate re-issued as a mitigation at T8
    and seen gone at T9, the AppRole fix registered at T13 and seen gone at
    T15; the deferral claimed at T16 for the rotation automation."""
    case = _registered_case(fix_turn=13, turn=16)
    _mitigation(case, accepted=8)
    _absence_row(case, turn=9)
    _absence_row(case, turn=15)
    return case


class TestTheCensus:
    """One row per census cell; the shapes are the cases'."""

    def test_an_accepted_fix_gone_since_and_holding_is_refused(self):
        """``case_360fea23ebff``: fix at T7, relief at T7, deferred at T14
        for prevention work that was never registered."""
        case = _registered_case()
        _absence_row(case, turn=7)
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        metadata = _meta()

        _refuse_deferral_over_applied_fix(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        (fix,) = [a for a in case.proposed_actions if a.state == "accepted"]
        text = _notices(case, metadata)
        assert _refusals(text) == 1
        assert (
            f"{fix.action_id} was carried out at turn 7, and the record shows the "
            "problem gone after it, so it is not waiting on another session. If "
            "other work remains for a later session, propose it as its own fix "
            "(a SolutionToAdd, not a workaround, with a description of its own); "
            "`deferred` is then recorded."
        ) in text

    def test_an_accepted_fix_with_later_reliefs_is_refused(self):
        """``case_da0a3bc562a4``: fix at T7, gone at T7 and T11."""
        case = _registered_case(turn=18)
        _absence_row(case, turn=7)
        _absence_row(case, turn=11)

        assert _refuse(case) is True

    def test_two_reported_fixes_gone_since_are_refused_on_main(self):
        """``case_4250ec340c1a`` (#3302, unchanged): two downgraded fixes
        reported at T7, gone at T7 and T8; the notice keeps its route."""
        case = _deferral_case(turn=9)
        _diagnostic(case).reported_done_in_turn = 7
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description="Reload systemd and restart billing-exporter",
                proposed_in_turn=8,
                downgrade_reason=WHY_OPEN_DOWNGRADE_REASON,
                reported_done_in_turn=7,
            )
        )
        _absence_row(case, turn=7)
        _absence_row(case, turn=8)
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        metadata = _meta()

        _refuse_deferral_over_applied_fix(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert "the user reported carrying out" in _notices(case, metadata)

    def test_a_reported_fix_gone_since_is_refused_on_main(self):
        """``case_c4594a7b33fa`` (#3302, unchanged): reported at T5, gone at T6."""
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        _absence_row(case, turn=6)

        assert _refuse(case) is True

    async def test_an_earlier_mitigation_that_holds_leaves_it_deferred(self):
        """``case_85bcb4450b32``: the mitigation holds over [8, 13) and may be
        the relief, so the deferral stands and the close is offered."""
        case = _rotation_case()

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )
        narrated(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert (case.offer_record.open.kind, case.offer_record.open.basis) == (
            "close",
            "deferred",
        )
        assert metadata["deferred_solution_gate_message"].endswith(_DEFERRED_CLOSE)

    async def test_an_accepted_fix_never_seen_gone_after_leaves_it_deferred(self):
        """``case_076a60d585b3``: the absence after the T7 fix names no row
        that showed the problem; the deferral stands."""
        case = _registered_case(turn=9)
        _absence_row(case, turn=8, rechecks=None)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )
        narrated(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert metadata["deferred_solution_gate_message"].endswith(_DEFERRED_CLOSE)
        assert _refusals(_notices(case, metadata)) == 0

    async def test_no_fix_applied_leaves_it_deferred_with_the_copy_unchanged(self):
        """The other five (``case_328c90bae157`` and its kind): fixes only
        pending."""
        case = _deferral_case()
        _absence_row(case, turn=6)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )
        narrated(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert metadata["deferred_solution_gate_message"].endswith(_DEFERRED_CLOSE)


class TestTheGrid:
    def test_an_accepted_fix_with_no_turn_is_not_applied(self):
        case = _deferral_case()
        _diagnostic(case).state = "superseded"
        _accepted(case, None)
        _absence_row(case, turn=6)

        assert _refuse(case) is False

    @pytest.mark.parametrize(
        ("state", "refused"),
        [("rejected", False), ("pending", False), ("superseded", True)],
    )
    def test_another_fix_blocks_unless_superseded(self, state, refused):
        """A rejected fix of another identity still blocks, as on main."""
        case = _registered_case(turn=9)
        _absence_row(case, turn=7)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="Install the packaged unit drop-in",
                proposed_in_turn=8,
                state=state,
            )
        )

        assert _refuse(case) is refused

    @pytest.mark.parametrize(
        ("reported", "absences", "presence", "refused"),
        [
            (4, [5], None, False),
            (4, [7], None, True),
            (4, [7], 8, False),
            (8, [7], None, False),
            (8, [8], None, True),
        ],
        ids=[
            "relief_before_r",
            "relief_at_r",
            "relapse_after_r",
            "reported_after_accepted",
            "relief_at_the_report",
        ],
    )
    def test_r_is_the_newest_application_of_either_kind(
        self, reported, absences, presence, refused
    ):
        """A reported fix (the downgraded one, kept pending) and the accepted
        one at T7: the problem must be seen gone since the later of the two,
        and not seen present after."""
        case = _registered_case(turn=10)
        _diagnostic(case).state = "pending"
        _diagnostic(case).reported_done_in_turn = reported
        for turn in absences:
            _absence_row(case, turn=turn)
        if presence is not None:
            _presence_row(case, turn=presence)

        assert _refuse(case) is refused

    def test_a_workaround_after_the_accepted_fix_leaves_it_deferred(self):
        case = _registered_case(turn=9)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description="Restart api-gateway",
                proposed_in_turn=7,
                downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
                reported_done_in_turn=8,
            )
        )
        _absence_row(case, turn=8)

        assert _refuse(case) is False

    def test_a_reproposal_of_an_accepted_fix_blocks_until_it_runs(self):
        """#3300 I3: an interception accepted at T5, present at T6, the same
        wording re-proposed and pending at T7, gone at T8: the pending one is
        not applied by the acceptance's wording, so the deferral stands."""
        case = _deferral_case(turn=9)
        _diagnostic(case).state = "superseded"
        _accepted(case, 5, _FIX).fix_kind = "interception"
        _presence_row(case, turn=6)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=7,
            )
        )
        _absence_row(case, turn=8)

        assert _refuse(case) is False

    def test_a_reproposal_of_a_reported_fix_does_not_block(self):
        """#3302's link, kept for a report alone: the fix reported at T5 and
        re-proposed, pending, under its wording at T6 is the fix applied."""
        case = _deferral_case(turn=7)
        _diagnostic(case).reported_done_in_turn = 5
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=6,
            )
        )
        _absence_row(case, turn=6)

        assert _refuse(case) is True

    @pytest.mark.parametrize("same_action", [False, True])
    def test_a_fix_is_applied_at_its_earliest_report(self, same_action):
        """#3300 I4: reported at T5, gone at T6, registered at T8: applied at
        T5, whether the stamp is the accepted action's own or a re-proposal's
        DIAGNOSTIC's."""
        case = _deferral_case(turn=9)
        diagnostic = _diagnostic(case)
        diagnostic.state = "superseded"
        accepted = _accepted(case, 8, _FIX)
        (accepted if same_action else diagnostic).reported_done_in_turn = 5
        _absence_row(case, turn=6)

        assert _refuse(case) is True


def _refusal(case):
    """The refusal notice on a DEFERRED case, or None when it stands."""
    case.progress.solution_feasible = SolutionFeasible.DEFERRED
    metadata = _meta()
    _refuse_deferral_over_applied_fix(case, metadata)
    text = _notices(case, metadata)
    assert _refusals(text) == int(
        case.progress.solution_feasible == SolutionFeasible.NOW
    )
    return text if _refusals(text) else None


def _reported_then_present(case, *, turn: int = 3):
    """The downgraded fix reported at ``turn`` (#3302's route), superseded by
    its re-proposal, and the problem seen present the turn after."""
    _diagnostic(case).reported_done_in_turn = turn
    _diagnostic(case).state = "superseded"
    _presence_row(case, turn=turn + 1)


class TestTheRuledTraces:
    """The statement ruled on #3300: each ``accepted_in_turn`` and each
    ``reported_done_in_turn`` on a bearer is a run, never merged; a run is
    seen working when no mitigation may be the relief and the problem was
    seen gone at or after it and never present after it."""

    def test_a_failed_report_does_not_date_the_registered_fix(self):
        """Reported T3, present T4, MITIGATION T5, present T6, registered T8,
        gone T8: the run at T8 works, the one at T3 failed."""
        case = _deferral_case(turn=8)
        _reported_then_present(case)
        _mitigation(case, accepted=5)
        _presence_row(case, turn=6)
        fix = _accepted(case, 8, _FIX)
        _absence_row(case, turn=8)

        assert f"{fix.action_id} was carried out at turn 8" in _refusal(case)

    @pytest.mark.parametrize("mitigated", [True, False])
    def test_the_notice_names_the_newest_run_seen_working(self, mitigated):
        """MITIGATION T2 (or none), reported T3, present T4, registered T7,
        gone T8: refused at T7's run, never the failed report's."""
        case = _deferral_case(turn=9)
        if mitigated:
            _mitigation(case, accepted=2)
        _reported_then_present(case)
        fix = _accepted(case, 7, _FIX)
        _absence_row(case, turn=8)

        assert f"{fix.action_id} was carried out at turn 7" in _refusal(case)

    def test_a_pending_reproposal_after_a_failed_run_stands(self):
        """Stamp T3 on the superseded copy, accepted T5, present T6, pending
        re-proposal T7, gone T8: every run has a present reading after it."""
        case = _deferral_case(turn=9)
        _diagnostic(case).reported_done_in_turn = 3
        _diagnostic(case).state = "superseded"
        _accepted(case, 5, _FIX).fix_kind = "interception"
        _presence_row(case, turn=6)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=7,
            )
        )
        _absence_row(case, turn=8)

        assert _refusal(case) is None

    def test_a_rerun_under_a_registered_wording_is_a_run(self):
        """Accepted T3, present T4, MITIGATION T5, present T6, the downgraded
        re-proposal of its wording reported T7, gone T8: refused at T7, on
        the registered route."""
        case = _deferral_case(turn=9)
        _diagnostic(case).reported_done_in_turn = 7
        fix = _accepted(case, 3, _FIX)
        _presence_row(case, turn=4)
        _mitigation(case, accepted=5)
        _presence_row(case, turn=6)
        _absence_row(case, turn=8)

        assert f"{fix.action_id} was carried out at turn 7" in _refusal(case)

    def test_the_accepted_trade_relief_after_a_failed_run_stands(self):
        """Accepted T5, present T6, gone T7 and T8, no later run: a run
        followed by a present reading failed, and the relief is not its."""
        case = _registered_case(fix_turn=5, turn=9)
        _presence_row(case, turn=6)
        _absence_row(case, turn=7)
        _absence_row(case, turn=8)

        assert _refusal(case) is None

    def test_a_fix_only_superseded_never_blocks(self):
        """Reported T3, present T4, superseded; another fix accepted T7,
        gone T8: refused at T7."""
        case = _deferral_case(turn=9)
        _reported_then_present(case)
        fix = _accepted(case, 7, "Install the packaged unit drop-in")
        _absence_row(case, turn=8)

        assert f"{fix.action_id} was carried out at turn 7" in _refusal(case)


def _deferred_turn():
    return InvestigationResponse_Diagnosis(
        agent_response="Noted.",
        state_updates={"milestones": MilestoneUpdates(solution_feasible="deferred")},
    )


@pytest.mark.asyncio
class TestTheResolutionOffer:
    """Resolution readiness: on a READY case the refusal leaves the backstop's
    offer, not the deferred one, in the same turn (``turn_application``), and
    nothing under a standing decline (``case_360fea23ebff``)."""

    @pytest.mark.parametrize(
        ("applied", "basis"), [(False, "deferred"), (True, "backstop")]
    )
    async def test_a_refusal_hands_the_resolve_offer_to_the_backstop(
        self, applied, basis
    ):
        case = _confirmed_case()
        if applied:
            _accepted(case, 1, "Set the provider ClientIDList to sts.amazonaws.com.")

        result = await _engine(_deferred_turn()).process_turn(
            case=case,
            user_message="the platform team ships the rest",
            redaction_ctx=None,
        )

        assert case.progress.solution_feasible == (
            SolutionFeasible.NOW if applied else SolutionFeasible.DEFERRED
        )
        assert (case.offer_record.open.kind, case.offer_record.open.basis) == (
            "resolve",
            basis,
        )
        assert ("out-of-band" in result["agent_response"]) is not applied

    async def test_under_a_standing_decline_nothing_is_offered(self):
        case = _confirmed_case()
        _accepted(case, 1, "Set the provider ClientIDList to sts.amazonaws.com.")
        with_declined_offer(case, kind="resolve", basis="backstop")

        await _engine(_deferred_turn()).process_turn(
            case=case,
            user_message="the platform team ships the rest",
            redaction_ctx=None,
        )

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is None

    async def test_not_ready_a_refusal_offers_nothing(self):
        case = _registered_case()
        _absence_row(case, turn=7)

        await _apply(case, milestones=MilestoneUpdates(solution_feasible="deferred"))

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is None

    async def test_a_fix_registered_after_its_report_is_refused(self):
        """#3300 I4, live: reported at T5 and seen gone at T6 (the deferral
        refused at T7), re-proposed and registered at T8 with deferred: the
        fix was applied at T5, so the deferral is refused again."""
        case = _deferral_case(turn=8)
        _diagnostic(case).reported_done_in_turn = 5
        _absence_row(case, turn=6)

        metadata = await _apply(
            case,
            solutions_to_add=_fix_entry(),
            milestones=MilestoneUpdates(
                solution_accepted=True,
                accepted_action_ref="new_index_0",
                solution_feasible="deferred",
            ),
        )

        (fix,) = [a for a in case.proposed_actions if a.state == "accepted"]
        assert (fix.accepted_in_turn, fix.reported_done_in_turn) == (8, None)
        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert f"{fix.action_id} was carried out at turn 5" in _notices(case, metadata)


def _workaround_report(case):
    _workaround(case, reported=5)


def _diagnostic_report(case):
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="Read the unit's journal",
            proposed_in_turn=3,
            reported_done_in_turn=5,
        )
    )


def _fix_report(case):
    _diagnostic(case).reported_done_in_turn = 5


def _mitigation_only(case):
    _mitigation(case, accepted=4)


def _mitigation_and_fix_report(case):
    _mitigation(case, accepted=4)
    _diagnostic(case).reported_done_in_turn = 5


def _relapse(case):
    _absence_row(case, turn=7)
    _presence_row(case, turn=8)


#: Each cell the close line tells apart, with the sentence it states there.
_LINE_CELLS = [
    (_deferral_case, None, "It was not carried out in the case."),
    (_registered_case, None, "It was carried out (turn 7)."),
    (_registered_case, _relapse, "It was carried out (turn 7)."),
    (_deferral_case, _mitigation_only, "It was not carried out in the case."),
    (_deferral_case, _mitigation_and_fix_report, "(turn 5); it was not registered"),
    (_deferral_case, _workaround_report, "(turn 5); it was not registered"),
    (_deferral_case, _diagnostic_report, "(turn 5); it was not registered"),
    (_deferral_case, _fix_report, "(turn 5); it was not registered"),
]


@pytest.mark.asyncio
class TestTheCloseCopy:
    """The deferred close states no record fact (#3300's statement): one copy
    in every cell, and what was carried out, reported or failed is the
    closing line's alone (``closed_line``), so the two never contradict."""

    @pytest.mark.parametrize(("build", "shape", "said"), _LINE_CELLS)
    async def test_one_copy_beside_the_line_of_every_cell(self, build, shape, said):
        case = build(turn=9)
        if shape is not None:
            shape(case)
        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )
        narrated(case, metadata)
        record = narration_outcome(case)
        line = closed_line(
            ClosureReason.SOLUTION_DEFERRED,
            record.cause.identification_leg,
            record.attempts,
            record.reported_change_turns,
        )

        assert metadata["deferred_solution_gate_message"].endswith(_DEFERRED_CLOSE)
        assert said in line

    @pytest.mark.parametrize("window", [None, *FixWindowState])
    async def test_the_copy_reads_no_record(self, window):
        """Every window verdict, a flipped verdict and no record render the
        one copy; it names nothing the line states."""
        record = narration_outcome(_registered_case(turn=9))
        if window is not None:
            (attempt,) = record.attempts
            attempt.window = FixWindowRecord(fix_turn=7, state=window)
        for outcome, verdict in [
            (record, record.closure.eligibility),
            (record, ClosureEligibility.TRIVIAL),
            (None, ClosureEligibility.HAS_SUBSTANCE),
        ]:
            params = {"proposal_id": "p", "verdict": verdict}
            assert (
                render_offer(
                    OfferCode.DEFERRED_CLOSE,
                    narrated_params(OfferCode.DEFERRED_CLOSE, params, outcome, None),
                )
                == _DEFERRED_CLOSE
            )
        assert not any(w in _DEFERRED_CLOSE for w in ("applied", "carried", "failed"))
