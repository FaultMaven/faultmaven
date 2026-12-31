"""What the user did is recorded apart from what it counts toward (INV-49, #3039).

``case_61110c61f798``: the user carried out the fix the assistant proposed
before any root cause was established and said so ("Done: …"). The model set
``solution_accepted``; the gate refused it, because a fix proposed before its
licence is an M5-downgraded DIAGNOSTIC (or was never minted), and nothing
recorded that the change happened. Later turns read the state it produced as
unexplained and asked who made it, and the closure said "No fix was carried
out in the case."

- ``TestTheReportIsRecorded`` — every refusal of a report stamps
  ``reported_done_in_turn``; nothing else moves (no gate, window, liveness).
- ``TestOnlyAReportRecords`` — the simulator's report sentences: a held,
  refused or unjustified report records nothing.
- ``TestTheRecordRenders`` — ``<pending_action>`` drops a reported change and
  ``<user_changes>`` shows it, with the rule, and the register line only once
  the record holds an identified cause.
- ``TestTheClosureLine`` — "No fix was carried out" is no longer said over a
  report.
- ``TestADeferralOverAVerifiedReport`` and ``TestTheRefusalNotice`` — the
  stamp's one reader outside narration and the outcome fold: a deferred
  claim is refused, before the deferred-close proposer reads it, over a
  reported fix after which the record shows the problem gone and not back
  (``case_c4594a7b33fa``), and the deferrals it leaves (applied but
  unverified, a relapse, a workaround, another fix not superseded, a
  mitigation or workaround run the record does not show failing before the
  report (present after it with no relief after that), a problem not
  verified). A registered fix's deferral is ``test_applied_fix_deferral_3300``'s.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.cause_assurance import fix_windows
from faultmaven.core.investigation.milestone_engine import response_application
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    FIX_JUSTIFICATION_KEY,
)
from faultmaven.core.investigation.milestone_engine.terminal_proposals import (
    _refuse_deferral_over_applied_fix,
)
from faultmaven.core.investigation.narration.codes import NoticeCode
from faultmaven.core.investigation.narration.notices import render_notice
from faultmaven.core.investigation.narration.replies import closed_line
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    USER_CHANGES_REGISTER_LINE,
    USER_CHANGES_REPROPOSE_LINE,
    USER_CHANGES_RULE,
    build_investigation_context,
    user_changes_block,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates, SolutionToAdd
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    ClosureReason,
    EvidenceCategory,
    ProblemStatus,
    ProblemVerification,
    SolutionFeasible,
    reported_change_turns,
    unregistered_reported_changes,
)
from faultmaven.modules.case.domain.models.conclusion import (
    ConfidenceLevel,
    RootCauseConclusion,
)
from faultmaven.modules.case.domain.models.solution import (
    InvestigationActionType,
    ProposedAction,
    Solution,
    SolutionType,
)
from tests.case_builders import FIX_REPORT, user_said
from tests.unit.core.investigation.bound_rows import (
    bound_evidence,
    bound_to_add,
    upload,
)
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_m5_recovery_1679 import (
    _case,
    _downgraded_case,
    _make_engine,
    _meta,
    _Updates,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_chain_emission(monkeypatch):
    """The chain-emission tail stubbed, as the M5 tests do: the applier reads
    both from its own module namespace."""
    monkeypatch.setattr(
        response_application, "_apply_chain_emission", lambda *a, **k: None
    )
    monkeypatch.setattr(
        response_application, "_nudge_ambiguous_orphan_chains", lambda *a, **k: None
    )


_FIX = "Point ExecStart at /usr/bin/billing-exporter"


def _diagnostic(case):
    (action,) = [
        a
        for a in case.proposed_actions
        if a.action_type == InvestigationActionType.DIAGNOSTIC
    ]
    return action


def _fix_entry(description: str = _FIX) -> list[SolutionToAdd]:
    return [
        SolutionToAdd(
            description=description,
            solution_type=SolutionType.CONFIG_CHANGE,
            estimated_impact="the unit starts",
            risks="low",
            commands=["systemctl daemon-reload"],
        )
    ]


async def _apply(case, metadata=None, **fields):
    metadata = _meta() if metadata is None else metadata
    await _make_engine().responses._apply_investigation_updates(
        case, _Updates(**fields), metadata
    )
    return metadata


def _notices(case, metadata) -> str:
    return "\n".join(narrated(case, metadata))


@pytest.mark.asyncio
class TestTheReportIsRecorded:
    async def test_a_report_naming_the_downgraded_action_is_recorded(self):
        """``case_471402312da2`` turn 5: the ref names the DIAGNOSTIC that M5
        downgraded the turn before; ``_fix_named_by`` refuses it."""
        case = _downgraded_case()
        action = _diagnostic(case)
        windows_before = fix_windows(case)

        metadata = await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=action.action_id
            ),
        )

        assert action.reported_done_in_turn == 5
        # Registers nothing: the gate, the action's state and the windows stand.
        assert case.progress.solution_accepted is False
        assert case.progress.solution_proposed is False
        assert action.state == "pending"
        assert action.accepted_in_turn is None
        assert case.action_attempts == []
        assert fix_windows(case) == windows_before
        text = _notices(case, metadata)
        assert "'solution_accepted' was not registered" in text
        assert f"{action.action_id} is on record as carried out at turn 5" in text

    async def test_a_change_never_on_record_is_recorded_through_its_re_proposal(
        self,
    ):
        """``case_61110c61f798`` turn 4: nothing was ever minted. The notice's
        path — re-propose it, named by new_index_N — mints the downgraded
        DIAGNOSTIC and records the report in the same apply."""
        case = _case(leading_likelihood=0.4)

        metadata = await _apply(
            case,
            solutions_to_add=_fix_entry(),
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref="new_index_0"
            ),
        )

        action = _diagnostic(case)
        assert action.reported_done_in_turn == case.current_turn
        assert case.progress.solution_accepted is False
        assert "is on record as carried out" in _notices(case, metadata)

    async def test_a_report_with_no_ref_and_its_re_proposal_is_recorded(self):
        case = _case(leading_likelihood=0.4)

        await _apply(
            case,
            solutions_to_add=_fix_entry(),
            milestones=MilestoneUpdates(solution_accepted=True),
        )

        assert _diagnostic(case).reported_done_in_turn == case.current_turn

    async def test_a_report_naming_nothing_on_record_asks_for_the_name(self):
        """No ref, nothing pending, nothing proposed: there is no action to
        stamp, and the notice says how to put the change on record."""
        case = _case(leading_likelihood=0.4)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_accepted=True)
        )

        assert case.proposed_actions == []
        text = _notices(case, metadata)
        assert "put it on record in ONE response" in text
        assert "recorded as carried out (<user_changes>)" in text

    async def test_the_first_report_wins(self):
        case = _downgraded_case()
        action = _diagnostic(case)
        accept = MilestoneUpdates(
            solution_accepted=True, accepted_action_ref=action.action_id
        )
        await _apply(case, milestones=accept)
        case.current_turn = 7
        await _apply(case, milestones=accept)

        assert action.reported_done_in_turn == 5

    async def test_a_later_licensed_re_proposal_registers_at_its_own_turn(self):
        """The recorded change becomes the fix only through the existing
        registration path, dated at the registration (no backdating)."""
        case = _downgraded_case()
        action = _diagnostic(case)
        await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=action.action_id
            ),
        )
        case.current_turn = 8

        await _apply(
            case,
            root_cause_conclusion=SimpleNamespace(
                root_cause="ExecStart points at a binary the upgrade moved",
                mechanism="systemd cannot exec the configured path (203/EXEC)",
                evidence_ids=["ev_000000000001"],
                likelihood=0.85,
            ),
            solutions_to_add=_fix_entry(),
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref="new_index_0"
            ),
        )

        (solution,) = [
            a
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.SOLUTION
        ]
        assert solution.state == "accepted"
        assert solution.accepted_in_turn == 8
        assert solution.reported_done_in_turn is None
        assert action.reported_done_in_turn == 5  # never cleared
        assert reported_change_turns(case) == []  # registered under its identity

    async def test_a_reworded_re_proposal_registers_as_another_fix(self):
        """#3047: a fix's identity is its description, so a re-proposal that
        rewords the reported change registers as another fix at its own turn,
        and the report stays listed as not registered (never backdated)."""
        case = _downgraded_case()
        action = _diagnostic(case)
        await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=action.action_id
            ),
        )
        case.current_turn = 8

        await _apply(
            case,
            root_cause_conclusion=SimpleNamespace(
                root_cause="ExecStart points at a binary the upgrade moved",
                mechanism="systemd cannot exec the configured path (203/EXEC)",
                evidence_ids=["ev_000000000001"],
                likelihood=0.85,
            ),
            solutions_to_add=_fix_entry("Correct the unit's executable path"),
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref="new_index_0"
            ),
        )

        (solution,) = [
            a
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.SOLUTION
        ]
        assert solution.state == "accepted"
        assert solution.accepted_in_turn == 8
        assert action.state != "accepted" and action.accepted_in_turn is None
        assert [w.fix_turn for w in fix_windows(case)] == [None, 8]
        assert reported_change_turns(case) == [5]

    async def test_a_reported_workaround_is_recorded_by_mitigation_accepted(self):
        """The mitigation twin: a WORKAROUND 3D downgraded (no symptom
        evidence), reported through ``mitigation_accepted``."""
        case = _case(leading_likelihood=0.4)
        case.evidence.clear()
        await _apply(
            case,
            solutions_to_add=[
                SolutionToAdd(
                    description="Restart billing-exporter",
                    solution_type=SolutionType.WORKAROUND,
                    estimated_impact="restores scraping",
                    risks="low",
                )
            ],
        )
        action = _diagnostic(case)
        case.current_turn = 5

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert action.reported_done_in_turn == 5
        assert case.progress.mitigation is None
        assert f"{action.action_id} is on record as carried out" in _notices(
            case, metadata
        )


#: The simulator's report sentences (#3039, simulator comment). The engine
#: reads none of them: whether the model sets ``solution_accepted`` is the
#: report. A positive form sets it; a held or refused one does not.
_REPORTS = [
    ('Done: "<change>".', True),
    ('That\'s already in place: "<change>".', True),
    ('Yes, that\'s done: "<change>".', True),
    ('I last made "<change>" at 04:44.', True),
    ('… — read after I made "<change>"', True),
    ('No, I haven\'t made "<change>".', False),
    (
        'I haven\'t made "<change>" — what I asked about the root cause is '
        "still open.",
        False,
    ),
]


@pytest.mark.asyncio
class TestOnlyAReportRecords:
    @pytest.mark.parametrize("sentence,reported", _REPORTS)
    async def test_each_simulator_sentence(self, sentence, reported):
        case = _downgraded_case()
        action = _diagnostic(case)
        milestones = (
            MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=action.action_id
            )
            if reported
            else MilestoneUpdates(accepted_action_ref=action.action_id)
        )

        await _apply(case, milestones=milestones)

        assert (action.reported_done_in_turn == 5) is reported, sentence

    async def test_an_unjustified_report_records_nothing(self):
        case = _downgraded_case()
        action = _diagnostic(case)
        metadata = _meta()
        metadata[FIX_JUSTIFICATION_KEY] = "solution_accepted lacks a justification"

        await _apply(
            case,
            metadata,
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=action.action_id
            ),
        )

        assert action.reported_done_in_turn is None


class _Fold:
    """A narration fold double: ``outcome`` returns the record given."""

    def __init__(self, leg=None, record=True):
        self._record = (
            SimpleNamespace(
                cause=SimpleNamespace(identification_leg=leg),
                problem=SimpleNamespace(status=ProblemStatus.VERIFIED),
            )
            if record
            else None
        )

    def outcome(self, _block):
        return self._record


def _reported_case():
    case = _downgraded_case()
    _diagnostic(case).reported_done_in_turn = 5
    case.current_turn = 7
    return case


class TestTheRecordRenders:
    def test_the_block_lists_the_change_with_its_turn_and_the_rule(self):
        case = _reported_case()
        action = _diagnostic(case)

        block = user_changes_block(case, _Fold())

        assert block.startswith("<user_changes>")
        assert block.endswith("</user_changes>")
        assert f"- [T5] {action.action_id}: {_FIX} — recorded as carried out" in block
        assert USER_CHANGES_RULE in block
        assert USER_CHANGES_REGISTER_LINE not in block

    def test_the_register_line_follows_an_identified_cause_on_record(self):
        case = _reported_case()
        assert USER_CHANGES_REGISTER_LINE in user_changes_block(
            case, _Fold(leg="chain")
        )
        assert USER_CHANGES_REGISTER_LINE not in user_changes_block(
            case, _Fold(record=False)
        )

    def test_the_register_line_names_the_action_id(self):
        """#3039 R2: a recorded downgraded fix registers by its ACTION_ID,
        its report kept on record at its turn."""
        block = user_changes_block(_reported_case(), _Fold(leg="chain"))
        assert "accepted_action_ref naming its ACTION_ID" in block
        assert "leave accepted_fix_reported_in unset" in block
        assert USER_CHANGES_REPROPOSE_LINE not in block

    def test_a_recorded_withdrawn_solution_registers_by_name(self):
        """A SOLUTION withdrawn ``license_lost`` registers by its ACTION_ID
        (#3382, superseding the 2026-10-21 ruling), so its row takes the
        register line, not the re-proposal (#3047)."""
        case = _reported_case()
        action = _diagnostic(case)
        action.action_type = InvestigationActionType.SOLUTION
        action.state, action.superseded_reason = "superseded", "license_lost"
        block = user_changes_block(case, _Fold(leg="chain"))
        assert USER_CHANGES_REGISTER_LINE in block
        assert USER_CHANGES_REPROPOSE_LINE not in block

    def test_a_superseded_reported_change_still_renders(self):
        """``_retire_shadowed_diagnostic_asks`` may supersede it: the block
        reads the field, never the state."""
        case = _reported_case()
        action = _diagnostic(case)
        action.state = "superseded"
        action.superseded_reason = "stale_pending"

        assert f"[T5] {action.action_id}" in user_changes_block(case, _Fold())

    def test_a_registered_fix_is_listed_once_as_registered(self):
        case = _reported_case()
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=8,
                state="accepted",
                accepted_in_turn=8,
            )
        )

        block = user_changes_block(case, _Fold())

        # Listed once, at the report turn (#3039 R2).
        assert block.count(_FIX) == 1
        assert "[T5]" in block and "registered as the fix at turn 8" in block
        assert "[T8]" not in block

    def test_no_change_no_block(self):
        assert user_changes_block(_downgraded_case(), _Fold()) == ""

    def test_the_prompt_moves_a_reported_change_out_of_pending_action(self):
        before = build_investigation_context(_downgraded_case(), "status pasted")
        assert "<pending_action>" in before["pending_action"]
        assert "IF_CARRIED_OUT: set solution_accepted" in before["pending_action"]
        assert "Actions the user reported carrying out" not in before["pending_action"]

        after = build_investigation_context(_reported_case(), "status pasted")
        assert "<pending_action>" not in after["pending_action"]
        assert "<user_changes>" in after["pending_action"]
        assert USER_CHANGES_RULE in after["pending_action"]

    def test_the_block_is_capped_newest_kept(self):
        case = _downgraded_case()
        case.proposed_actions.clear()
        for turn in range(1, 12):
            case.proposed_actions.append(
                ProposedAction(
                    case_id=case.case_id,
                    action_type=InvestigationActionType.DIAGNOSTIC,
                    description=f"change {turn}",
                    proposed_in_turn=turn,
                    reported_done_in_turn=turn,
                )
            )

        block = user_changes_block(case, _Fold())

        assert "[... 3 earlier actions omitted ...]" in block
        assert "[T3]" not in block and "[T4]" in block and "[T11]" in block


class TestTheClosureLine:
    def test_a_reported_change_is_said_instead_of_no_fix(self):
        line = closed_line(
            ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE, "chain", (), reported=[4]
        )
        assert "No fix was carried out" not in line
        assert "The user reported carrying out a proposed action (turn 4)" in line
        assert "not registered as a fix of the identified cause" in line

    def test_with_no_report_the_line_is_unchanged(self):
        line = closed_line(ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE, "chain", ())
        assert line.endswith("No fix was recorded as carried out in the case.")

    def test_a_deferred_fix_with_a_report(self):
        line = closed_line(ClosureReason.SOLUTION_DEFERRED, "chain", (), reported=[4])
        assert "It was not recorded as carried out in the case." not in line
        assert "(turn 4)" in line

    def test_the_turns_come_from_the_unregistered_reports(self):
        assert reported_change_turns(_reported_case()) == [5]
        assert reported_change_turns(_downgraded_case()) == []


@pytest.mark.asyncio
class TestReviewCases:
    """The review of #3049: the report's own turn, refused SOLUTION bearers,
    the workaround marker and the cue."""

    async def test_a_report_declared_in_the_previous_message_is_dated_there(self):
        case = _downgraded_case()
        action = _diagnostic(case)
        case.current_turn = 6
        user_said(case, 5)

        await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True,
                accepted_action_ref=action.action_id,
                accepted_fix_reported_in="previous_message",
                accepted_fix_report_quote=FIX_REPORT,
            ),
        )

        assert action.reported_done_in_turn == 5

    @pytest.mark.parametrize("state", ["superseded", "rejected"])
    async def test_a_refused_solution_bearer_is_recorded(self, state):
        """A SOLUTION withdrawn while its cause was down, or rejected, is
        refused; the user's report of carrying it out is still recorded."""
        case = _case(leading_likelihood=0.4)
        case.current_turn = 6
        solution = ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description=_FIX,
            proposed_in_turn=4,
            state=state,
            superseded_reason="license_lost" if state == "superseded" else None,
            superseded_in_turn=5 if state == "superseded" else None,
        )
        case.proposed_actions.append(solution)

        metadata = await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True, accepted_action_ref=solution.action_id
            ),
        )

        assert solution.reported_done_in_turn == 6
        assert solution.state == state
        assert case.progress.solution_accepted is False
        assert reported_change_turns(case) == [6]
        assert "is on record as carried out at turn 6" in _notices(case, metadata)

    @pytest.mark.parametrize("reason", ["downgraded (M5)", WHY_OPEN_DOWNGRADE_REASON])
    async def test_mitigation_accepted_never_stamps_a_downgraded_fix(self, reason):
        """Only the 3D marker makes a DIAGNOSTIC a workaround: an M5 copy
        sharing a workaround's text is not stamped by mitigation_accepted.
        The notice names the fix and the channel that records it
        (``case_068b23d0c444`` turn 17, ``case_076a60d585b3`` turn 6)."""
        case = _downgraded_case()
        action = _diagnostic(case)
        action.downgrade_reason = reason
        case.solutions.append(
            Solution(
                solution_id="sol_000000000001",
                solution_type=SolutionType.WORKAROUND,
                title="Solution: workaround",
                immediate_action=action.description,
            )
        )

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert action.reported_done_in_turn is None
        aid = action.action_id
        text = _notices(case, metadata)
        assert "'mitigation_accepted' was not registered" in text
        assert f"DIAGNOSTIC {aid} is a downgraded fix" in text
        assert f"set solution_accepted with accepted_action_ref {aid}" in text
        assert "on record as carried out" not in text

    async def test_the_named_fix_is_recorded_at_the_report_turn(self):
        """The turn after the notice, the model names the fix as told, with
        the report in the previous message: stamped at the report's turn."""
        case = _downgraded_case()
        action = _diagnostic(case)
        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )
        assert action.reported_done_in_turn is None
        assert "is a downgraded fix" in _notices(case, metadata)
        # The cue the notice points at, rendered while the fix is unreported.
        cue = build_investigation_context(case, "status pasted")["pending_action"]
        assert f"accepted_action_ref: {action.action_id}" in cue
        case.current_turn = 6
        user_said(case, 5)

        await _apply(
            case,
            milestones=MilestoneUpdates(
                solution_accepted=True,
                accepted_action_ref=action.action_id,
                accepted_fix_reported_in="previous_message",
                accepted_fix_report_quote=FIX_REPORT,
            ),
        )

        assert action.reported_done_in_turn == 5
        assert action.state == "pending"
        assert case.progress.solution_accepted is False

    async def test_a_pending_workaround_wins_over_a_downgraded_fix(self):
        """Both pending: the 3D workaround type-matches and is stamped; the
        fix is neither stamped nor named."""
        case = _downgraded_case()
        fix = _diagnostic(case)
        workaround = ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="Restart billing-exporter",
            proposed_in_turn=4,
            downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
        )
        case.proposed_actions.append(workaround)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert workaround.reported_done_in_turn == 5
        assert fix.reported_done_in_turn is None
        assert "is a downgraded fix" not in _notices(case, metadata)

    async def test_a_reported_workaround_does_not_hide_an_unreported_fix(self):
        """A workaround stamped earlier is not matched again: the report of
        the fix proposed since is named, not absorbed by the old stamp."""
        case = _downgraded_case()
        fix = _diagnostic(case)
        workaround = ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="Restart billing-exporter",
            proposed_in_turn=2,
            downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
            reported_done_in_turn=3,
        )
        case.proposed_actions.insert(0, workaround)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert workaround.reported_done_in_turn == 3
        assert fix.reported_done_in_turn is None
        assert f"DIAGNOSTIC {fix.action_id} is a downgraded fix" in _notices(
            case, metadata
        )

    async def test_a_reported_newest_fix_hides_nothing_behind_it(self):
        """The newest downgraded fix already on record: nothing is named, not
        even an older unreported fix (no reach past the newest)."""
        case = _downgraded_case()
        older = _diagnostic(case)
        reported = ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="Pin billing-exporter to 2.4.1",
            proposed_in_turn=4,
            downgrade_reason=WHY_OPEN_DOWNGRADE_REASON,
            reported_done_in_turn=4,
        )
        case.proposed_actions.append(reported)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert older.reported_done_in_turn is None
        assert "is a downgraded fix" not in _notices(case, metadata)

    async def test_a_repeated_workaround_report_stamps_no_older_workaround(self):
        """The newest workaround already on record: a repeated
        mitigation_accepted re-reads its stamp and never falls back to an
        older workaround the user did not report."""
        case = _case(leading_likelihood=0.4)
        case.current_turn = 7
        w1, w2 = (
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description=text,
                proposed_in_turn=turn,
                downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
                reported_done_in_turn=reported,
            )
            for text, turn, reported in [
                ("Restart billing-exporter", 2, None),
                ("Scale billing-exporter to two replicas", 4, 5),
            ]
        )
        case.proposed_actions.extend([w1, w2])

        await _apply(case, milestones=MilestoneUpdates(mitigation_accepted=True))

        assert w1.reported_done_in_turn is None
        assert w2.reported_done_in_turn == 5

    async def test_the_notice_names_the_fix_whatever_pending_action_renders(self):
        """A licensed SOLUTION proposed after the downgraded fix is what
        <pending_action> renders; the notice still carries the fix's ref."""
        case = _downgraded_case()
        fix = _diagnostic(case)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="Remove the local unit override",
                proposed_in_turn=5,
            )
        )
        case.current_turn = 6

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert (
            f"set solution_accepted with accepted_action_ref {fix.action_id}"
            in _notices(case, metadata)
        )

    @pytest.mark.parametrize("licensed", [False, True])
    async def test_the_notice_names_one_route_whatever_the_licence(self, licensed):
        """#3039 R2: the ref registers the fix once its cause is established
        and records it until then, so the clause reads no licence."""
        case = _deferral_case() if licensed else _downgraded_case()
        fix = _diagnostic(case)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        text = _notices(case, metadata)
        assert f"DIAGNOSTIC {fix.action_id} is a downgraded fix" in text
        assert (
            f"set solution_accepted with accepted_action_ref {fix.action_id} "
            "(accepted_fix_reported_in previous_message, with "
            "accepted_fix_report_quote, when they reported it in the message "
            "before this one): that registers it as the fix once its "
            "root cause is established, and puts the report on record until "
            "then."
        ) in text
        assert "re-propose it, with its description unchanged" not in text
        assert fix.reported_done_in_turn is None

    async def test_a_mitigation_report_with_nothing_downgraded_names_nothing(self):
        """``case_0bab2dc5aa92`` turn 6 shape: the user reports a change no
        stored action holds (the downgraded fix comes a turn later)."""
        case = _case(leading_likelihood=0.4)
        case.current_turn = 6

        metadata = await _apply(
            case, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert reported_change_turns(case) == []
        text = _notices(case, metadata)
        assert "'mitigation_accepted' was not registered" in text
        assert "is a downgraded fix" not in text

    async def test_an_unjustified_solution_report_does_not_hold_back_a_workaround(
        self,
    ):
        case = _case(leading_likelihood=0.4)
        case.evidence.clear()
        await _apply(
            case,
            solutions_to_add=[
                SolutionToAdd(
                    description="Restart billing-exporter",
                    solution_type=SolutionType.WORKAROUND,
                    estimated_impact="restores scraping",
                    risks="low",
                )
            ],
        )
        action = _diagnostic(case)
        case.current_turn = 5
        metadata = _meta()
        metadata[FIX_JUSTIFICATION_KEY] = "solution_accepted lacks a justification"

        await _apply(
            case, metadata, milestones=MilestoneUpdates(mitigation_accepted=True)
        )

        assert action.reported_done_in_turn == 5


class TestTheCue:
    def _pending(self, case, fold):
        from faultmaven.core.investigation.prompts.context_builder.assembly import (
            _if_carried_out,
        )

        return _if_carried_out(case, _diagnostic(case), fold)

    def test_a_downgraded_fix_is_named_while_the_cause_is_down(self):
        cue = self._pending(_downgraded_case(), _Fold())
        assert "set solution_accepted, with accepted_action_ref: act_" in cue

    def test_once_the_cause_is_identified_the_cue_registers(self):
        """By its ACTION_ID (#3039 R2); an unstamped fix's cue never says to
        leave the declaration unset."""
        case = _downgraded_case()
        cue = self._pending(case, _Fold(leg="rcc"))
        aid = _diagnostic(case).action_id
        assert f"set solution_accepted, with accepted_action_ref: {aid}, " in cue
        assert "registers it as the fix" in cue
        assert "re-propose" not in cue and "accepted_fix_reported_in" not in cue

    def test_a_downgraded_workaround_is_reported_by_mitigation_accepted(self):
        case = _downgraded_case()
        _diagnostic(case).downgrade_reason = NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON
        cue = self._pending(case, _Fold(leg="rcc"))
        assert "set mitigation_accepted" in cue
        assert "solution_accepted" not in cue

    def test_a_recorded_workaround_says_why_and_gets_no_register_line(self):
        case = _reported_case()
        _diagnostic(case).downgrade_reason = NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON

        block = user_changes_block(case, _Fold(leg="chain"))

        assert "not registered as the mitigation (no symptom evidence" in block
        assert USER_CHANGES_REGISTER_LINE not in block


# ---------------------------------------------------------------------------
# A deferral over a reported fix the record shows worked (#3039)
# ---------------------------------------------------------------------------

#: The notice the refusal records, as the model reads it.
_REFUSED = "solution_feasible is not 'deferred'"

#: The two routes a report reaches the deferral refusal by: on record from
#: an earlier turn, or named now, which registers it (#3039 R2).
_ROUTES = pytest.mark.parametrize("named", [False, True], ids=["recorded", "by_name"])


async def _report_on_route(case, action, named: bool) -> None:
    """The re-check verifying the report, with the report on record from an
    earlier turn (turn 5) or named in this response."""
    if not named:
        action.reported_done_in_turn = 5
    ref = MilestoneUpdates(solution_accepted=True, accepted_action_ref=action.action_id)
    await _apply(
        case,
        evidence_to_add=[_absence_to_add(case)],
        **({"milestones": ref} if named else {}),
    )
    assert action.state == ("accepted" if named else "pending"), "premise: the route"


def _deferral_case(*, turn: int = 6):
    """``case_c4594a7b33fa``'s shape: the unit fix M5 downgraded at turn 4
    while the why was open, the cause established since (the ``rcc`` leg)
    and the fix documented, so a deferred claim would be offered the close."""
    case = _downgraded_case()
    case.current_turn = turn
    _verified_on(case)
    _diagnostic(case).downgrade_reason = WHY_OPEN_DOWNGRADE_REASON
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="the local unit pins ExecStart to /usr/local/bin/billing-exporter",
        mechanism="the 2.5.0 package moved the binary to /usr/bin (203/EXEC)",
        confidence_level=ConfidenceLevel.CONFIDENT,
        likelihood=0.85,
    )
    case.solutions.append(
        Solution(
            solution_type=SolutionType.CONFIG_CHANGE,
            title="Point the unit at the packaged binary",
            immediate_action=_FIX,
        )
    )
    return case


#: The 203/EXEC symptom row ``_case`` records, which showed the problem.
_SYMPTOM_ROW = "ev_000000000001"


def _verified_on(case, evidence_id: str = _SYMPTOM_ROW) -> None:
    """Record ``evidence_id`` as a row that showed the problem, as
    ``case_c4594a7b33fa``'s verification did, so a re-check naming it binds
    to the problem (``SUBJECT_PROBLEM``)."""
    if case.problem_verification is None:
        case.problem_verification = ProblemVerification(
            symptom_statement=case.description
        )
    case.problem_verification.verifying_evidence_ids = [evidence_id]


def _absence_row(case, turn: int, rechecks: str | None = _SYMPTOM_ROW):
    """The user's re-check showing the unit active, from data uploaded at
    ``turn``, naming the row it re-checks (None: names none), as stored in
    ``case_c4594a7b33fa`` (turn 6)."""
    row = bound_evidence(
        turn=turn,
        evidence_id=f"ev_ab5e{turn:08x}",
        rechecks=rechecks,
        summary="systemd reports billing-exporter active since the restart",
        source_file_id=upload(case, turn),
        collected_by="user",
    )
    case.evidence.append(row)
    return row


def _presence_row(case, turn: int):
    """A re-check from data uploaded at ``turn`` showing the 203/EXEC failure
    again: SYMPTOM_EVIDENCE bound to the problem."""
    row = bound_evidence(
        EvidenceCategory.SYMPTOM_EVIDENCE,
        turn=turn,
        evidence_id=f"ev_5e7e{turn:08x}",
        rechecks=_SYMPTOM_ROW,
        summary="billing-exporter failed again with 203/EXEC",
        source_file_id=upload(case, turn),
        collected_by="user",
    )
    case.evidence.append(row)
    return row


def _workaround(case, reported: int):
    """A restart downgraded for want of symptom evidence, reported run at
    ``reported``."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="Restart billing-exporter",
            proposed_in_turn=2,
            downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
            reported_done_in_turn=reported,
        )
    )


def _mitigation(case, accepted: int):
    """An accepted MITIGATION, run at ``accepted``."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.MITIGATION,
            description="Run billing-exporter from /usr/bin by hand",
            proposed_in_turn=2,
            state="accepted",
            accepted_in_turn=accepted,
        )
    )


def _refuse(case) -> bool:
    """Run the refusal on a DEFERRED case; whether it refused, with its one
    notice."""
    case.progress.solution_feasible = SolutionFeasible.DEFERRED
    metadata = _meta()
    _refuse_deferral_over_applied_fix(case, metadata)
    refused = case.progress.solution_feasible == SolutionFeasible.NOW
    assert _refusals(_notices(case, metadata)) == int(refused)
    return refused


def _absence_to_add(case):
    return bound_to_add(
        case,
        summary="systemd reports billing-exporter active since the restart",
        turn=case.current_turn,
        rechecks=_SYMPTOM_ROW,
    )


def _report_and_defer(action, **fields):
    return MilestoneUpdates(
        solution_accepted=True,
        accepted_action_ref=action.action_id,
        solution_feasible="deferred",
        **fields,
    )


def _refusals(text: str) -> int:
    return text.count(_REFUSED)


@pytest.mark.asyncio
class TestADeferralOverAVerifiedReport:
    async def test_a_report_and_a_deferral_in_one_turn_end_now(self):
        """(a) The turn registers the reported fix by name (the cause is
        established, #3039 R2), records the re-check and claims deferred: the
        claim is refused, once, and no close is offered."""
        case = _deferral_case()
        action = _diagnostic(case)

        metadata = await _apply(
            case,
            evidence_to_add=[_absence_to_add(case)],
            milestones=_report_and_defer(action),
        )

        assert (action.action_type, action.state) == (
            InvestigationActionType.SOLUTION,
            "accepted",
        )
        assert (action.accepted_in_turn, action.reported_done_in_turn) == (6, None)
        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is None
        text = _notices(case, metadata)
        assert _refusals(text) == 1
        assert (
            f"the fix registered as {action.action_id} was carried out at turn 6"
            in (text)
        )

    async def test_a_recorded_report_and_a_later_deferral_end_now(self):
        """(a') The stamped, unregistered route: the report is on record from
        an earlier turn, and the re-check and the deferred claim arrive with
        no ref."""
        case = _deferral_case()
        action = _diagnostic(case)
        action.reported_done_in_turn = 5

        metadata = await _apply(
            case,
            evidence_to_add=[_absence_to_add(case)],
            milestones=MilestoneUpdates(solution_feasible="deferred"),
        )

        assert (action.action_type, action.state) == (
            InvestigationActionType.DIAGNOSTIC,
            "pending",
        )
        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is None
        text = _notices(case, metadata)
        assert _refusals(text) == 1
        assert f"carrying out {action.action_id} ({_FIX}) at turn 5" in text
        assert f"accepted_action_ref {action.action_id}, which registers it" in text

    @_ROUTES
    async def test_a_deferral_from_an_earlier_turn_is_refused_by_the_report(
        self, named
    ):
        """(b) DEFERRED stands from an earlier turn; the report arrives now
        with the re-check verifying it: by name, it registers the fix
        (#3039 R2); recorded, it is on record from an earlier turn."""
        case = _deferral_case()
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        action = _diagnostic(case)

        await _report_on_route(case, action, named)

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is None

    async def test_a_reported_fix_not_yet_seen_working_is_deferred(self):
        """(c) The legitimate deferral: applied, not verified. A re-check
        from before the report does not count."""
        case = _deferral_case()
        action = _diagnostic(case)
        action.reported_done_in_turn = 5
        _absence_row(case, turn=4)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        offer = case.offer_record.open
        assert (offer.kind, offer.basis) == ("close", "deferred")
        assert _refusals(_notices(case, metadata)) == 0

    @pytest.mark.parametrize("rechecks", [None, "ev_0000000000ff"])
    async def test_an_absence_row_not_bound_to_the_problem_leaves_it_deferred(
        self, rechecks
    ):
        """A re-check after the report that names no row, or a row that did
        not show the problem, does not show the problem gone: the deferral
        stands and the close is offered."""
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        if rechecks is not None:
            case.evidence.append(
                _deferral_case()
                .evidence[0]
                .model_copy(
                    update={"evidence_id": rechecks, "summary": "disk usage 40%"}
                )
            )
        _absence_row(case, turn=6, rechecks=rechecks)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        offer = case.offer_record.open
        assert (offer.kind, offer.basis) == ("close", "deferred")
        assert _refusals(_notices(case, metadata)) == 0

    async def test_a_reported_workaround_leaves_a_deferred_fix_deferred(self):
        """(d) The user ran a workaround and the record shows service back;
        the fix itself, documented and no longer pending, is still to be
        applied out of band."""
        case = _deferral_case()
        _diagnostic(case).state = "superseded"
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description="Restart billing-exporter",
                proposed_in_turn=4,
                downgrade_reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
                reported_done_in_turn=5,
            )
        )
        _absence_row(case, turn=6)

        await _apply(case, milestones=MilestoneUpdates(solution_feasible="deferred"))

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert case.offer_record.open.basis == "deferred"

    async def test_a_reported_rejected_fix_leaves_a_new_fix_deferred(self):
        """(e) The fix the close would document is a new pending one, not the
        reported fix."""
        case = _deferral_case()
        case.proposed_actions.clear()
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description=_FIX,
                proposed_in_turn=4,
                state="rejected",
                reported_done_in_turn=5,
            )
        )
        _absence_row(case, turn=6)

        metadata = await _apply(
            case,
            solutions_to_add=_fix_entry("Install the packaged unit drop-in"),
            milestones=MilestoneUpdates(solution_feasible="deferred"),
        )

        (pending,) = [
            a
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.SOLUTION
            and a.state == "pending"
        ]
        assert pending.description == "Install the packaged unit drop-in"
        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert _refusals(_notices(case, metadata)) == 0

    async def test_one_turn_that_registers_the_fix_refuses_the_deferral(self):
        """(i) Opportunism: the turn stamps, identifies the cause and
        registers the re-proposal under the fix's identity, then sends
        deferred. No reported fix stands unregistered, but the registered
        fix is applied and seen working: refused, on the accepted route
        (#3300)."""
        case = _downgraded_case()
        case.current_turn = 6
        _verified_on(case)
        action = _diagnostic(case)
        action.reported_done_in_turn = 6
        _absence_row(case, turn=6)

        metadata = await _apply(
            case,
            root_cause_conclusion=SimpleNamespace(
                root_cause="ExecStart points at a binary the upgrade moved",
                mechanism="systemd cannot exec the configured path (203/EXEC)",
                evidence_ids=["ev_000000000001"],
                likelihood=0.85,
            ),
            solutions_to_add=_fix_entry(),
            milestones=MilestoneUpdates(
                solution_accepted=True,
                accepted_action_ref="new_index_0",
                solution_feasible="deferred",
            ),
        )

        assert any(
            a.action_type == InvestigationActionType.SOLUTION and a.state == "accepted"
            for a in case.proposed_actions
        )
        assert unregistered_reported_changes(case) == []
        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert "was carried out at turn 6" in _notices(case, metadata)

    @_ROUTES
    async def test_an_open_offer_is_not_withdrawn(self, named):
        """(h) The close was offered before the report; the refusal changes
        the flag and no offer."""
        case = _deferral_case()
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        await _apply(case)
        offer = case.offer_record.open
        assert (offer.kind, offer.basis) == ("close", "deferred"), "premise"
        action = _diagnostic(case)

        await _report_on_route(case, action, named)

        assert case.progress.solution_feasible == SolutionFeasible.NOW
        assert case.offer_record.open is offer

    async def test_a_deferral_on_a_revision_hold_is_not_refused(self):
        """(g) A revision hold turn carries deferred. ``solution_feasible`` is
        not cause work, so no bundle stages it (``_STAGED_FIELDS``,
        ``_STAGED_MILESTONE_FIELDS``) and it lands on the hold turn; the
        problem is no longer VERIFIED there, so nothing is refused: no notice,
        and the flag stays deferred."""
        from tests.unit.core.investigation import (
            test_problem_statement_revision_and_false_alarm as revision,
        )

        engine, case = revision._engine(), revision._case(ProblemStatus.VERIFIED)
        case.root_cause_conclusion = _deferral_case().root_cause_conclusion
        case.evidence.append(_deferral_case().evidence[0])
        _verified_on(case)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.DIAGNOSTIC,
                description=_FIX,
                proposed_in_turn=2,
                downgrade_reason=WHY_OPEN_DOWNGRADE_REASON,
                reported_done_in_turn=3,
            )
        )
        case.solutions.append(
            Solution(
                solution_type=SolutionType.CONFIG_CHANGE,
                title="Point the unit at the packaged binary",
                immediate_action=_FIX,
            )
        )
        _absence_row(case, turn=3)
        hold = await revision._apply(
            engine,
            case,
            revision._DSU(
                evidence_to_add=[
                    revision._row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1")
                ],
                verification_updates=revision._revision_update("new_index_0"),
                milestones=MilestoneUpdates(solution_feasible="deferred"),
            ),
        )

        assert case.progress.problem_status == ProblemStatus.REVISION_PENDING
        assert _refusals("\n".join(hold.get("system_notices", []))) == 0
        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED

    @pytest.mark.parametrize(
        ("status", "refused"),
        [
            (ProblemStatus.VERIFIED, True),
            (ProblemStatus.REVISION_PENDING, False),
            (ProblemStatus.INVALIDATED, False),
        ],
    )
    async def test_only_a_verified_problem_has_its_deferral_refused(
        self, status, refused
    ):
        """A false alarm (INVALIDATED) or a revision awaiting re-confirmation
        holds the case: the deferral stands and no notice is recorded. The
        VERIFIED row is the positive control on the same record."""
        case = _deferral_case()
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        _diagnostic(case).reported_done_in_turn = 5
        _absence_row(case, turn=6)
        case.progress.problem_status = status
        metadata = _meta()

        _refuse_deferral_over_applied_fix(case, metadata)

        assert case.progress.solution_feasible == (
            SolutionFeasible.NOW if refused else SolutionFeasible.DEFERRED
        )
        assert _refusals(_notices(case, metadata)) == (1 if refused else 0)

    async def test_a_relapse_after_the_absence_leaves_it_deferred(self):
        """The problem was seen gone at turn 6 and present again at turn 7
        (rows bound to the problem): the fix is not shown working, so the
        deferral stands, the close is offered, and nothing is refused."""
        case = _deferral_case(turn=8)
        _diagnostic(case).reported_done_in_turn = 5
        _absence_row(case, turn=6)
        _presence_row(case, turn=7)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        offer = case.offer_record.open
        assert (offer.kind, offer.basis) == ("close", "deferred")
        assert _refusals(_notices(case, metadata)) == 0

    async def test_a_rejected_fix_of_another_identity_leaves_it_deferred(self):
        """Fix B was proposed and rejected; the reported fix A is shown
        working. The close documents every fix on record, B included, so the
        reported fixes are not all it would document: no refusal."""
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="Install the packaged unit drop-in",
                proposed_in_turn=3,
                state="rejected",
            )
        )
        _absence_row(case, turn=6)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        offer = case.offer_record.open
        assert (offer.kind, offer.basis) == ("close", "deferred")
        assert _refusals(_notices(case, metadata)) == 0

    async def test_a_mitigation_accepted_since_the_report_leaves_it_deferred(self):
        """A mitigation accepted at or after the newest report may be what the
        absence shows, not the reported fix: no refusal."""
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.MITIGATION,
                description="Restart billing-exporter from /usr/bin by hand",
                proposed_in_turn=4,
                state="accepted",
                accepted_in_turn=5,
            )
        )
        _absence_row(case, turn=6)
        case.progress.solution_feasible = SolutionFeasible.DEFERRED
        metadata = _meta()

        _refuse_deferral_over_applied_fix(case, metadata)

        assert case.progress.solution_feasible == SolutionFeasible.DEFERRED
        assert _refusals(_notices(case, metadata)) == 0

    @pytest.mark.parametrize(
        ("state", "refused"), [("superseded", True), ("rejected", False)]
    )
    async def test_a_superseded_fix_of_another_identity_does_not_block(
        self, state, refused
    ):
        """``case_a3dc0fffe4d7``'s shape: the fix first proposed at turn 3 as a
        SOLUTION, withdrawn ``license_lost`` the same turn, then proposed
        again, reworded, at turn 7 and downgraded while the why was open; the
        user reports running it and the problem is seen gone at turn 8. The
        withdrawn wording documents nothing, so the deferral is refused; the
        same wording rejected is a fix the close would document."""
        case = _deferral_case(turn=8)
        _diagnostic(case).reported_done_in_turn = 7
        case.proposed_actions.insert(
            0,
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="Correct the local billing-exporter systemd unit's "
                "ExecStart path to /usr/bin/billing-exporter, reload systemd and "
                "restart the service",
                proposed_in_turn=3,
                state=state,
                **(
                    {"superseded_in_turn": 3, "superseded_reason": "license_lost"}
                    if state == "superseded"
                    else {}
                ),
            ),
        )
        _absence_row(case, turn=8)

        metadata = await _apply(
            case, milestones=MilestoneUpdates(solution_feasible="deferred")
        )

        assert case.progress.solution_feasible == (
            SolutionFeasible.NOW if refused else SolutionFeasible.DEFERRED
        )
        assert _refusals(_notices(case, metadata)) == int(refused)

    @pytest.mark.parametrize("presence", [None, 4, 5])
    async def test_an_earlier_mitigation_explains_the_relief_unless_it_failed(
        self, presence
    ):
        """A mitigation accepted at turn 3, the problem gone at 4, the fix
        reported at 5, gone at 6: the relief may be the mitigation's, so the
        deferral stands. A presence bound to the problem over (3, 5] (turn 4
        or 5) with no relief after it before the report shows it failed: the
        deferral is refused."""
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.MITIGATION,
                description="Run billing-exporter from /usr/bin by hand",
                proposed_in_turn=2,
                state="accepted",
                accepted_in_turn=3,
            )
        )
        _absence_row(case, turn=4)
        if presence is not None:
            _presence_row(case, turn=presence)
        _absence_row(case, turn=6)

        assert _refuse(case) is (presence is not None)

    async def test_a_mitigation_that_holds_over_the_window_explains_the_relief(
        self,
    ):
        """Present at 4, gone at 5 after the mitigation run at 3: it holds
        before the report at 6 (presence over (3, 6], relief over [3, 6)), so
        the relief at 7 may be its: the deferral stands, with no notice."""
        case = _deferral_case(turn=7)
        _diagnostic(case).reported_done_in_turn = 6
        _mitigation(case, accepted=3)
        _presence_row(case, turn=4)
        _absence_row(case, turn=5)
        _absence_row(case, turn=7)

        assert _refuse(case) is False

    @pytest.mark.parametrize(
        ("presence", "absence", "refused"),
        [(3, 6, False), (6, 7, False), (4, 5, True)],
        ids=["at_the_run", "after_the_report", "relief_in_the_report_turn"],
    )
    async def test_presence_is_read_over_the_run_to_the_report_and_relief_before_it(
        self, presence, absence, refused
    ):
        """The run at 3, the fix reported at 5. Presence is read over (3, 5]:
        one in the run's own turn (the data may predate it) or after the
        report is outside, so nothing shows the run failing and the deferral
        stands. Relief is read over [3, 5): a relief seen in the report turn
        belongs to the fix, so present at 4 and gone only at 5 shows the run
        failing, and the deferral is refused."""
        case = _deferral_case(turn=7)
        _diagnostic(case).reported_done_in_turn = 5
        _mitigation(case, accepted=3)
        _presence_row(case, turn=presence)
        _absence_row(case, turn=absence)

        assert _refuse(case) is refused

    async def test_a_workaround_reported_after_the_fix_leaves_it_deferred(self):
        case = _deferral_case(turn=7)
        _diagnostic(case).reported_done_in_turn = 5
        _workaround(case, reported=6)
        _absence_row(case, turn=7)

        assert _refuse(case) is False

    @pytest.mark.parametrize("presence", [None, 4])
    async def test_a_workaround_reported_before_the_fix_counts_unless_it_failed(
        self, presence
    ):
        case = _deferral_case()
        _diagnostic(case).reported_done_in_turn = 5
        _workaround(case, reported=3)
        if presence is not None:
            _presence_row(case, turn=presence)
        _absence_row(case, turn=6)

        assert _refuse(case) is (presence is not None)


class TestTheRefusalNotice:
    """(f) The last sentence is the record's: the re-proposal once a cause is
    identified, else (no cause, or no record) none until it is."""

    _PARAMS = {
        "action_id": "act_000000000001",
        "description": _FIX,
        "turn": 5,
    }

    @pytest.mark.parametrize(
        ("outcome", "named"),
        [
            (SimpleNamespace(cause=SimpleNamespace(identification_leg="chain")), True),
            (SimpleNamespace(cause=SimpleNamespace(identification_leg=None)), False),
            # No record: the cause is not named (``_record_names_a_cause``).
            (None, False),
        ],
    )
    def test_the_route_follows_the_identified_cause(self, outcome, named):
        (text,) = render_notice(NoticeCode.DEFERRAL_REFUSED, self._PARAMS, outcome, [])
        assert f"carrying out act_000000000001 ({_FIX}) at turn 5" in text
        assert "the record shows the problem gone after it" in text
        if named:
            assert "re-propose it, with its description unchanged" in text
            assert "needs no re-proposal" not in text
            (by_name,) = render_notice(
                NoticeCode.DEFERRAL_REFUSED,
                {**self._PARAMS, "by_name": True},
                outcome,
                [],
            )
            assert by_name.endswith(
                "The root cause is established: set solution_accepted with "
                "accepted_action_ref act_000000000001, which registers it as the fix."
            )
        else:
            assert "needs no re-proposal until its root cause is established" in text
            assert "re-propose" not in text
