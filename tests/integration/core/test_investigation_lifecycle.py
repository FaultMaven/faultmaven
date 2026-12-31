"""Integration tests for MilestoneEngine investigation lifecycle (Gap #13).

Tests the complete investigation lifecycle through MilestoneEngine with
InMemoryCaseRepository and mocked LLM responses, validating:
- Multi-turn INQUIRY → INVESTIGATING → RESOLVED lifecycle
- Concurrent process_turn locking
- Evidence accumulation across turns
- State transitions recorded in ``case_actions``, committed with their turn
- Explicit state transitions via intent_type
- Terminal transitions via User-Agent Handshake

These are integration tests because they exercise the full MilestoneEngine
processing pipeline (prompt generation, response processing, state transitions,
progress tracking) with a real repository, only mocking the external LLM.
"""

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.turn_commit import commit_turn_plan
from faultmaven.core.investigation.schemas import (
    EvidenceToAdd,
    EvidenceTrail,
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Treatment,
    MilestoneUpdates,
    PreliminaryUrgency,
    ProblemConfirmation,
    ProposedTransition,
    TurnOutcome,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputMode,
    StructuredOutputStrategy,
)
from faultmaven.modules.case.contracts import (
    CaseState,
    CauseState,
    EvidenceCategory,
    EvidenceSourceType,
    ProblemStatus,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.evidence import UploadedFile
from faultmaven.modules.case.domain.models.problem import (
    InquiryData,
    ProblemVerification,
)

# The file the mocked LLM responses cite as ``source_file_id``; the case must
# carry the matching upload (as in a real flow) or the engine refuses the row
# as naming no file of the case (the source_file_id FK guard, #1930).
_CITED_UPLOAD_ID = "file_aabb12345678"


def _cited_upload() -> UploadedFile:
    return UploadedFile(
        file_id=_CITED_UPLOAD_ID,
        filename="metrics.txt",
        size_bytes=128,
        uploaded_at_turn=1,
    )


from faultmaven.modules.case.infrastructure.case_repository import (
    InMemoryCaseRepository,
)
from tests.unit.core.investigation.bound_rows import ensure_subjects

# ============================================================
# Helpers
# ============================================================


def _make_inquiry_case(**overrides) -> Case:
    """Create a Case in INQUIRY state with sensible defaults."""
    defaults = {
        "user_id": "test-user-123",
        "enterprise_id": "test-org-456",
        "title": "API latency spike in production",
        "description": "",
        "state": CaseState.INQUIRY,
        "current_turn": 0,
        "uploaded_files": [_cited_upload()],
    }
    defaults.update(overrides)
    return Case(**defaults)


def _make_investigating_case(**overrides) -> Case:
    """Create a Case in INVESTIGATING state with required fields.

    Pydantic validates INVESTIGATING requires a confirmed problem statement
    and investigation commitment at construction time, so we pass a
    pre-configured InquiryData in the constructor. The unified opportunistic
    flow has no path-selection gate — Gate 1 (problem confirmation) is the
    only prerequisite for INVESTIGATING.
    """
    description = overrides.pop(
        "description",
        "API experiencing latency spikes in production with p99 > 5s",
    )
    defaults = {
        "user_id": "test-user-123",
        "enterprise_id": "test-org-456",
        "title": "API latency spike in production",
        "description": description,
        "state": CaseState.INVESTIGATING,
        "current_turn": 3,
        "inquiry": InquiryData(
            problem_statement_confirmed=True,
            problem_statement_confirmed_at=datetime.now(UTC),
            proposed_problem_statement=description,
        ),
        "problem_verification": ProblemVerification(
            symptom_statement=description,
            severity="LOW",
        ),
        "uploaded_files": [_cited_upload()],
    }
    defaults.update(overrides)
    return Case(**defaults)


def _mock_llm_provider():
    """Create an AsyncMock LLM provider with structured output support."""
    provider = AsyncMock()
    provider.provider_name = "mock"
    provider.config = MagicMock()
    provider.config.default_model = "mock-model"
    # supports_tool_calling is a sync method on real providers — must be
    # MagicMock, not the implicit AsyncMock attribute, or milestone_engine's
    # bool(supports(model)) creates an unawaited coroutine (RuntimeWarning).
    provider.supports_tool_calling = MagicMock(return_value=True)
    # get_structured_output_strategy is a sync method, not async
    provider.get_structured_output_strategy = MagicMock(
        return_value=StructuredOutputStrategy(
            capability=StructuredOutputCapability.BEST_EFFORT,
            mode=StructuredOutputMode.JSON_OBJECT,
            include_schema_in_prompt=True,
            response_format={"type": "json_object"},
            extra_config={},
        )
    )
    return provider


# --- LLM Response Factories ---


def _inquiry_response_low_urgency() -> InquiryResponse:
    """Inquiry response with LOW urgency (no auto-confirm, stays in INQUIRY)."""
    return InquiryResponse(
        agent_response=(
            "I understand you're experiencing API latency spikes in production. "
            "Can you share the relevant logs so I can take a closer look?"
        ),
        state_updates=InquiryResponse.InquiryStateUpdate(
            problem_confirmation=ProblemConfirmation(
                problem_type="slowness",
                severity_guess="medium",
            ),
            proposed_problem_statement="API experiencing latency spikes in production with p99 response times exceeding 5 seconds",
            preliminary_urgency=PreliminaryUrgency(
                level="LOW",
                is_ongoing=False,
                impact_assessment="Intermittent issue, investigating root cause",
            ),
        ),
    )


def _inquiry_response_high_urgency() -> InquiryResponse:
    """Inquiry response with HIGH urgency + ongoing — presents problem, waits for confirmation."""
    return InquiryResponse(
        agent_response=(
            "This is an urgent production issue. Let me confirm my understanding: "
            "API is experiencing critical latency spikes in production. Is this accurate?"
        ),
        state_updates=InquiryResponse.InquiryStateUpdate(
            problem_confirmation=ProblemConfirmation(
                problem_type="slowness",
                severity_guess="high",
            ),
            proposed_problem_statement="API experiencing critical latency spikes in production with p99 > 5s affecting all users",
            preliminary_urgency=PreliminaryUrgency(
                level="HIGH",
                is_ongoing=True,
                is_incident_report=True,
                impact_assessment="All production traffic affected with degraded user experience",
            ),
        ),
    )


def _inquiry_response_user_confirms() -> InquiryResponse:
    """Inquiry response where user confirmed the problem statement (Gate 1).

    Gate 1 (problem confirmation) fires the INQUIRY → INVESTIGATING
    transition. The unified opportunistic flow then proceeds without any
    path-selection step.
    """
    return InquiryResponse(
        agent_response=("Confirmed. Starting investigation."),
        state_updates=InquiryResponse.InquiryStateUpdate(
            user_confirmed_investigation=True,
        ),
    )


def _click_the_yes_card(proposing_turn: dict) -> dict:
    """``intent_data`` for a click on the Yes card the proposing turn served.

    Forwarded from the card, as clients do: it names the offer it presents
    (#1812), and the engine executes a click only when that offer stands.
    """
    yes = next(
        f
        for f in proposing_turn["suggested_follow_ups"]
        if (f.get("intent") or {}).get("confirmation_value") is True
    )
    return {"value": True, "proposal_id": yes["intent"]["proposal_id"]}


def _inquiry_response_high_urgency_with_confirmation() -> InquiryResponse:
    """Combined Gate 1 + urgency-signal turn: LLM confirms the user's
    intent AND emits the urgency signals. Used by tests where the
    dropdown / single-turn flow expects the LLM to do both in one response.
    """
    return InquiryResponse(
        agent_response=(
            "Confirmed — this is an active production issue. "
            "Starting the investigation now."
        ),
        state_updates=InquiryResponse.InquiryStateUpdate(
            user_confirmed_investigation=True,
            problem_confirmation=ProblemConfirmation(
                problem_type="slowness",
                severity_guess="high",
            ),
            preliminary_urgency=PreliminaryUrgency(
                level="HIGH",
                is_ongoing=True,
                is_incident_report=True,
                impact_assessment="All production traffic affected",
            ),
        ),
    )


def _inquiry_response_with_evidence() -> InquiryResponse:
    """Inquiry response acknowledging submitted log data.

    Post-010: INQUIRY no longer creates Evidence rows — uploaded files
    persist in ``uploaded_files`` with preprocessing artifacts but the
    LLM extracts claim-anchored slices only after the case transitions
    to INVESTIGATING. The acknowledgement-only InquiryResponse below
    reflects that.
    """
    return InquiryResponse(
        agent_response=(
            "I see the error patterns in your logs. The connection pool exhaustion "
            "correlates with the deployment time."
        ),
        state_updates=InquiryResponse.InquiryStateUpdate(),
    )


def _investigation_verification_response() -> InvestigationResponse_Diagnosis:
    """Investigation response with milestone progress (verification stage)."""
    return InvestigationResponse_Diagnosis(
        agent_response=(
            "Based on the logs, I can confirm the symptoms. The connection pool "
            "is being exhausted due to leaked connections from the new deployment. "
            "I've verified the symptoms and assessed the scope."
        ),
        evidence_trail=EvidenceTrail(
            evidence_analyzed=["ev_placeholder"],
            milestone_justifications={
                "symptom_verified": "Connection pool exhaustion confirmed via log evidence",
            },
        ),
        state_updates=InvestigationResponse_Diagnosis.DiagnosisStateUpdate(
            milestones=MilestoneUpdates(
                symptom_verified=True,
            ),
            evidence_to_add=[
                EvidenceToAdd(
                    summary="Metrics data showing p99 latency at 5.2s (normal: 200ms)",
                    category=EvidenceCategory.SYMPTOM_EVIDENCE,
                    source_type=EvidenceSourceType.METRICS,
                    extract="p99=5200ms, p95=3100ms, error_rate=12.5%",
                    source_file_id="file_aabb12345678",
                ),
            ],
            outcome=TurnOutcome.MILESTONE_COMPLETED,
        ),
    )


def _investigation_propose_resolved_response(
    verifying: str | None = None, support: str | None = None
) -> InvestigationResponse_Treatment:
    """Investigation response: agent proposes resolution.

    Co-emits the backing ``causal_absence_evidence`` and
    ``symptom_absence_evidence`` rows, as the COMPLETION prompt requires ("emit
    all three this turn or emit none"; the problem leg is #1906). Without them
    the readiness gate returns NEEDS_INFO and the proposal is flagged
    accordingly — which is what these tests used to produce, and they then
    confirmed it anyway through the dropdown arm that did not re-read
    readiness. The bar is the rows; a fixture that proposes without them is
    testing the bypass. Each row names the row it re-checks (#1906 D1):
    ``support`` for the cause, ``verifying`` for the problem.
    """
    return InvestigationResponse_Treatment(
        agent_response=(
            "The root cause has been identified: a connection leak in the new "
            "database connection pool configuration. Rolling back fixed the issue."
        ),
        evidence_trail=EvidenceTrail(
            evidence_analyzed=["ev_placeholder"],
            milestone_justifications={
                "solution_proposed": "Rollback connection pool settings",
                "solution_accepted": "Configuration reverted; p99 returned to normal",
            },
        ),
        state_updates=InvestigationResponse_Treatment.TreatmentStateUpdate(
            milestones=MilestoneUpdates(
                solution_proposed=True,
                solution_accepted=True,
            ),
            evidence_to_add=[
                EvidenceToAdd(
                    summary=(
                        "Root cause no longer present after the rollback: the "
                        "connection leak is gone"
                    ),
                    category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
                    source_type=EvidenceSourceType.LOGS,
                    source_file_id=_CITED_UPLOAD_ID,
                    extract="no further connection errors since the rollback",
                    rechecks=support,
                ),
                EvidenceToAdd(
                    summary=(
                        "Reported symptom no longer present after the rollback: "
                        "p99 is back to 200ms"
                    ),
                    category=EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
                    source_type=EvidenceSourceType.LOGS,
                    source_file_id=_CITED_UPLOAD_ID,
                    extract="p99 is back to 200ms",
                    rechecks=verifying,
                ),
            ],
            proposed_transition=ProposedTransition(
                to_state="resolved",
                reason="Root cause identified and fix applied.",
                summary="Connection pool config issue fixed by rolling back.",
                evidence_ids=[],
            ),
            outcome=TurnOutcome.CASE_RESOLVED,
        ),
    )


def _investigation_no_progress_response() -> InvestigationResponse_Diagnosis:
    """Investigation response with no milestone progress (conversation only)."""
    return InvestigationResponse_Diagnosis(
        agent_response="Can you provide more details about the issue?",
        state_updates=InvestigationResponse_Diagnosis.DiagnosisStateUpdate(
            outcome=TurnOutcome.CONVERSATION,
        ),
    )


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def case_repo() -> InMemoryCaseRepository:
    return InMemoryCaseRepository()


@pytest.fixture
def mock_llm() -> AsyncMock:
    return _mock_llm_provider()


@pytest.fixture
def engine(mock_llm, case_repo) -> MilestoneEngine:
    return MilestoneEngine(
        llm_provider=mock_llm,
        repository=case_repo,
        investigation_tools=MagicMock(),
        knowledge_service=None,
    )


# ============================================================
# Test: INQUIRY → INVESTIGATING → RESOLVED lifecycle
# ============================================================


@pytest.mark.asyncio
class TestInvestigationLifecycle:
    """Multi-turn lifecycle tests."""

    async def test_inquiry_turn_extracts_problem_statement(self, engine, case_repo):
        """INQUIRY turn: agent extracts problem statement from user description."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            result = await engine.process_turn(
                case, "Our API is experiencing high latency", redaction_ctx=None
            )

        updated = result["case_updated"]
        # LOW urgency, not ongoing → stays in INQUIRY
        assert updated.state == CaseState.INQUIRY
        assert updated.inquiry.proposed_problem_statement is not None
        assert "latency" in updated.inquiry.proposed_problem_statement.lower()
        assert updated.inquiry.problem_confirmation is not None
        assert updated.inquiry.problem_confirmation.problem_type == "slowness"
        assert len(result["agent_response"]) > 0

    async def test_inquiry_turn_creates_no_evidence(self, engine, case_repo):
        """Post-010: INQUIRY turns do NOT create Evidence rows.

        Evidence presupposes a confirmed claim. During INQUIRY the
        claim is still being formed; any data the user submits is
        persisted as an UploadedFile and processed for context, but
        Evidence rows are only born when the case transitions to
        INVESTIGATING and the LLM extracts claim-anchored slices via
        evidence_to_add.
        """
        case = _make_inquiry_case(current_turn=2)
        case.inquiry.proposed_problem_statement = "API latency spikes in production"
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_with_evidence(),
        ):
            result = await engine.process_turn(
                case,
                "Here are the logs: 2026-02-15 ERROR [pool] Connection pool exhausted",
                redaction_ctx=None,
            )

        updated = result["case_updated"]
        # The strict invariant: no Evidence during INQUIRY.
        assert updated.evidence == []
        # Case stays in INQUIRY (no confirmation in this turn).
        assert updated.state == CaseState.INQUIRY

    async def test_explicit_transition_to_investigating(self, engine, case_repo):
        """A user saying "let's investigate" drives INQUIRY → INVESTIGATING.

        This is the design's natural flow (§1.2): the user asks in chat, Gate 1
        (problem confirmation) fires the transition, and the unified
        opportunistic flow continues straight into symptom verification with no
        intervening path-selection step.

        It used to be driven here by a ``status_transition`` intent, which was
        always incidental — the transition came from Gate 1 either way. That
        intent is refused now (#1608): INVESTIGATING is not a user-selectable
        action, so the test exercises the path that actually exists.
        """
        case = _make_inquiry_case(current_turn=3)
        case.inquiry.proposed_problem_statement = "API latency spikes with p99 > 5s"
        await case_repo.save(case)

        # Turn 1: LLM confirms problem AND emits urgency signals. Gate 1
        # closes; case transitions immediately to INVESTIGATING.
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_high_urgency_with_confirmation(),
        ):
            # A bare consent token: the flag commits Gate 1 only on one (#1794).
            result = await engine.process_turn(
                case,
                "yes",
                redaction_ctx=None,
            )

        after_gate1 = result["case_updated"]
        assert after_gate1.state == CaseState.INVESTIGATING
        assert after_gate1.inquiry.problem_statement_confirmed is True
        assert after_gate1.progress.symptom_verified is False

        # Turn 2: agent verifies the symptom from real evidence.
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                after_gate1, "Here are the metrics: p99=5200ms", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert updated.state == CaseState.INVESTIGATING
        assert updated.progress.symptom_verified is True
        assert updated.description != ""
        assert updated.progress is not None
        assert updated.problem_verification is not None
        assert any(
            t.to_state == CaseState.INVESTIGATING for t in updated.action_history
        )

    async def test_investigation_turn_with_milestone_progress(self, engine, case_repo):
        """INVESTIGATING turn: milestones completed, evidence added, progress tracked."""
        case = _make_investigating_case(current_turn=4)
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics: p99=5200ms", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert updated.state == CaseState.INVESTIGATING
        assert updated.progress.symptom_verified is True
        assert len(updated.evidence) >= 1
        # Post-010: Evidence is the LLM's claim-anchored extract; the
        # ``form`` discriminator is gone. The source is identified by
        # source_file_id: evidence is always submitted data.
        ev = updated.evidence[0]
        assert ev.source_file_id is not None
        assert len(updated.turn_history) >= 1
        assert result["metadata"]["progress_made"] is True

    async def test_unresolvable_source_file_id_does_not_abort_turn(
        self, engine, case_repo
    ):
        """The regression the source_file_id guard prevents: when the LLM cites a
        file that is NOT in uploaded_files, the turn must still COMPLETE (no FK
        abort). The row is refused, never kept with no file: evidence is
        submitted data (#1930)."""
        # Same cited evidence, but the case carries no matching upload.
        case = _make_investigating_case(current_turn=4, uploaded_files=[])
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics: p99=5200ms", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert result["agent_response"]  # turn completed, not aborted
        assert updated.evidence == []  # the row naming no upload was refused
        await case_repo.save(updated)  # and nothing left behind fails the FK

    async def test_full_lifecycle_inquiry_to_resolved(self, engine, case_repo):
        """Complete lifecycle: INQUIRY → INVESTIGATING → RESOLVED."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        # === Turn 1: User describes problem (LOW urgency, stays in INQUIRY) ===
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            result = await engine.process_turn(
                case, "Our API is experiencing high latency", redaction_ctx=None
            )
        case = result["case_updated"]
        assert case.state == CaseState.INQUIRY

        # === Turn 2: Gate 1 close via explicit intent (with urgency signals) ===
        # Dropdown routes through normal INQUIRY flow. LLM confirms +
        # supplies urgency signals. Gate 1 fires the transition; the case
        # enters INVESTIGATING with symptom_verified=False.
        case.current_turn = 2
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_high_urgency_with_confirmation(),
        ):
            # A bare consent token: the flag commits Gate 1 only on one (#1794).
            result = await engine.process_turn(
                case,
                "yes",
                redaction_ctx=None,
            )
        case = result["case_updated"]
        assert case.state == CaseState.INVESTIGATING
        assert case.progress.symptom_verified is False

        # === Turn 3: Agent verifies symptom from real evidence ===
        case.current_turn = 3
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics: p99=5200ms", redaction_ctx=None
            )
        case = result["case_updated"]
        assert case.progress.symptom_verified is True
        # The turn-3 row showed the problem (the claim's single symptom row);
        # the cause the rows name is put on record (#1906 D1).
        verifying, support = ensure_subjects(case)

        # === Turn 4: Agent proposes resolution ===
        case.current_turn = 4
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_propose_resolved_response(verifying, support),
        ):
            result = await engine.process_turn(
                case,
                "I rolled back the config and p99 is back to 200ms",
                redaction_ctx=None,
            )
        case = result["case_updated"]
        assert case.offer_record.open is not None
        assert case.offer_record.open.kind == "resolve"

        # === Turn 5: User confirms resolution by clicking the DECIDE pair ===
        case.current_turn = 5
        result = await engine.process_turn(
            case,
            "yes",
            intent_type="confirmation",
            intent_data=_click_the_yes_card(result),
            redaction_ctx=None,
        )
        case = result["case_updated"]
        assert case.state == CaseState.RESOLVED
        assert case.is_terminal is True

        # Verify persistence
        persisted = await case_repo.get(case.case_id)
        assert persisted is not None
        assert persisted.state == CaseState.RESOLVED

    async def test_high_urgency_stays_inquiry_until_confirmed(self, engine, case_repo):
        """HIGH urgency + ongoing stays INQUIRY → user confirms → transitions to INVESTIGATING.

        Gate 1 (problem confirmation) fires the INQUIRY → INVESTIGATING
        transition; the unified opportunistic flow then continues straight
        into symptom verification.
        """
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        # Turn 1: HIGH urgency + is_ongoing=True → stays in INQUIRY (waits for confirmation)
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_high_urgency(),
        ):
            result1 = await engine.process_turn(
                case, "Our API is down in production!", redaction_ctx=None
            )

        updated1 = result1["case_updated"]
        assert updated1.state == CaseState.INQUIRY
        assert updated1.inquiry.problem_statement_confirmed is False

        # Turn 2: User confirms → Gate 1 closes → case transitions immediately
        # to INVESTIGATING with symptom_verified=False.
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_user_confirms(),
        ):
            # A bare consent token: the flag commits Gate 1 only on one (#1794).
            result2 = await engine.process_turn(
                updated1, "that's correct", redaction_ctx=None
            )

        updated2 = result2["case_updated"]
        assert updated2.state == CaseState.INVESTIGATING
        assert updated2.inquiry.problem_statement_confirmed is True
        assert updated2.progress.symptom_verified is False

        # Turn 3: Agent verifies symptom from real evidence.
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result3 = await engine.process_turn(
                updated2, "Here are the metrics: p99=5200ms", redaction_ctx=None
            )

        updated3 = result3["case_updated"]
        assert updated3.state == CaseState.INVESTIGATING
        assert updated3.progress.symptom_verified is True

    async def test_close_from_inquiry_via_intent(self, engine, case_repo):
        """Close case from INQUIRY via dropdown proposes pending transition."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        result = await engine.process_turn(
            case,
            "Close this case",
            intent_type="status_transition",
            intent_data={"to_state": "closed", "from_state": "inquiry"},
            redaction_ctx=None,
        )

        updated = result["case_updated"]
        # Should propose CLOSED, not execute immediately
        assert updated.state == CaseState.INQUIRY
        assert updated.offer_record.open is not None
        assert updated.offer_record.open.kind == "close"

    async def test_abandon_investigation_via_intent(self, engine, case_repo):
        """Close INVESTIGATING case via dropdown proposes pending transition."""
        case = _make_investigating_case(current_turn=5)
        await case_repo.save(case)

        result = await engine.process_turn(
            case,
            "Close without resolution",
            intent_type="status_transition",
            intent_data={"to_state": "closed", "from_state": "investigating"},
            redaction_ctx=None,
        )

        updated = result["case_updated"]
        # Should propose CLOSED, not execute immediately
        assert updated.state == CaseState.INVESTIGATING
        assert updated.offer_record.open is not None
        assert updated.offer_record.open.kind == "close"


# ============================================================
# Test: Transitions are recorded, and commit with their turn
# ============================================================


@pytest.mark.asyncio
class TestTransitionsAreRecorded:
    """Every state transition is recorded in ``case_actions`` (from, to, who,
    when) and commits with the turn that made it (#1882). That record — with
    ``turn_history`` and ``statement_history`` — is what a pre-transition
    snapshot was meant to preserve; case checkpoints, which nothing ever read,
    are retired (#1882)."""

    async def test_the_transition_to_investigating_commits_with_its_record(
        self, engine, case_repo
    ):
        """The transition fires on the Gate 1 turn (problem statement
        confirmation)."""
        case = _make_inquiry_case(current_turn=2)
        case.inquiry.proposed_problem_statement = "API latency spike"
        await case_repo.save(case)

        # Turn 1: Gate 1 consent → the transition fires.
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_high_urgency_with_confirmation(),
        ):
            # A bare consent token: the flag commits Gate 1 only on one (#1794).
            result = await engine.process_turn(
                case,
                "go ahead",
                redaction_ctx=None,
            )

        assert result["case_updated"].state == CaseState.INVESTIGATING
        version = case.version
        await commit_turn_plan(case_repo, result["case_updated"], result["commit_plan"])

        persisted = await case_repo.get(case.case_id)
        assert persisted.version == version + 1
        [action] = persisted.action_history
        assert (action.from_state, action.to_state) == (
            CaseState.INQUIRY,
            CaseState.INVESTIGATING,
        )

    async def test_agent_proposed_resolve_then_confirm_commits_with_its_record(
        self, engine, case_repo
    ):
        """A proposed resolution executes on the confirm, recorded with it.

        Was "explicit UI resolve via status_transition": first Resolve click
        proposes, second confirms. RESOLVED is no longer a menu pick, so the
        two turns are the ones that actually happen — the agent proposes, the
        user clicks the DECIDE pair — and the transition boundary this test
        exists for is unchanged.
        """
        from faultmaven.modules.case.contracts import (
            RootCauseConclusion,
            Solution,
            SolutionType,
        )

        case = _make_investigating_case(current_turn=5)
        # A case that reached a root cause verified its problem first. Without
        # it the turn's causal_absence row is recorded as symptom_absence (a
        # cause cannot be shown eliminated before its problem is verified,
        # INV-46), and the proposal stays NEEDS_INFO.
        case.progress.problem_status = ProblemStatus.VERIFIED
        # Add root cause + solution so resolution readiness check passes
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="Connection pool timeout misconfigured",
            confidence_level="verified",
            likelihood=0.9,
            mechanism="Timeout too low for production load",
        )
        case.solutions = [
            Solution(
                solution_type=SolutionType.CONFIG_CHANGE,
                title="Increase pool timeout to 30s",
                longterm_fix="Update application config",
            )
        ]
        # What the proposal's rows re-check (#1906 D1).
        verifying, support = ensure_subjects(case)
        await case_repo.save(case)

        # Turn 1: the agent proposes — does NOT execute
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_propose_resolved_response(verifying, support),
        ):
            result = await engine.process_turn(
                case,
                "I applied the config change and latency is back to normal",
                redaction_ctx=None,
            )

        await commit_turn_plan(case_repo, result["case_updated"], result["commit_plan"])
        case = result["case_updated"]
        assert case.state == CaseState.INVESTIGATING  # NOT resolved yet
        assert case.offer_record.open is not None
        assert case.offer_record.open.kind == "resolve"

        # Turn 2: the user clicks the DECIDE pair — confirms the pending
        case.current_turn = 6
        result = await engine.process_turn(
            case,
            "yes",
            intent_type="confirmation",
            intent_data=_click_the_yes_card(result),
            redaction_ctx=None,
        )

        assert result["case_updated"].state == CaseState.RESOLVED
        await commit_turn_plan(case_repo, result["case_updated"], result["commit_plan"])
        persisted = await case_repo.get(case.case_id)
        assert persisted.state == CaseState.RESOLVED

        # The record this test is named for, against the persisted case.
        resolved = [
            a for a in persisted.action_history if a.to_state == CaseState.RESOLVED
        ]
        assert resolved, "the terminal transition left no case_actions record"
        assert resolved[-1].from_state == CaseState.INVESTIGATING


# ============================================================
# Test: Concurrent turn locking
# ============================================================


@pytest.mark.asyncio
class TestConcurrentTurnLocking:
    """Verify per-case locking prevents concurrent turn interleaving."""

    async def test_concurrent_turns_on_same_case_are_serialized(
        self, engine, case_repo
    ):
        """Two concurrent process_turn calls on same case are serialized."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        execution_order = []
        original_impl = engine._process_turn_impl

        async def tracking_impl(case, user_message, *args, **kwargs):
            execution_order.append(f"start:{user_message[:10]}")
            await asyncio.sleep(0.05)
            result = await original_impl(case, user_message, *args, **kwargs)
            execution_order.append(f"end:{user_message[:10]}")
            return result

        engine._process_turn_impl = tracking_impl

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            task1 = asyncio.create_task(
                engine.process_turn(case, "Message A - first", redaction_ctx=None)
            )
            task2 = asyncio.create_task(
                engine.process_turn(case, "Message B - second", redaction_ctx=None)
            )
            await asyncio.gather(task1, task2, return_exceptions=True)

        # Serialized: start_A, end_A, start_B, end_B (or B first)
        assert len(execution_order) == 4
        first_msg = execution_order[0].split(":")[1]
        assert execution_order[1] == f"end:{first_msg}"

    async def test_concurrent_turns_on_different_cases_are_parallel(
        self, engine, case_repo
    ):
        """Two concurrent process_turn calls on different cases run in parallel.

        Asserted as an ORDER, the same instrument the serialised test above
        uses (#1579). It used to require the two starts to land within 100 ms
        of each other on the loop clock, which a runner under four xdist
        workers can miss while the turns still overlap. Parallel means both
        turns start before either ends; a per-case lock that had become global
        would give start, end, start, end on any machine.
        """
        case_a = _make_inquiry_case(current_turn=1)
        case_b = _make_inquiry_case(current_turn=1)
        await case_repo.save(case_a)
        await case_repo.save(case_b)

        execution_order = []
        original_impl = engine._process_turn_impl

        async def tracking_impl(case, user_message, *args, **kwargs):
            execution_order.append(f"start:{case.case_id}")
            await asyncio.sleep(0.05)
            result = await original_impl(case, user_message, *args, **kwargs)
            execution_order.append(f"end:{case.case_id}")
            return result

        engine._process_turn_impl = tracking_impl

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            task1 = asyncio.create_task(
                engine.process_turn(case_a, "Turn for case A", redaction_ctx=None)
            )
            task2 = asyncio.create_task(
                engine.process_turn(case_b, "Turn for case B", redaction_ctx=None)
            )
            await asyncio.gather(task1, task2, return_exceptions=True)

        assert len(execution_order) == 4, execution_order
        assert [event.split(":")[0] for event in execution_order[:2]] == [
            "start",
            "start",
        ], f"one turn finished before the other started: {execution_order}"


# ============================================================
# Test: Evidence accumulation
# ============================================================


@pytest.mark.asyncio
class TestEvidenceAccumulation:
    """Test evidence collection across multiple turns."""

    async def test_evidence_accumulates_across_turns(self, engine, case_repo):
        """Evidence from multiple turns accumulates in the case."""
        case = _make_investigating_case(current_turn=3)
        await case_repo.save(case)

        # Turn 3: First evidence (metrics)
        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics", redaction_ctx=None
            )
        case = result["case_updated"]
        count_after_turn3 = len(case.evidence)
        assert count_after_turn3 >= 1

        # Turn 4: More evidence (timeline)
        case.current_turn = 4
        response_turn4 = InvestigationResponse_Diagnosis(
            agent_response="Root cause confirmed: v2.1.3 deployment introduced a DB connection leak.",
            evidence_trail=EvidenceTrail(
                evidence_analyzed=["ev_placeholder"],
                milestone_justifications={
                    "symptom_verified": "500s confirmed in logs from 14:03",
                },
            ),
            state_updates=InvestigationResponse_Diagnosis.DiagnosisStateUpdate(
                # Grounded emission: identification is engine-derived (INV-35),
                # never an LLM flag. With root_cause_likelihood >= 0.7 AND the
                # causal evidence grounding the chain root, the engine advances
                # cause_state to IDENTIFIED.
                milestones=MilestoneUpdates(
                    root_cause_likelihood=0.9,
                ),
                evidence_to_add=[
                    EvidenceToAdd(
                        summary="v2.1.3 deployment introduced DB connection leak causing errors from 14:03",
                        category=EvidenceCategory.CAUSAL_EVIDENCE,
                        source_type=EvidenceSourceType.LOGS,
                        extract="deploy: 14:00:00 v2.1.3; errors: 14:03:21",
                        source_file_id="file_aabb12345678",
                    ),
                    EvidenceToAdd(
                        summary="Connection pool exhaustion trace confirms leak in v2.1.3 connection handler",
                        category=EvidenceCategory.CAUSAL_EVIDENCE,
                        source_type=EvidenceSourceType.LOGS,
                        extract="pool.max_connections exceeded; handler.py:L42 missing conn.close()",
                        source_file_id="file_aabb12345678",
                    ),
                ],
                outcome=TurnOutcome.MILESTONE_COMPLETED,
            ),
        )

        with patch.object(
            engine.generator, "generate_structured_output", return_value=response_turn4
        ):
            result = await engine.process_turn(
                case, "Deployment was at 14:00", redaction_ctx=None
            )
        case = result["case_updated"]

        assert len(case.evidence) > count_after_turn3
        # Chain-only model (flat cause_state path removed): flat evidence + a high
        # likelihood + the root_cause_identified flag no longer reach IDENTIFIED on
        # their own. cause_state=IDENTIFIED now requires a VALIDATED chain root (a
        # node grounded by causal evidence via node_evidence_links). This turn
        # emits NO chain, so the grounded-but-unchained cause stays UNKNOWN — the
        # soft, under-reporting signal the chain redesign intends (RCC /
        # working_conclusion backstop terminal disposition).
        assert case.progress.cause_state == CauseState.UNKNOWN

    async def test_evidence_milestone_attribution(self, engine, case_repo):
        """Evidence advances_milestones correctly attributed via Tier 2 inference."""
        case = _make_investigating_case(current_turn=3)
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics", redaction_ctx=None
            )

        updated = result["case_updated"]
        new_evidence = [e for e in updated.evidence if e.collected_at_turn == 3]
        assert len(new_evidence) >= 1

        symptom_ev = [
            e for e in new_evidence if e.category == EvidenceCategory.SYMPTOM_EVIDENCE
        ]
        if symptom_ev:
            # Tier 2 inference: SYMPTOM_EVIDENCE + milestones completed this turn
            assert len(symptom_ev[0].advances_milestones) >= 1


# ============================================================
# Test: Turn history and progress tracking
# ============================================================


@pytest.mark.asyncio
class TestTurnHistoryAndProgress:
    """Test turn record creation and progress metrics."""

    async def test_turn_history_recorded(self, engine, case_repo):
        """Each process_turn creates a turn history record."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            result = await engine.process_turn(
                case, "Our API is experiencing latency", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert len(updated.turn_history) >= 1
        turn = updated.turn_history[-1]
        assert turn.turn_number == 1
        # TurnProgress stores user_message_summary, not user_message
        assert turn.user_message_summary is not None

    async def test_no_progress_increments_counter(self, engine, case_repo):
        """Turns without milestone progress increment turns_without_progress."""
        case = _make_investigating_case(current_turn=5)
        case.turns_without_progress = 0
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_no_progress_response(),
        ):
            result = await engine.process_turn(
                case, "Can you help?", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert result["metadata"]["progress_made"] is False
        assert updated.turns_without_progress >= 1

    async def test_the_engine_saves_nothing_and_the_turn_commits_once(
        self, engine, case_repo
    ):
        """The engine returns the case and its commit plan and saves nothing;
        the turn's one commit (``commit_turn_plan``, as the service runs it)
        persists it (#1882)."""
        case = _make_inquiry_case(current_turn=1)
        await case_repo.save(case)
        version = case.version
        original_updated_at = case.updated_at

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_inquiry_response_low_urgency(),
        ):
            result = await engine.process_turn(
                case, "Our API is having issues", redaction_ctx=None
            )

        assert case.version == version, "the engine committed mid-turn"
        await commit_turn_plan(case_repo, result["case_updated"], result["commit_plan"])
        persisted = await case_repo.get(case.case_id)
        assert persisted is not None
        assert persisted.version == version + 1
        assert persisted.updated_at >= original_updated_at


# ============================================================
# Test: Natural-language intent detection (REMOVED)
# ============================================================
# The engine no longer pattern-matches typed transition phrases — that
# duplicate path was deleted in favor of routing typed text through the
# LLM via the proposed_transition mechanism (see InvestigationService and
# the prompt rules in INQUIRY_TEMPLATE / INVESTIGATION_BASE).
#
# Coverage migrated:
# - Structured-intent path: tests/unit/core/investigation/
#   test_milestone_engine.py::test_explicit_status_transition_*
# - Alignment of UI/agent/NL trigger paths:
#   tests/unit/core/investigation/test_transition_alignment.py
#
# Not covered: whether a live model turns a typed "close it" or "it's resolved"
# into a proposed_transition. The prompt eval that measured it was removed from
# the simulator in November 2026, and nothing has replaced it.


# ============================================================
# Test: Working conclusion generation
# ============================================================


@pytest.mark.asyncio
class TestWorkingConclusion:
    """Test working conclusion generation during INVESTIGATING."""

    async def test_working_conclusion_generated_during_investigating(
        self, engine, case_repo
    ):
        """Working conclusion updated every turn during INVESTIGATING."""
        case = _make_investigating_case(current_turn=4)
        await case_repo.save(case)

        with patch.object(
            engine.generator,
            "generate_structured_output",
            return_value=_investigation_verification_response(),
        ):
            result = await engine.process_turn(
                case, "Here are the metrics", redaction_ctx=None
            )

        updated = result["case_updated"]
        assert updated.working_conclusion is not None
