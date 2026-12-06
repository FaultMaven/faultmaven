"""A deferral over an applied fix, accepted or reported (#3300, INV-49).

#3302 refused ``solution_feasible: "deferred"`` over a reported fix the record
shows working; a registered (accepted) fix the record shows working still
opened the close saying the fix "can't be applied or verified during this
session". The census of the dev DB's deferral claims (11 cases) is one row per
cell here, each built from its case's shape, plus the grid's two added
dimensions (resolution readiness; a rejected other fix), the
``DEFERRED_RESOLVE`` → ``BACKSTOP_RESOLVE`` interplay, and the close copy
that says whether a fix was carried out.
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

_APPLIED_COPY = "a fix was carried out in this session"
_UNAPPLIED_COPY = "the fix can't be applied or verified during this session"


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
        the relief, so the deferral stands and the close is offered, with
        the copy that says a fix was carried out."""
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
        assert _APPLIED_COPY in metadata["deferred_solution_gate_message"]

    async def test_an_accepted_fix_never_seen_gone_after_leaves_it_deferred(self):
        """``case_076a60d585b3``: the absence after the T7 fix names no row
        that showed the problem; the deferral stands, with the applied copy."""
        case = _registered_case(turn=9)
        _absence_row(case, turn=8, rechecks=None)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )
        narrated(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert _APPLIED_COPY in metadata["deferred_solution_gate_message"]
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
        assert _UNAPPLIED_COPY in metadata["deferred_solution_gate_message"]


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


@pytest.mark.asyncio
class TestTheCloseCopy:
    """The offer says a fix was carried out exactly when the close line that
    follows it does (``replies.carried_out_fixes``, or a reported change)."""

    @staticmethod
    async def _copy_and_line(case) -> tuple[str, str]:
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
        return metadata["deferred_solution_gate_message"], line

    async def test_not_carried_out(self):
        copy, line = await self._copy_and_line(_deferral_case())
        assert _UNAPPLIED_COPY in copy
        assert "It was not carried out in the case." in line

    async def test_an_accepted_fix_carried_out(self):
        copy, line = await self._copy_and_line(_registered_case(turn=9))
        assert _APPLIED_COPY in copy
        assert "It was carried out (turn 7)." in line

    async def test_a_mix_a_mitigation_alone_is_no_fix(self):
        case = _deferral_case(turn=9)
        _mitigation(case, accepted=4)
        copy, line = await self._copy_and_line(case)
        assert _UNAPPLIED_COPY in copy
        assert "It was not carried out in the case." in line

    async def test_a_mix_a_mitigation_and_a_reported_fix(self):
        """#3300 I1: the line calls the report "a proposed action … not
        registered as a fix", so the copy says no fix was carried out."""
        case = _deferral_case(turn=9)
        _mitigation(case, accepted=4)
        _diagnostic(case).reported_done_in_turn = 5
        copy, line = await self._copy_and_line(case)
        assert _UNAPPLIED_COPY in copy
        assert "The user reported carrying out a proposed action (turn 5)" in line

    @pytest.mark.parametrize("kind", ["workaround", "diagnostic", "fix"])
    async def test_a_report_alone_is_no_fix_carried_out(self, kind):
        """#3300 I1: a reported workaround, plain diagnostic or downgraded
        fix: the line says "not registered as a fix", and so does the copy."""
        case = _deferral_case(turn=9)
        if kind == "workaround":
            _workaround(case, reported=5)
        elif kind == "fix":
            _diagnostic(case).reported_done_in_turn = 5
        else:
            case.proposed_actions.append(
                ProposedAction(
                    case_id=case.case_id,
                    action_type=InvestigationActionType.DIAGNOSTIC,
                    description="Read the unit's journal",
                    proposed_in_turn=3,
                    reported_done_in_turn=5,
                )
            )
        copy, line = await self._copy_and_line(case)
        assert _UNAPPLIED_COPY in copy
        assert "not registered as a fix of the identified cause" in line

    async def test_a_relapse_is_still_carried_out(self):
        case = _registered_case(turn=9)
        _absence_row(case, turn=7)
        _presence_row(case, turn=8)
        copy, line = await self._copy_and_line(case)
        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert _APPLIED_COPY in copy
        assert "not carried out" not in line


class TestTheCopyReadsTheRecord:
    """#3300 I1, I2: the copy's ``carried_out`` is the closing line's
    ``deferred_fix_carried_out``, read from any record, ruled or not."""

    @staticmethod
    def _record(window=None):
        record = narration_outcome(_registered_case(turn=9))
        if window is not None:
            (attempt,) = record.attempts
            attempt.window = FixWindowRecord(fix_turn=7, state=window)
        return record

    @staticmethod
    def _copy(record, verdict=None) -> str:
        if verdict is None and record is not None:
            verdict = record.closure.eligibility
        params = {"proposal_id": "p", "verdict": verdict}
        return render_offer(
            OfferCode.DEFERRED_CLOSE,
            narrated_params(OfferCode.DEFERRED_CLOSE, params, record, None),
        )

    @staticmethod
    def _line(record) -> str:
        return closed_line(
            ClosureReason.SOLUTION_DEFERRED,
            record.cause.identification_leg,
            record.attempts,
            record.reported_change_turns,
        )

    def test_a_failed_window_claims_no_fix_carried_out(self):
        record = self._record(FixWindowState.FAILED)
        assert _UNAPPLIED_COPY in self._copy(record)
        assert (
            self._line(record)
            == "Case closed — cause identified and a fix is on record."
        )

    def test_a_succeeded_window_is_carried_out(self):
        record = self._record(FixWindowState.SUCCEEDED)
        assert _APPLIED_COPY in self._copy(record)
        assert "It was carried out (turn 7)." in self._line(record)

    def test_a_flipped_verdict_still_reads_the_record(self):
        record = self._record()
        flipped = next(v for v in ClosureEligibility if v != record.closure.eligibility)
        assert _APPLIED_COPY in self._copy(record, flipped)
        assert "It was carried out (turn 7)." in self._line(record)

    def test_no_record_claims_no_fix_carried_out(self):
        """With no record, the closing line is the reason's alone, which
        claims nothing carried out, and the copy says the same."""
        assert _UNAPPLIED_COPY in self._copy(None, ClosureEligibility.HAS_SUBSTANCE)
