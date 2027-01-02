"""INV-32: ``solution_proposed`` reflects a LIVE fix offer, never a latch.

The #656 offer-liveness correction (DF-3, the frame latch): the indicator is
engine-DERIVED at the end-of-turn assessment recompute from SOLUTION-typed
``ProposedAction`` liveness (``pending``/``accepted``) plus the forward-only
gate ladder (``solution_accepted``/``solution_verified``). Two supersession
events end a pending offer's liveness:

- **reproposal** — a new SOLUTION offer supersedes every prior pending one
  (the newest proposal IS the offer).
- **license_lost** — the M5 established-cause license
  (``_solution_cause_validated`` → the shared ``_cause_identified`` predicate)
  is re-checked each recompute; a pending offer whose license fell (M6
  demotion, conclusion retraction, MECE hold) is WITHDRAWN, with
  ``system_feedback`` to the LLM.

ACCEPTED offers are historical facts and never withdrawn (their truth surface
is the M6 counterfactual machinery). MITIGATION/DIAGNOSTIC actions never feed
the indicator and are never superseded by these events.

Derivation-level pins (ladder coherence, stale-flag flip-off) live in
``test_surgical_strip_and_cause_state.py::TestSolutionStateDerivation``; the
M5 creation gate in ``test_solution_validation_gate.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from faultmaven.core.investigation.milestone_engine import response_application
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_assessment_state,
)
from faultmaven.core.investigation.milestone_engine.dependencies import EngineDeps
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.response_application import (
    ResponseApplier,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _supersede_pending_solution_offers,
    _withdraw_unlicensed_solution_offers,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    build_investigation_context,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    _get_diagnosis_focus_emphasis,
)
from faultmaven.core.investigation.schemas import MilestoneUpdates, SolutionToAdd
from faultmaven.core.investigation.terminal_transitions import (
    derive_solution_surface,
)
from faultmaven.modules.case.contracts import ProblemStatus
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.conclusion import (
    ConfidenceLevel,
    RootCauseConclusion,
    WorkingConclusion,
)
from faultmaven.modules.case.domain.models.evidence import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
)
from faultmaven.modules.case.domain.models.hypothesis import (
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.progress import (
    CauseState,
    MitigationRecord,
    SolutionState,
)
from faultmaven.modules.case.domain.models.solution import (
    InvestigationActionType,
    ProposedAction,
    SolutionType,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.bound_rows import mitigated
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.prompt_state_reads import zone_emphasis

_FILE_ID = "file_0123456789ab"

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures (mirror test_solution_validation_gate.py — same call site)
# ---------------------------------------------------------------------------


def _make_case(*, established: bool = True) -> Case:
    """INVESTIGATING case; ``established=True`` gives it the anchored-RCC
    established-cause license (survives the empty-graph chain recompute,
    unlike a flat cause_state=IDENTIFIED)."""
    case = investigating_case(
        user_id="u1",
        enterprise_id="o1",
        description="pods crashing",
        statement="pods crashing",
        current_turn=5,
    )
    if established:
        case.progress.problem_status = ProblemStatus.VERIFIED
        case.evidence.append(
            Evidence(
                evidence_id="ev_000000000001",
                summary="observed failure",
                content_ref="x.log",
                category=EvidenceCategory.SYMPTOM_EVIDENCE,
                source_type=EvidenceSourceType.LOGS,
                source_file_id=_FILE_ID,
                collected_at=datetime.now(UTC),
                collected_by="user",
                primary_purpose="symptom",
                collected_at_turn=1,
            )
        )
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="the connection pool is exhausted",
            mechanism="all pool slots are held by stuck queries",
            likelihood=0.8,
            confidence_level=ConfidenceLevel.from_score(0.8),
        )
    return case


@pytest.fixture(autouse=True)
def _stub_chain_emission(monkeypatch):
    """Both functions moved out of the engine into module scope (#1707); the
    caller (``ResponseApplier._apply_investigation_updates``) reads them from
    its OWN module namespace, which is therefore the one binding a stub must
    patch."""
    monkeypatch.setattr(
        response_application, "_apply_chain_emission", lambda *a, **k: None
    )
    monkeypatch.setattr(
        response_application, "_nudge_ambiguous_orphan_chains", lambda *a, **k: None
    )


def _make_engine() -> MilestoneEngine:
    eng = MilestoneEngine.__new__(MilestoneEngine)
    eng.deps = EngineDeps()
    # Attributes __init__ always sets and the engine reads directly (#1722).
    eng.deps.llm_provider = None
    eng.deps.team_service = None
    eng.deps.share_repository = None
    eng.deps.conversion_service = None
    eng.responses = ResponseApplier(
        deps=eng.deps,
    )
    return eng


def _meta() -> dict:
    return {
        "milestones_completed": [],
        "evidence_added": [],
        "evidence_slots": [],
        "hypotheses_generated": [],
        "hypotheses_validated": [],
        "solutions_proposed": [],
        "evidence_needs_updated": [],
        "progress_made": False,
        "status_transitioned": False,
    }


class _Updates:
    def __init__(self, **set_fields):
        self.__dict__.update(set_fields)

    def __getattr__(self, name):
        return None


def _solution_updates(description: str = "Apply the permanent fix") -> _Updates:
    return _Updates(
        solutions_to_add=[
            SolutionToAdd(
                description=description,
                solution_type=SolutionType.CODE_FIX,
                estimated_impact="resolves the failure",
                risks="low",
                commands=["kubectl apply -f fix.yaml"],
            )
        ]
    )


def _workaround_updates() -> _Updates:
    return _Updates(
        solutions_to_add=[
            SolutionToAdd(
                description="Restart the pods to relieve pressure",
                solution_type=SolutionType.WORKAROUND,
                estimated_impact="temporary relief",
                risks="low",
                commands=["kubectl rollout restart deploy/app"],
            )
        ]
    )


def _pending_solutions(case: Case) -> list[ProposedAction]:
    return [
        a
        for a in case.proposed_actions
        if a.action_type == InvestigationActionType.SOLUTION and a.state == "pending"
    ]


# ---------------------------------------------------------------------------
# Derivation through the real apply pipeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDerivationThroughApply:
    async def test_offer_creation_derives_true_same_turn(self):
        case = _make_case()
        await _make_engine().responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        assert len(_pending_solutions(case)) == 1
        assert case.progress.solution_proposed is True
        assert case.progress.solution_state == SolutionState.SELECTED

    async def test_reproposal_supersedes_prior_pending_offer(self):
        case = _make_case()
        eng = _make_engine()
        await eng.responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        case.current_turn = 6
        await eng.responses._apply_investigation_updates(
            case, _solution_updates("Apply the corrected fix"), _meta()
        )

        pending = _pending_solutions(case)
        assert len(pending) == 1
        assert pending[0].description == "Apply the corrected fix"
        old = [a for a in case.proposed_actions if a.state == "superseded"]
        assert len(old) == 1
        assert old[0].superseded_reason == "reproposal"
        assert old[0].superseded_in_turn == 6
        assert case.progress.solution_proposed is True

    async def test_two_offers_same_turn_leave_exactly_one_pending(self):
        case = _make_case()
        updates = _Updates(
            solutions_to_add=[
                _solution_updates("fix A").solutions_to_add[0],
                _solution_updates("fix B").solutions_to_add[0],
            ]
        )
        await _make_engine().responses._apply_investigation_updates(
            case, updates, _meta()
        )
        pending = _pending_solutions(case)
        assert len(pending) == 1
        assert pending[0].description == "fix B"

    async def test_mitigation_never_feeds_solution_proposed(self):
        case = _make_case()  # symptom evidence present → no 3D downgrade
        await _make_engine().responses._apply_investigation_updates(
            case, _workaround_updates(), _meta()
        )
        assert any(
            a.action_type == InvestigationActionType.MITIGATION and a.state == "pending"
            for a in case.proposed_actions
        )
        assert case.progress.solution_proposed is False
        assert case.progress.solution_state == SolutionState.UNKNOWN


# ---------------------------------------------------------------------------
# License re-check (withdrawal) at the recompute
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLicenseLostWithdrawal:
    async def _case_with_offer(self) -> Case:
        case = _make_case()
        await _make_engine().responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        assert case.progress.solution_proposed is True
        return case

    async def test_license_loss_withdraws_pending_offer(self):
        case = await self._case_with_offer()
        # The established-cause license falls: conclusion retracted (as the
        # M6/retraction machinery does); the empty graph re-derives
        # cause_state below IDENTIFIED on the next recompute.
        case.root_cause_conclusion = None
        case.current_turn = 7
        metadata: dict = {}
        _recompute_assessment_state(case, metadata=metadata)

        assert _pending_solutions(case) == []
        withdrawn = [a for a in case.proposed_actions if a.state == "superseded"]
        assert len(withdrawn) == 1
        assert withdrawn[0].superseded_reason == "license_lost"
        assert withdrawn[0].superseded_in_turn == 7
        assert case.progress.solution_proposed is False
        assert case.progress.solution_state == SolutionState.UNKNOWN
        assert "withdrawn" in "\n".join(narrated(case, metadata))

    async def test_withdrawal_logs_warning_event(self, caplog):
        import logging

        case = await self._case_with_offer()
        case.root_cause_conclusion = None
        with caplog.at_level(
            logging.WARNING,
            logger="faultmaven.core.investigation.milestone_engine",
        ):
            _recompute_assessment_state(case, metadata={})
        events = [
            r
            for r in caplog.records
            if getattr(r, "event", None) == "solution_offer_withdrawn"
        ]
        assert len(events) == 1

    async def test_counter_labeled_by_reason(self):
        case = await self._case_with_offer()
        case.root_cause_conclusion = None
        with patch(
            "faultmaven.core.investigation.milestone_engine.stage_gates."
            "solution_offer_superseded_total"
        ) as counter:
            _recompute_assessment_state(case, metadata={})
        counter.labels.assert_called_once_with(reason="license_lost")
        assert counter.labels.return_value.inc.call_count == 1

    async def test_standing_license_keeps_offer_and_flag(self):
        # RCC + verified symptom stand → the offer survives every recompute.
        case = await self._case_with_offer()
        metadata: dict = {}
        _recompute_assessment_state(case, metadata=metadata)
        assert len(_pending_solutions(case)) == 1
        assert case.progress.solution_proposed is True
        assert not metadata.get("system_notices")

    async def test_accepted_offer_is_never_withdrawn(self):
        # An executed fix is a historical fact — license loss cannot unmake
        # it; its truth surface is the M6 machinery, not offer liveness.
        case = await self._case_with_offer()
        offer = _pending_solutions(case)[0]
        offer.state = "accepted"
        case.root_cause_conclusion = None
        _recompute_assessment_state(case, metadata={})
        assert offer.state == "accepted"
        assert case.progress.solution_proposed is True

    async def test_pending_mitigation_survives_license_loss(self):
        case = _make_case()
        eng = _make_engine()
        await eng.responses._apply_investigation_updates(
            case, _workaround_updates(), _meta()
        )
        await eng.responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        case.root_cause_conclusion = None
        _recompute_assessment_state(case, metadata={})
        # SOLUTION offer withdrawn; the mitigation offer is untouched (not
        # licensed by an established cause).
        assert _pending_solutions(case) == []
        assert any(
            a.action_type == InvestigationActionType.MITIGATION and a.state == "pending"
            for a in case.proposed_actions
        )

    async def test_noop_without_pending_offers(self):
        case = _make_case(established=False)
        case.progress.problem_status = ProblemStatus.UNVERIFIED
        metadata: dict = {}
        assert _withdraw_unlicensed_solution_offers(case, metadata) == 0
        assert metadata == {}


# ---------------------------------------------------------------------------
# Helper-level pins
# ---------------------------------------------------------------------------


class TestHelpers:
    def _offer(self, *, action_type=InvestigationActionType.SOLUTION, state="pending"):
        return ProposedAction(
            case_id="case_x",
            action_type=action_type,
            description="fix it",
            proposed_in_turn=2,
            state=state,
        )

    def test_liveness_reads_pending_and_accepted_solutions_only(self):
        # derive_solution_surface is THE one liveness spelling (shared by the
        # recompute, the resolution finalizer, and the CLOSED executor).
        case = _make_case(established=False)

        def _derived(case):
            derive_solution_surface(case)
            return case.progress.solution_proposed

        assert _derived(case) is False
        case.proposed_actions.append(
            self._offer(action_type=InvestigationActionType.DIAGNOSTIC)
        )
        case.proposed_actions.append(
            self._offer(action_type=InvestigationActionType.MITIGATION)
        )
        assert _derived(case) is False
        case.proposed_actions.append(self._offer(state="superseded"))
        case.proposed_actions.append(self._offer(state="rejected"))
        assert _derived(case) is False
        assert case.progress.solution_state == SolutionState.UNKNOWN
        case.proposed_actions.append(self._offer(state="accepted"))
        assert _derived(case) is True
        assert case.progress.solution_state == SolutionState.SELECTED

    def test_supersede_touches_only_pending_solutions(self):
        case = _make_case(established=False)
        pending = self._offer()
        accepted = self._offer(state="accepted")
        diag = self._offer(action_type=InvestigationActionType.DIAGNOSTIC)
        case.proposed_actions.extend([pending, accepted, diag])
        with patch(
            "faultmaven.core.investigation.milestone_engine.stage_gates."
            "solution_offer_superseded_total"
        ) as counter:
            count, newest_turn = _supersede_pending_solution_offers(
                case, reason="reproposal"
            )
        assert count == 1
        assert newest_turn == pending.proposed_in_turn
        assert pending.state == "superseded"
        assert pending.superseded_reason == "reproposal"
        assert pending.superseded_in_turn == case.current_turn
        assert accepted.state == "accepted"
        assert diag.state == "pending"
        counter.labels.assert_called_once_with(reason="reproposal")


# ---------------------------------------------------------------------------
# The frame conjunction (#656: Zone-3-pending must not outlive the offer)
# ---------------------------------------------------------------------------


class TestZoneFrameFollowsDerivation:
    def test_withdrawn_offer_exits_awaiting_execution_frame(self):
        # The #656 latch shape: solution_proposed=True froze the DIAGNOSIS
        # frame at "awaiting execution". Derived OFF, the frame re-opens.
        case = _make_case(established=False)
        p = case.progress
        p.problem_status = ProblemStatus.VERIFIED
        p.cause_state = CauseState.CANDIDATES
        p.solution_proposed = False
        emphasis = zone_emphasis(case)
        assert "Root cause analysis" in emphasis
        assert "awaiting execution" not in emphasis

    def test_live_offer_with_identified_cause_still_holds_frame(self):
        # While the license stands and the offer is live, the pending frame
        # is correct (its yields under contradiction are the zone-exit
        # follow-up tracked on #656, not this change).
        case = _make_case(established=False)
        p = case.progress
        p.problem_status = ProblemStatus.VERIFIED
        p.cause_state = CauseState.IDENTIFIED
        p.solution_proposed = True
        assert "awaiting execution" in zone_emphasis(case)


# ---------------------------------------------------------------------------
# Same-turn create-then-withdraw (M5 reads prior truth; recompute reads fresh)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSameTurnCreateThenWithdraw:
    async def test_offer_admitted_on_stale_license_is_withdrawn_same_turn(self):
        # M5 admits on the PRIOR turn's cause_state (flat IDENTIFIED, no
        # graph); the end-of-turn recompute re-derives cause_state from the
        # empty graph and the license re-check withdraws the offer in the
        # SAME turn — the engine never ends a turn presenting a fix for a
        # cause it no longer asserts.
        case = _make_case(established=False)
        case.progress.cause_state = CauseState.IDENTIFIED
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _solution_updates(), metadata
        )
        assert _pending_solutions(case) == []
        withdrawn = [a for a in case.proposed_actions if a.state == "superseded"]
        assert len(withdrawn) == 1
        assert withdrawn[0].superseded_reason == "license_lost"
        assert case.progress.solution_proposed is False
        assert "withdrawn" in "\n".join(narrated(case, metadata))


# ---------------------------------------------------------------------------
# Working-conclusion-proxy license leg (incl. the MECE-contest gate)
# ---------------------------------------------------------------------------


class TestWorkingConclusionLicense:
    def _case_with_pending_offer(self) -> Case:
        case = _make_case(established=False)
        case.progress.problem_status = ProblemStatus.VERIFIED
        # The hypothesis the 0.65 conclusion is built from: the recompute
        # rebuilds the working conclusion from the hypotheses before its
        # license re-check, so a conclusion with nothing behind it would not
        # survive to be tested.
        hypothesis = Hypothesis(
            statement="the pool is exhausted",
            category=HypothesisCategory.DATABASE,
            state=HypothesisState.ACTIVE,
            generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
            rationale="observed stuck queries holding all slots",
            likelihood=0.65,
            generated_at_turn=4,
        )
        case.hypotheses[hypothesis.hypothesis_id] = hypothesis
        case.working_conclusion = WorkingConclusion(
            statement="the pool is exhausted",
            reasoning="observed stuck queries holding all slots",
            likelihood=0.65,
        )
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="raise the pool ceiling",
                proposed_in_turn=4,
            )
        )
        return case

    def test_wc_proxy_license_keeps_offer(self):
        case = self._case_with_pending_offer()
        _recompute_assessment_state(case, metadata={})
        assert len(_pending_solutions(case)) == 1
        assert case.progress.solution_proposed is True

    def test_mece_contest_gates_wc_proxy_and_withdraws(self):
        # Under a STANDING §7.1.2 contest the working-conclusion proxy stops
        # counting as a known cause (INV-31), so a license resting solely on
        # it falls and the pending offer is withdrawn. Exercised at the
        # withdrawal helper: the full recompute re-derives the contest flag
        # from the graph, and a real contest needs >=2 validated DISTINCT
        # roots — that composition is pinned in test_mece_arbitration.py;
        # here we pin that the withdrawal honors the flag's license gate.
        case = self._case_with_pending_offer()
        case.progress.cause_identification_contested = True
        count = _withdraw_unlicensed_solution_offers(case, metadata={})
        assert count == 1
        assert _pending_solutions(case) == []
        withdrawn = [a for a in case.proposed_actions if a.state == "superseded"]
        assert withdrawn and withdrawn[0].superseded_reason == "license_lost"

    def test_mece_contest_gates_llm_rcc_license_and_withdraws(self):
        # INV-34 leak closure: a license resting on an LLM-authored
        # RootCauseConclusion ALSO falls under a §7.1.2 contest — the LLM
        # asserting one contested cause is read-suppressed in _cause_identified,
        # so _solution_cause_validated is False and the pending offer is
        # withdrawn (previously the LLM conclusion kept the license through the
        # hold — the trust-boundary leak INV-32/INV-33 flagged).
        case = _make_case(established=True)  # LLM RCC, not a working conclusion
        assert case.root_cause_conclusion.determined_by == "agent"
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="raise the pool ceiling",
                proposed_in_turn=4,
            )
        )
        case.progress.cause_identification_contested = True
        assert _withdraw_unlicensed_solution_offers(case, metadata={}) == 1
        assert _pending_solutions(case) == []

    def test_withdrawal_notice_is_prepended(self):
        # The turn record truncates feedback head-first; the notice must
        # survive a turn whose earlier accumulators already wrote feedback.
        case = self._case_with_pending_offer()
        case.progress.cause_identification_contested = True
        metadata = {"system_notices": ["EARLIER ACCUMULATED FEEDBACK"]}
        assert _withdraw_unlicensed_solution_offers(case, metadata=metadata) == 1
        fb = "\n".join(narrated(case, metadata))
        assert fb.startswith("SYSTEM: Your pending SOLUTION proposal was withdrawn")
        assert "EARLIER ACCUMULATED FEEDBACK" in fb


# ---------------------------------------------------------------------------
# <pending_action> context block follows liveness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPendingActionContextBlock:
    async def test_withdrawn_offer_leaves_pending_action_block(self):
        case = _make_case()
        await _make_engine().responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        ctx = build_investigation_context(case, "status?")
        assert "<pending_action>" in "\n".join(str(v) for v in ctx.values())

        case.root_cause_conclusion = None
        _recompute_assessment_state(case, metadata={})
        ctx_after = build_investigation_context(case, "status?")
        assert "<pending_action>" not in "\n".join(str(v) for v in ctx_after.values())


# ---------------------------------------------------------------------------
# Reproposal never touches mitigation offers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestReproposalSparesMitigation:
    async def test_new_solution_supersedes_solution_but_not_mitigation(self):
        case = _make_case()
        eng = _make_engine()
        await eng.responses._apply_investigation_updates(
            case, _workaround_updates(), _meta()
        )
        await eng.responses._apply_investigation_updates(
            case, _solution_updates(), _meta()
        )
        await eng.responses._apply_investigation_updates(
            case, _solution_updates("Apply the corrected fix"), _meta()
        )
        assert len(_pending_solutions(case)) == 1
        assert any(
            a.action_type == InvestigationActionType.MITIGATION and a.state == "pending"
            for a in case.proposed_actions
        )
        superseded = [a for a in case.proposed_actions if a.state == "superseded"]
        assert len(superseded) == 1
        assert superseded[0].action_type == InvestigationActionType.SOLUTION


# ---------------------------------------------------------------------------
# Type-matched stage-gate guards (INV-32 companion hardening)
# ---------------------------------------------------------------------------


def _milestone_updates(**kwargs) -> _Updates:
    return _Updates(milestones=MilestoneUpdates(**kwargs))


def _inject_action(case: Case, action_type, *, turn: int = 3) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        action_type=action_type,
        description=f"{action_type.value} action",
        proposed_in_turn=turn,
    )
    case.proposed_actions.append(action)
    return action


@pytest.mark.asyncio
class TestTypeMatchedStageGates:
    async def test_solution_accepted_rejected_without_pending_solution(self):
        # A lone pending DIAGNOSTIC (e.g. an M5-downgraded proposal) must not
        # satisfy solution_accepted — the old any-type guard let it through
        # and the derivation would have manufactured a permanent ladder latch.
        case = _make_case()
        diag = _inject_action(case, InvestigationActionType.DIAGNOSTIC)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(solution_accepted=True), metadata
        )
        assert case.progress.solution_accepted is False
        assert diag.state == "pending"
        assert "solution_accepted" not in metadata["milestones_completed"]
        assert "was not registered" in "\n".join(metadata.get("system_notices") or [])

    async def test_solution_accepted_targets_the_solution_not_newest_pending(self):
        case = _make_case()
        sol = _inject_action(case, InvestigationActionType.SOLUTION, turn=3)
        diag = _inject_action(case, InvestigationActionType.DIAGNOSTIC, turn=4)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(solution_accepted=True), metadata
        )
        assert case.progress.solution_accepted is True
        assert sol.state == "accepted"
        assert diag.state == "pending"
        assert case.action_attempts[-1].action_id == sol.action_id
        assert case.progress.solution_proposed is True

    async def test_mitigation_accepted_rejected_without_pending_mitigation(self):
        case = _make_case()
        sol = _inject_action(case, InvestigationActionType.SOLUTION)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(mitigation_accepted=True), metadata
        )
        assert case.progress.mitigation is None
        assert sol.state == "pending"
        assert "was not registered" in "\n".join(metadata.get("system_notices") or [])

    async def test_mitigation_verified_needs_no_pending_action(self):
        # Accept-then-verify-later: the mitigation action left pending at the
        # accept step; the verify signal keys on the accepted record, not on
        # a pending action (the old any-type guard rejected this flow when no
        # unrelated pending action happened to exist). The verdict is derived
        # from a problem-bound re-check after the attempt (#2100).
        case = _make_case()
        case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
        mitigated(case, attempt=3, relief=5)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(mitigation_verified=True), metadata
        )
        assert case.progress.mitigation.verified is True
        assert "mitigation_verified" in metadata["milestones_completed"]


# ---------------------------------------------------------------------------
# Persistence mechanism pin (the repos' exact blob seam)
# ---------------------------------------------------------------------------


class TestSupersededStampsSerialization:
    def test_model_json_round_trip_preserves_stamps(self):
        # Both repositories persist proposed_actions via
        # model_dump(mode="json") and rebuild via ProposedAction(**a) — pin
        # that seam for the new stamps (full-DB round-trip lives in
        # tests/integration/test_case_repository_integration.py).
        import json

        action = ProposedAction(
            case_id="case_x",
            action_type=InvestigationActionType.SOLUTION,
            description="fix it",
            proposed_in_turn=2,
            state="superseded",
            superseded_in_turn=5,
            superseded_reason="license_lost",
        )
        rebuilt = ProposedAction(
            **json.loads(json.dumps(action.model_dump(mode="json")))
        )
        assert rebuilt.state == "superseded"
        assert rebuilt.superseded_in_turn == 5
        assert rebuilt.superseded_reason == "license_lost"


# ---------------------------------------------------------------------------
# Terminal coherence: the finalizer mirrors solution_state to the ladder
# ---------------------------------------------------------------------------


class TestTerminalSolutionStateMirror:
    def test_finalizer_mirrors_selected_when_ladder_stamped(self):
        # Both resolve surfaces stamp the ladder BEFORE the finalizer and no
        # recompute runs on a terminal case — the blob must not read
        # solution_proposed=True x solution_state=unknown (observed live in
        # the #656 offer-liveness sim gate).
        from faultmaven.core.investigation.terminal_transitions import (
            finalize_resolution_truth_surface,
        )

        case = _make_case(established=False)
        case.progress.solution_proposed = True
        case.progress.solution_accepted = True
        case.progress.solution_verified = True
        assert case.progress.solution_state == SolutionState.UNKNOWN
        finalize_resolution_truth_surface(case)
        assert case.progress.solution_state == SolutionState.SELECTED


# ---------------------------------------------------------------------------
# Stage-gate signals run AFTER the solutions step (same-turn bundles register)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSameTurnGateBundles:
    async def test_same_turn_solution_and_accept_registers(self):
        # One response may carry SolutionToAdd + solution_accepted; the
        # guard must see the action created this turn.
        case = _make_case()
        updates = _Updates(
            solutions_to_add=_solution_updates().solutions_to_add,
            milestones=MilestoneUpdates(solution_accepted=True),
        )
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, updates, metadata
        )

        assert case.progress.solution_accepted is True
        assert "solution_accepted" in metadata["milestones_completed"]
        sol_actions = [
            a
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.SOLUTION
        ]
        assert len(sol_actions) == 1
        assert sol_actions[0].state == "accepted"
        assert case.action_attempts[-1].action_id == sol_actions[0].action_id
        assert "was not registered" not in "\n".join(narrated(case, metadata))
        assert case.progress.solution_proposed is True

    async def test_same_turn_workaround_and_mitigation_accept_registers(self):
        # Mitigation analog: retro same-turn workaround registration (the
        # user already executed it; the LLM formalizes both in one turn).
        case = _make_case()  # symptom evidence present → no 3D downgrade
        updates = _Updates(
            solutions_to_add=_workaround_updates().solutions_to_add,
            milestones=MilestoneUpdates(mitigation_accepted=True),
        )
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, updates, metadata
        )

        assert case.progress.mitigation is not None
        assert case.progress.mitigation.accepted is True
        assert "mitigation_accepted" in metadata["milestones_completed"]
        mit_actions = [
            a
            for a in case.proposed_actions
            if a.action_type == InvestigationActionType.MITIGATION
        ]
        assert mit_actions and mit_actions[0].state == "accepted"


# ---------------------------------------------------------------------------
# Idempotency first: re-emitted registered signals are absorbed silently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestIdempotentReemission:
    async def test_registered_solution_accepted_reemission_is_silent(self):
        case = _make_case()
        eng = _make_engine()
        # Turn N: register through the real pipeline.
        await eng.responses._apply_investigation_updates(
            case,
            _Updates(
                solutions_to_add=_solution_updates().solutions_to_add,
                milestones=MilestoneUpdates(solution_accepted=True),
            ),
            _meta(),
        )
        assert case.progress.solution_accepted is True
        # Turn N+1: the LLM re-asserts the standing boolean (no pending
        # SOLUTION remains). Must absorb silently — the old order injected
        # a false "was not registered ... re-propose" instruction.
        metadata = _meta()
        await eng.responses._apply_investigation_updates(
            case,
            _Updates(milestones=MilestoneUpdates(solution_accepted=True)),
            metadata,
        )
        assert not metadata.get("system_notices")
        assert case.progress.solution_accepted is True
        assert "solution_accepted" not in metadata["milestones_completed"]


# ---------------------------------------------------------------------------
# Coherent mitigation rejection: same-turn verify suppressed, one notice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestMitigationRejectionCoherence:
    async def test_rejected_accept_suppresses_same_turn_verify(self):
        # Both signals, no pending MITIGATION, no record: ONE notice covers
        # both; the ordering guard's contradictory "set BOTH in the same
        # response" advice must NOT fire; no stale record gets verified.
        case = _make_case()
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case,
            _milestone_updates(mitigation_accepted=True, mitigation_verified=True),
            metadata,
        )
        fb = "\n".join(metadata.get("system_notices") or [])
        assert "'mitigation_accepted' was not registered" in fb
        assert "The same applies to 'mitigation_verified'" in fb
        assert "MILESTONE ORDER ERROR" not in fb
        assert case.progress.mitigation is None

    async def test_second_workaround_reentry_gets_feedback(self):
        # Single-mitigation model (INV-24): a pending second workaround's
        # accept cannot re-enter the ladder — the drop must not be silent
        # (the rendered MILESTONE_TO_SET affordance is dead for it).
        case = _make_case()
        case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
        second = _inject_action(case, InvestigationActionType.MITIGATION, turn=6)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(mitigation_accepted=True), metadata
        )
        notices = "\n".join(metadata.get("system_notices") or [])
        assert "was not re-registered" in notices
        assert "INV-" not in notices  # the model has no list of our invariants
        assert second.state == "pending"
        assert "mitigation_accepted" not in metadata["milestones_completed"]

    async def test_bare_mitigation_accept_reemission_is_silent(self):
        # Re-emission with nothing pending is the idempotent case — silent.
        case = _make_case()
        case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
        metadata = _meta()
        await _make_engine().responses._apply_investigation_updates(
            case, _milestone_updates(mitigation_accepted=True), metadata
        )
        assert not metadata.get("system_notices")


# ---------------------------------------------------------------------------
# CLOSED-family terminal coherence (shared derive, no forced ladder)
# ---------------------------------------------------------------------------


class TestClosedFamilySolutionSurface:
    def test_closed_executor_derives_fresh_pair(self):
        from faultmaven.core.investigation.terminal_transitions import (
            _execute_closed_transition,
        )

        # Withdrawn offer + stale persisted True: the close must freeze the
        # DERIVED truth, not the stale flag (old code latched SELECTED via
        # monotone case.solutions).
        case = _make_case(established=False)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="withdrawn fix",
                proposed_in_turn=3,
                state="superseded",
                superseded_reason="license_lost",
            )
        )
        case.progress.solution_proposed = True  # stale
        _execute_closed_transition(case, "u1", "closed_insufficient_evidence")
        assert case.state == CaseState.CLOSED
        assert case.progress.solution_proposed is False
        assert case.progress.solution_state == SolutionState.UNKNOWN

    def test_closed_with_standing_pending_offer_reads_selected(self):
        from faultmaven.core.investigation.terminal_transitions import (
            _execute_closed_transition,
        )

        case = _make_case(established=False)
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=InvestigationActionType.SOLUTION,
                description="documented, unexecuted fix",
                proposed_in_turn=3,
            )
        )
        _execute_closed_transition(case, "u1", "closed_insufficient_evidence")
        assert case.progress.solution_proposed is True
        assert case.progress.solution_state == SolutionState.SELECTED
