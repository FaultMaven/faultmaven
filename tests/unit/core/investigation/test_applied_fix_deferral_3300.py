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
            f"the fix registered as {fix.action_id} was carried out at turn 7, and "
            "the record shows the problem gone after it, so it is not waiting on "
            "another session. If other work remains for a later session, propose "
            "it as its own fix (a SolutionToAdd, not a workaround, with a "
            "description of its own), and set solution_feasible to 'deferred' in "
            "that same response."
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
        """Another fix's bearer that dates no run blocks unless superseded
        (``rejected`` is never written; its row is kept as on main)."""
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
        """A reported run (the downgraded bearer, kept pending) and an accepted
        run at T7: the deferral is refused only when one of them is seen
        working and neither fails (the problem seen present after it)."""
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
        """An interception accepted at T5 fails (present at T6); its wording
        re-proposed and pending at T7 dates no run, so the fix blocks: the
        relief at T8 is no run's, and the deferral stands."""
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
        """A run reported at T5 is seen working (gone at T6); the pending
        re-proposal under its wording is the same fix, which has a run seen
        working, so it does not block."""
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
        """Reported at T5, gone at T6, registered at T8: the run at T5 is seen
        working (the one at T8 is not read gone yet), whether the report is
        the accepted bearer's own or the superseded DIAGNOSTIC's."""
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
    """INV-49 as amended on #3300: each ``accepted_in_turn`` and each
    ``reported_done_in_turn`` on a bearer is a run, never merged; a run fails
    when the problem is seen present after it; it is seen working when not
    failed and seen gone at or after it in a reading no mitigation may
    account for; a fix blocks while it has no run seen working and a bearer
    not superseded dates no run or a run not failed."""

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

    @pytest.mark.parametrize("reported", [False, True])
    def test_a_failed_fix_does_not_block_a_working_one(self, reported):
        """A run at T3 (accepted, or reported on the pending DIAGNOSTIC)
        fails (present at T4); B accepted at T6 is seen working (gone at
        T7): A has no open bearer, so the refusal names B."""
        case = _deferral_case(turn=9)
        if reported:
            _diagnostic(case).reported_done_in_turn = 3
        else:
            _diagnostic(case).state = "superseded"
            _accepted(case, 3, _FIX)
        _presence_row(case, turn=4)
        fix = _accepted(case, 6, "Install the packaged unit drop-in")
        _absence_row(case, turn=7)

        assert f"{fix.action_id} was carried out at turn 6" in _refusal(case)

    @pytest.mark.parametrize("workaround", [False, True])
    def test_a_later_mitigation_does_not_cancel_a_working_run(self, workaround):
        """Accepted at T3, gone at T4, a MITIGATION (or a reported
        workaround) at T5, gone at T6: the reading at T4 came before it."""
        case = _registered_case(fix_turn=3, turn=7)
        fix = case.proposed_actions[-1]
        _absence_row(case, turn=4)
        if workaround:
            _workaround(case, reported=5)
        else:
            _mitigation(case, accepted=5)
        _absence_row(case, turn=6)

        assert f"{fix.action_id} was carried out at turn 3" in _refusal(case)

    @pytest.mark.parametrize(
        ("absent", "present"),
        [([6], None), ([5], None), ([4], 6)],
        ids=["relief_only_after", "relief_in_its_turn", "present_after"],
    )
    def test_a_mitigation_may_account_for_the_relief(self, absent, present):
        """Accepted at T3, a MITIGATION at T5: relief only after it or in its
        own turn is its, and a present reading after it fails the run."""
        case = _registered_case(fix_turn=3, turn=8)
        _mitigation(case, accepted=5)
        for turn in absent:
            _absence_row(case, turn=turn)
        if present is not None:
            _presence_row(case, turn=present)

        assert _refusal(case) is None

    @pytest.mark.parametrize("proposed_again", [False, True])
    def test_a_fix_superseded_by_another_proposal(self, proposed_again):
        """B proposed at T4 and superseded by A's proposal; A accepted at T6,
        gone at T7: refused (the record cannot tell abandoned work from
        remaining work). B proposed again is a pending bearer: it blocks."""
        case = _deferral_case(turn=8)
        _diagnostic(case).state = "superseded"
        other = "Install the packaged unit drop-in"
        for turn, state in [(4, "superseded")] + [(8, "pending")] * proposed_again:
            case.proposed_actions.append(
                ProposedAction(
                    case_id=case.case_id,
                    action_type=InvestigationActionType.SOLUTION,
                    description=other,
                    proposed_in_turn=turn,
                    state=state,
                )
            )
        _accepted(case, 6, _FIX)
        _absence_row(case, turn=7)

        assert (_refusal(case) is None) is proposed_again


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
        """Live: the run reported at T5 is seen working (gone at T6); the fix
        registered at T8 with deferred is refused, naming that run on the
        registered route."""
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

    async def test_a_turn_without_a_claim_reads_the_record(self):
        """``deferred`` recorded earlier over remaining fix C; C registered and
        seen gone at T10 on a turn that sends no ``solution_feasible``: the
        notice states the record, not a claim this turn made."""
        case = _registered_case(fix_turn=10, turn=10)
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        _absence_row(case, turn=10)

        metadata = await _apply(case)

        (fix,) = [a for a in case.proposed_actions if a.state == "accepted"]
        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert (
            "SYSTEM: solution_feasible is not 'deferred': the fix registered as "
            f"{fix.action_id} was carried out at turn 10"
        ) in _notices(case, metadata)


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


# --------------------------------------------------------------------------
# The route property (#3300's third ruling): every refused fixture above,
# answered as its notice asks, keeps ``deferred`` that turn and the next.

_OTHER = "Install the packaged unit drop-in"
_REMAINING = "Automate the certificate rotation in the deploy pipeline"


def _refused_360():
    case = _registered_case()
    _absence_row(case, turn=7)
    return case


def _refused_da0a():
    case = _registered_case(turn=18)
    _absence_row(case, turn=7)
    _absence_row(case, turn=11)
    return case


def _refused_4250():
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
    return case


def _refused_report(turn: int = 6):
    case = _deferral_case(turn=turn)
    _diagnostic(case).reported_done_in_turn = 5
    _absence_row(case, turn=6)
    return case


def _refused_other_superseded():
    case = _registered_case(turn=9)
    _absence_row(case, turn=7)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description=_OTHER,
            proposed_in_turn=8,
            state="superseded",
        )
    )
    return case


def _refused_grid(reported: int, absent: int):
    case = _registered_case(turn=10)
    _diagnostic(case).state = "pending"
    _diagnostic(case).reported_done_in_turn = reported
    _absence_row(case, turn=absent)
    return case


def _refused_reproposed_report():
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
    return case


def _refused_earliest_report(same_action: bool):
    case = _deferral_case(turn=9)
    diagnostic = _diagnostic(case)
    diagnostic.state = "superseded"
    accepted = _accepted(case, 8, _FIX)
    (accepted if same_action else diagnostic).reported_done_in_turn = 5
    _absence_row(case, turn=6)
    return case


def _refused_f1():
    case = _deferral_case(turn=8)
    _reported_then_present(case)
    _mitigation(case, accepted=5)
    _presence_row(case, turn=6)
    _accepted(case, 8, _FIX)
    _absence_row(case, turn=8)
    return case


def _refused_newest(mitigated: bool):
    case = _deferral_case(turn=9)
    if mitigated:
        _mitigation(case, accepted=2)
    _reported_then_present(case)
    _accepted(case, 7, _FIX)
    _absence_row(case, turn=8)
    return case


def _refused_rerun():
    case = _deferral_case(turn=9)
    _diagnostic(case).reported_done_in_turn = 7
    _accepted(case, 3, _FIX)
    _presence_row(case, turn=4)
    _mitigation(case, accepted=5)
    _presence_row(case, turn=6)
    _absence_row(case, turn=8)
    return case


def _refused_superseded_only():
    case = _deferral_case(turn=9)
    _reported_then_present(case)
    _accepted(case, 7, _OTHER)
    _absence_row(case, turn=8)
    return case


def _refused_failed_fix(reported: bool):
    case = _deferral_case(turn=9)
    if reported:
        _diagnostic(case).reported_done_in_turn = 3
    else:
        _diagnostic(case).state = "superseded"
        _accepted(case, 3, _FIX)
    _presence_row(case, turn=4)
    _accepted(case, 6, _OTHER)
    _absence_row(case, turn=7)
    return case


def _refused_later_mitigation(workaround: bool):
    case = _registered_case(fix_turn=3, turn=7)
    _absence_row(case, turn=4)
    if workaround:
        _workaround(case, reported=5)
    else:
        _mitigation(case, accepted=5)
    _absence_row(case, turn=6)
    return case


def _refused_superseded_by_another():
    case = _deferral_case(turn=8)
    _diagnostic(case).state = "superseded"
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description=_OTHER,
            proposed_in_turn=4,
            state="superseded",
        )
    )
    _accepted(case, 6, _FIX)
    _absence_row(case, turn=7)
    return case


def _refused_no_claim():
    case = _registered_case(fix_turn=10, turn=10)
    _absence_row(case, turn=10)
    return case


#: Every refused fixture of this file, by the row it comes from.
_REFUSED_FIXTURES = {
    "census_360fea23ebff": _refused_360,
    "census_da0a3bc562a4": _refused_da0a,
    "census_4250ec340c1a": _refused_4250,
    "census_c4594a7b33fa": _refused_report,
    "grid_other_superseded": _refused_other_superseded,
    "grid_relief_at_r": lambda: _refused_grid(4, 7),
    "grid_relief_at_the_report": lambda: _refused_grid(8, 8),
    "grid_reproposed_report": _refused_reproposed_report,
    "grid_earliest_report": lambda: _refused_earliest_report(False),
    "grid_earliest_report_own": lambda: _refused_earliest_report(True),
    "trace_failed_report": _refused_f1,
    "trace_newest_mitigated": lambda: _refused_newest(True),
    "trace_newest": lambda: _refused_newest(False),
    "trace_rerun": _refused_rerun,
    "trace_superseded_only": _refused_superseded_only,
    "trace_failed_accepted": lambda: _refused_failed_fix(False),
    "trace_failed_reported": lambda: _refused_failed_fix(True),
    "trace_later_mitigation": lambda: _refused_later_mitigation(False),
    "trace_later_workaround": lambda: _refused_later_mitigation(True),
    "trace_superseded_by_another": _refused_superseded_by_another,
    "offer_registered_after_report": lambda: _refused_report(turn=8),
    "offer_no_claim": _refused_no_claim,
}

#: The notice's route: the remaining work alone, or beside the named fix's
#: re-proposal in either position, that re-proposal registered or not.
_ROUTES = [
    (("remaining",), False),
    (("remaining", "fix"), False),
    (("remaining", "fix"), True),
    (("fix", "remaining"), False),
    (("fix", "remaining"), True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "registered"),
    _ROUTES,
    ids=["-".join(o) + ("-registered" if r else "") for o, r in _ROUTES],
)
@pytest.mark.parametrize("name", list(_REFUSED_FIXTURES))
async def test_the_notice_route_keeps_the_deferral(name, order, registered):
    """INV-49: a response that follows the notice is never refused, whatever
    its order, on that turn or the next one that sends no claim."""
    probe = _REFUSED_FIXTURES[name]()
    named = _refusal(probe)
    assert named is not None, "the fixture must be refused"
    fix = next(a for a in probe.proposed_actions if a.action_id in named).description
    case = _REFUSED_FIXTURES[name]()
    texts = {"remaining": _REMAINING, "fix": fix}
    entries = [entry for kind in order for entry in _fix_entry(texts[kind])]
    milestones = {"solution_feasible": "deferred"}
    if registered:
        milestones.update(
            solution_accepted=True,
            accepted_action_ref=f"new_index_{order.index('fix')}",
        )

    await _apply(
        case, solutions_to_add=entries, milestones=MilestoneUpdates(**milestones)
    )
    assert case.progress.solution_feasible == SolutionFeasible.DEFERRED

    case.current_turn += 1
    await _apply(case)
    assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
