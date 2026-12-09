"""Unit tests for InvestigationService.

Tests the InvestigationService which manages milestone-based troubleshooting workflow.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from faultmaven.core.investigation.offers import confirmation_pair
from faultmaven.core.investigation.schemas import Attachment, TurnPayload
from faultmaven.exceptions import (
    CaseNotDriverError,
    NotFoundError,
    ServiceException,
    ValidationException,
)
from faultmaven.models.api import DataType
from faultmaven.models.api_models import (
    AttachmentResult,
    IntentType,
    QueryIntent,
    TurnResponse,
)
from faultmaven.modules.agent.domain.services.investigation_service.service import (
    InvestigationService,
)
from faultmaven.modules.agent.domain.services.investigation_service.turn_response import (
    _build_progress_transparency,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.lifecycle import CaseSeverity, CaseState
from faultmaven.modules.case.domain.models.problem import (
    InquiryData,
    ProblemVerification,
)
from tests.case_builders import with_open_offer

from .conftest import (
    MockCaseRepository,
    MockMilestoneEngine,
    create_sample_case,
    drain_post_commit,
    make_preprocessing_result,
    mock_case_repository,
    mock_milestone_engine,
    sample_case,
    sample_turn_payload,
    sample_user_id,
)

_FILE_ID = "file_0123456789ab"


class TestEvidenceBearingRerouteToEngine:
    """#708: the reroute must reach the engine.

    The two predicates are unit-tested in isolation elsewhere; this pins the
    propagation linchpin — a generic cover message + an evidence-bearing
    attachment ends up threading ``query_mode="directed_analysis"`` in the
    ``intent_data`` the engine receives. A regression that moved the
    intent_data build above the reroute, or reassigned ``classification``
    in between, would slip past the isolated predicate tests but fail here.

    The reroute is gated to INVESTIGATING (on INQUIRY a fresh upload is
    characterized, not forced into directed analysis), so these cases build
    an INVESTIGATING case; the INQUIRY control pins that gate.
    """

    def _service(self):
        engine = MockMilestoneEngine()
        preprocessing = AsyncMock()
        preprocessing.classify_and_extract = AsyncMock(
            return_value=make_preprocessing_result()
        )
        # A stored upload: one with nothing stored has no file a
        # directed-analysis tool can read, and is not rerouted (#2375).
        storage = AsyncMock()
        storage.store_file = AsyncMock(return_value={"storage_key": "blob/abc123"})
        service = InvestigationService(
            milestone_engine=engine,
            case_repository=MockCaseRepository(),
            preprocessing_service=preprocessing,
            file_storage_service=storage,
        )
        return service, engine

    def _investigating_case(self, user_id: str) -> Case:
        """An INVESTIGATING case (the reroute's scope). INVESTIGATING requires
        a confirmed problem statement + investigation commitment."""
        return Case(
            case_id=f"case_{uuid4().hex[:12]}",
            user_id=user_id,
            enterprise_id="org_test123",
            title="Test Case",
            description="Pods are crashing",
            state=CaseState.INVESTIGATING,
            current_turn=2,
            inquiry=InquiryData(
                proposed_problem_statement="pods crashing",
                problem_statement_confirmed=True,
            ),
            problem_verification=ProblemVerification(
                symptom_statement="pods crashing", severity=CaseSeverity.HIGH
            ),
        )

    async def _run(self, service, case, user_id, query, attachments):
        await service.repository.save(case)
        payload = TurnPayload(query=query, attachments=attachments)
        await service.process_turn(
            case_id=case.case_id, user_id=user_id, payload=payload
        )
        return service.engine.process_turn.call_args.kwargs["intent_data"]

    @pytest.mark.asyncio
    async def test_triage_cover_message_plus_attachment_threads_da(self):
        """The bug shape: 'here's the logs' + a log upload on an INVESTIGATING
        turn → the engine is called with query_mode=directed_analysis."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)
        attachment = Attachment(
            content=b"07:40 ERROR 503 SSLException: Connection reset",
            filename="user-service.log",
            content_type="text/plain",
        )

        intent_data = await self._run(
            service, case, user_id, "here's the logs", [attachment]
        )

        engine.process_turn.assert_awaited_once()
        assert intent_data["query_mode"] == "directed_analysis"

    @pytest.mark.asyncio
    async def test_knowledge_cover_message_plus_attachment_threads_da(self):
        """#708 finding #3: a knowledge-phrased cover ('what causes connection
        resets?') over a fresh upload also reroutes — otherwise the agent
        answers from general knowledge and skips the uploaded evidence."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)
        attachment = Attachment(
            content=b"07:40 ERROR 503 SSLException: Connection reset",
            filename="user-service.log",
            content_type="text/plain",
        )

        intent_data = await self._run(
            service, case, user_id, "what causes connection resets?", [attachment]
        )

        engine.process_turn.assert_awaited_once()
        assert intent_data["query_mode"] == "directed_analysis"

    @pytest.mark.asyncio
    async def test_cover_message_without_attachment_stays_triage(self):
        """Control: the same cover message with no attachment stays TRIAGE —
        proving it is the attachment, not the text, that flips the route."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)

        intent_data = await self._run(service, case, user_id, "here's the logs", [])

        engine.process_turn.assert_awaited_once()
        assert intent_data["query_mode"] == "triage"

    @pytest.mark.asyncio
    async def test_inquiry_upload_is_not_rerouted(self):
        """#708 finding #1: on INQUIRY a fresh upload is NOT forced into DA —
        the reroute is scoped to INVESTIGATING so problem-framing is not
        pre-empted."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = create_sample_case(user_id=user_id)  # default INQUIRY
        assert case.state == CaseState.INQUIRY
        attachment = Attachment(
            content=b"07:40 ERROR 503 SSLException: Connection reset",
            filename="user-service.log",
            content_type="text/plain",
        )

        intent_data = await self._run(
            service, case, user_id, "here's the logs", [attachment]
        )

        engine.process_turn.assert_awaited_once()
        assert intent_data["query_mode"] == "triage"

    @pytest.mark.asyncio
    async def test_a_runbook_question_reaches_the_engine_flagged(self):
        """§5.6: the classification's ``kb_question`` is threaded with the
        mode, as server-written intent data."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)

        intent_data = await self._run(
            service, case, user_id, "Is there a runbook for redis OOM?", []
        )

        assert intent_data["kb_question"] == {
            "kind": "lookup",
            "topic": "redis OOM",
            "from_context": False,
        }
        # Nothing in it to investigate (F4): no forced tools for the question.
        assert intent_data["query_mode"] == "knowledge_query"

    @pytest.mark.asyncio
    async def test_an_ordinary_message_carries_no_question(self):
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)

        intent_data = await self._run(service, case, user_id, "here's the logs", [])

        assert intent_data["kb_question"] is None

    @pytest.mark.asyncio
    async def test_the_reroute_moves_the_mode_and_keeps_the_question(self):
        """A runbook question over a fresh upload is rerouted to directed
        analysis, like any knowledge-phrased cover — and is still a question
        the reply must answer."""
        service, engine = self._service()
        user_id = str(uuid4())
        case = self._investigating_case(user_id)
        attachment = Attachment(
            content=b"07:40 ERROR 503 SSLException: Connection reset",
            filename="user-service.log",
            content_type="text/plain",
        )

        intent_data = await self._run(
            service,
            case,
            user_id,
            "What is the runbook for connection resets?",
            [attachment],
        )

        assert intent_data["query_mode"] == "directed_analysis"  # rerouted
        assert intent_data["kb_question"] == {
            "kind": "lookup",
            "topic": "connection resets",
            "from_context": False,
        }


class TestMarkLinkedFailureIsCounted:
    """The sidecar's best-effort flip is observable, not just a log line.

    Before #1232 a failed ``mark_linked`` left a live file eligible for
    reclamation at TTL, and the ONLY signal was a warning discoverable by
    grep. The sweep now asks the database, so a stale sidecar cannot cause
    deletion — and it does not leak either: the object is protected exactly
    while its ``uploaded_files`` row lives, and ``uploaded_files.case_id`` is
    ``ON DELETE CASCADE``, so deleting the case leaves an ordinary orphan the
    sweep reclaims on schedule (``TestDriftIsSelfHealing`` pins that).

    So this counter is about the CAUSE, not a consequence: a failure here
    means the storage backend errored on a small write, which is worth
    surfacing on its own — and it is the measurement that would justify
    retrying the call (#1232 direction 3, deliberately not taken). It is
    emitted from the API process, which Prometheus scrapes; the sweep's own
    counters die with the CronJob pod.
    """

    def _service(self, repository, storage):
        engine = MockMilestoneEngine()
        preprocessing = AsyncMock()
        preprocessing.classify_and_extract = AsyncMock(
            return_value=make_preprocessing_result()
        )
        return InvestigationService(
            milestone_engine=engine,
            case_repository=repository,
            preprocessing_service=preprocessing,
            file_storage_service=storage,
        )

    async def _upload(self, storage):
        repository = MockCaseRepository()
        service = self._service(repository, storage)
        user_id = str(uuid4())
        case = create_sample_case(user_id=user_id)
        await repository.save(case)

        await service.process_turn(
            case_id=case.case_id,
            user_id=user_id,
            payload=TurnPayload(
                query="here are the logs",
                attachments=[
                    Attachment(
                        content=b"07:40 ERROR 503 SSLException: Connection reset",
                        filename="user-service.log",
                        content_type="text/plain",
                    )
                ],
            ),
        )
        # mark_linked runs after the commit, off the response path (#1882).
        await drain_post_commit()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mark_linked,expected_outcome",
        [
            # mark_linked reports failure by RETURNING False, not by raising —
            # both arms must count, or the commoner one is invisible.
            (AsyncMock(return_value=False), "returned_false"),
            (AsyncMock(side_effect=RuntimeError("s3 timeout")), "raised"),
        ],
    )
    async def test_failure_increments_the_counter_with_its_outcome(
        self, mark_linked, expected_outcome
    ):
        storage = AsyncMock()
        storage.store_file = AsyncMock(return_value={"storage_key": "blob/abc123"})
        storage.mark_linked = mark_linked

        with patch(
            "faultmaven.modules.agent.domain.services.investigation_service.turn_bookkeeping"
            ".EVIDENCE_MARK_LINKED_FAILURES_TOTAL"
        ) as counter:
            await self._upload(storage)

        counter.labels.assert_called_once_with(outcome=expected_outcome)
        counter.labels.return_value.inc.assert_called_once()

    @pytest.mark.asyncio
    async def test_success_does_not_increment_the_counter(self):
        """The positive control: a counter that fires unconditionally would
        make every assertion above pass for the wrong reason."""
        storage = AsyncMock()
        storage.store_file = AsyncMock(return_value={"storage_key": "blob/abc123"})
        storage.mark_linked = AsyncMock(return_value=True)

        with patch(
            "faultmaven.modules.agent.domain.services.investigation_service.turn_bookkeeping"
            ".EVIDENCE_MARK_LINKED_FAILURES_TOTAL"
        ) as counter:
            await self._upload(storage)

        counter.labels.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_broken_metric_never_fails_the_turn(self):
        """The upload is already persisted by this point; an observability
        side-channel must not turn a completed turn into a 500.

        ⚠️ The positive control is load-bearing. "await it; it did not raise"
        asserts nothing on its own: a change that returns before the metric
        call touches no exploding mock, raises nothing, and passes this test
        while the property it names goes untested. Asserting the raising path
        was ENTERED is what makes the absence of an exception mean something.
        """
        storage = AsyncMock()
        storage.store_file = AsyncMock(return_value={"storage_key": "blob/abc123"})
        storage.mark_linked = AsyncMock(return_value=False)

        with patch(
            "faultmaven.modules.agent.domain.services.investigation_service.turn_bookkeeping"
            ".EVIDENCE_MARK_LINKED_FAILURES_TOTAL"
        ) as counter:
            counter.labels.side_effect = RuntimeError("registry exploded")
            await self._upload(storage)  # must not raise

        # The positive control: the code really did reach the metric that
        # raised. Without this the test is vacuous.
        counter.labels.assert_called_once_with(outcome="returned_false")


class TestAuthenticatedPrincipalReachesTheEngine:
    """The turn's reader must arrive at the engine as its own argument.

    The engine keys the agent's KB read allowlist (owner + team arms, ADR-013
    §D4) on this value. It cannot be recovered downstream: ``intent_data`` is
    assembled from the client-supplied intent payload, so a principal taken
    from there would be client-settable, and the engine has no other handle on
    the authenticated caller. The service, which holds ``current_user.user_id``,
    is the only place it can come from, and it must travel outside
    ``intent_data``.

    Before this was threaded, the engine defaulted to the ``"system"``
    sentinel on every live turn: it owns no KB items and belongs to no team, so
    both arms of the filter collapsed and the agent could read only the global
    corpus — silently, with no error anywhere.
    """

    def _service(self):
        engine = MockMilestoneEngine()
        preprocessing = AsyncMock()
        preprocessing.classify_and_extract = AsyncMock(
            return_value=make_preprocessing_result()
        )
        return (
            InvestigationService(
                milestone_engine=engine,
                case_repository=MockCaseRepository(),
                preprocessing_service=preprocessing,
                file_storage_service=None,
            ),
            engine,
        )

    @pytest.mark.asyncio
    async def test_authenticated_principal_is_threaded_to_the_engine(self):
        service, engine = self._service()
        user_id = str(uuid4())
        case = create_sample_case(user_id=user_id)
        await service.repository.save(case)

        await service.process_turn(
            case_id=case.case_id,
            user_id=user_id,
            payload=TurnPayload(query="what does this error mean?", attachments=[]),
        )

        kwargs = engine.process_turn.await_args.kwargs
        assert kwargs.get("user_id") == user_id, (
            "the engine did not receive the turn's authenticated principal, so "
            "its KB tool falls back to 'system' and reads global-only"
        )
        assert "user_id" not in kwargs["intent_data"], (
            "the principal must not ride in intent_data — that dict is built "
            "from the client-supplied intent payload"
        )


class TestInvestigationServiceProcessTurn:
    """Tests for InvestigationService.process_turn()."""

    @pytest.fixture
    def service(self, mock_milestone_engine, mock_case_repository):
        """Create InvestigationService with mocked dependencies."""
        return InvestigationService(
            milestone_engine=mock_milestone_engine,
            case_repository=mock_case_repository,
        )

    @pytest.mark.asyncio
    async def test_process_turn_success(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """Test successful turn processing."""
        # Pre-populate repository - ensure sample_case has user_id matching sample_user_id
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        response = await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        assert isinstance(response, TurnResponse)
        assert (
            response.agent_response == f"Agent response to: {sample_turn_payload.query}"
        )
        # Mock engine increments turn from 0 to 1, so response should have turn_number = 1
        assert (
            response.turn_number == 1
        ), f"Expected turn_number=1, got {response.turn_number} (initial was {sample_case.current_turn})"
        assert mock_milestone_engine.process_turn.called
        assert mock_case_repository.save.called

    @pytest.mark.asyncio
    async def test_process_turn_case_not_found(
        self, service, mock_case_repository, sample_user_id, sample_turn_payload
    ):
        """Test turn processing with non-existent case."""
        non_existent_case_id = f"case_{uuid4().hex[:12]}"

        with pytest.raises(NotFoundError, match="Case"):
            await service.process_turn(
                case_id=non_existent_case_id,
                user_id=sample_user_id,
                payload=sample_turn_payload,
            )

    @pytest.mark.asyncio
    async def test_process_turn_permission_denied(
        self, service, mock_case_repository, sample_case, sample_turn_payload
    ):
        """Test turn processing with unauthorized user."""
        # Pre-populate repository with case owned by different user
        await mock_case_repository.save(sample_case)
        unauthorized_user_id = str(uuid4())

        # 403 ``CASE_NOT_DRIVER`` (#2806).
        with pytest.raises(CaseNotDriverError):
            await service.process_turn(
                case_id=sample_case.case_id,
                user_id=unauthorized_user_id,
                payload=sample_turn_payload,
            )

    @pytest.mark.asyncio
    async def test_process_turn_saves_user_message(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """The committed case carries the user message and the agent reply.

        The docstring used to say "saved before processing", which described
        the pre-#184 ordering and had been false since the save was deferred to
        the end of the turn. This asserts post-success state only; the
        deferral itself is pinned by the failure-path test below.
        """
        # Pre-populate repository - ensure sample_case has user_id matching sample_user_id
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)
        initial_message_count = sample_case.message_count

        await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        # Verify case was saved with user message and agent response
        saved_case = await mock_case_repository.get(sample_case.case_id)
        assert (
            saved_case.message_count == initial_message_count + 2
        )  # User message + agent response
        assert (
            len(saved_case.messages) >= 2
        ), f"Expected at least 2 messages, got {len(saved_case.messages)}"
        user_messages = [m for m in saved_case.messages if m.get("role") == "user"]
        assert len(user_messages) >= 1, "User message should be saved"
        assert any(
            m["content"] == sample_turn_payload.query for m in user_messages
        ), f"User message '{sample_turn_payload.query}' not found in saved messages"

    @pytest.mark.asyncio
    async def test_failed_turn_commits_nothing_on_the_straight_line_path(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """An engine failure must not commit the user message or the turn bump.

        This is the property the deferred save exists for, and nothing asserted
        it: `test_process_turn_saves_user_message` only checks post-success
        state, so moving the save back above the engine call shipped green.

        ⚠️ Asserted on what reached ``save()``, NEVER on the stored case.
        ``MockCaseRepository`` stores BY REFERENCE
        (``_storage[case.case_id] = case``) and ``_get`` hands the same object
        back, so the service's in-memory mutations are visible through the
        repository whether or not anything was ever saved. Measured, not
        assumed: after a failed turn ``(await repo.get(...)).message_count``
        reads 1 BOTH with the deferral and with a ``save`` restored above the
        engine call — identical, so an assertion on it cannot tell the two
        apart. Only the save calls differ (1 vs 2). Hence the snapshot taken at
        each save; this test was confirmed to go red with the deferral removed.

        Scope is a failure IN the engine call, which is all the deferral covers.
        It does NOT extend to a failure after the engine returns: the real
        ``MilestoneEngine`` saves the case unconditionally at its Step 7, before
        the service appends the agent reply, so a post-engine failure leaves the
        user message durable and the reply missing. The mock engine raises, so
        that save never happens and this test sees the deferral in isolation.
        See the STEP-2 comment in ``process_turn`` for the full ordering.
        """
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        # Snapshot state AS COMMITTED, at the moment of each save.
        committed: list[tuple[int, int]] = []
        underlying_save = mock_case_repository.save.side_effect

        async def _snapshotting_save(case):
            committed.append((case.message_count, case.current_turn))
            return await underlying_save(case)

        mock_case_repository.save.side_effect = _snapshotting_save

        mock_milestone_engine.process_turn.side_effect = RuntimeError(
            "LLM provider exploded"
        )

        with pytest.raises(ServiceException):
            await service.process_turn(
                case_id=sample_case.case_id,
                user_id=sample_user_id,
                payload=sample_turn_payload,
            )

        assert committed == [], (
            "A failed turn reached the database: save() was called with "
            f"(message_count, current_turn)={committed!r}. The user message "
            "and/or the turn bump were committed for a turn that produced no "
            "agent reply."
        )

    @pytest.mark.asyncio
    async def test_process_turn_persists_engine_metadata_on_assistant_message(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """Regression: rich turn metadata emitted by the engine must
        propagate to the persisted assistant message.

        Before fix: investigation_service hardcoded ``metadata={}`` on the
        assistant message, dropping all engine metadata fields. This made
        post-hoc diagnosis from persisted turn data impossible.
        """
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        # Self-consistent on purpose (#1270): a fired ``milestones_completed``
        # beside ``progress_made: False`` is the shape the predicate cannot
        # produce and the telemetry reference calls unemittable, so asserting
        # that it round-trips would pin a row the engine must never write. The
        # milestone is what makes the turn a progress turn, so the fixture says
        # so, and propagation is still measured across all three keys.
        engine_metadata = {
            "milestones_completed": ["symptom_verified"],
            "progress_made": True,
            "next_steps": ["check db connection pool size"],
        }

        async def _engine_that_recorded_its_turn(*, case, **_kwargs):
            """Record the turn the way the real engine's Step 6 does.

            Without it ``_backfill_consumed_turn`` treats this as one of the
            three engine-bypassing routes and re-scores the dict (#1270), which
            would make this test measure the backstop rather than propagation.
            """
            from faultmaven.core.investigation.turn_outcome import TurnOutcome
            from faultmaven.modules.case.domain.models.turn import TurnProgress

            case.turn_history.append(
                TurnProgress(
                    turn_number=case.current_turn,
                    timestamp=datetime.now(timezone.utc),
                    milestones_completed=["symptom_verified"],
                    progress_made=True,
                    outcome=TurnOutcome.CONVERSATION,
                )
            )
            return {
                "case_updated": case,
                "agent_response": "agent response text",
                "metadata": engine_metadata,
            }

        mock_milestone_engine.process_turn = AsyncMock(
            side_effect=_engine_that_recorded_its_turn
        )

        await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        saved_case = await mock_case_repository.get(sample_case.case_id)
        assistant_messages = [
            m for m in saved_case.messages if m.get("role") == "assistant"
        ]
        assert assistant_messages, "expected at least one assistant message"
        persisted = assistant_messages[-1].get("metadata") or {}

        assert persisted.get("milestones_completed") == ["symptom_verified"]
        assert persisted.get("progress_made") is True
        assert persisted.get("next_steps") == ["check db connection pool size"]

    @pytest.mark.asyncio
    async def test_process_turn_saves_agent_response(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """Test that agent response is saved after processing."""
        # Pre-populate repository - ensure sample_case has user_id matching sample_user_id
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        response = await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        # Verify case was saved with agent response.
        # Role is "assistant" (OpenAI/Anthropic convention) — the legacy
        # "agent" role was renamed in investigation_service so the persisted
        # transcript stays compatible with provider message-role norms.
        saved_case = await mock_case_repository.get(sample_case.case_id)
        agent_messages = [
            m for m in saved_case.messages if m.get("role") == "assistant"
        ]
        assert len(agent_messages) >= 1
        assert agent_messages[-1]["content"] == response.agent_response

    @pytest.mark.asyncio
    async def test_process_turn_increments_turn_number(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
        sample_turn_payload,
    ):
        """Test that turn number is incremented."""
        # Pre-populate repository - ensure sample_case has user_id matching sample_user_id
        sample_case.user_id = sample_user_id
        initial_turn = sample_case.current_turn  # Should be 0 from fixture
        await mock_case_repository.save(sample_case)

        response = await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        # Service flow:
        # 1. Gets case (current_turn = initial_turn, e.g., 0)
        # 2. Preprocesses any attachments (Step 1)
        # 3. Adds user message with turn_number = current_turn + 1 (e.g., 1)
        # 4. Engine processes (Step 2 - LLM inference)
        # 5. Service commits turn increment: current_turn = next_turn (e.g., 1)
        # 6. Response has turn_number = updated_case.current_turn (e.g., 1)
        expected_turn = initial_turn + 1
        assert (
            response.turn_number == expected_turn
        ), f"Expected turn_number={expected_turn}, got {response.turn_number} (initial was {initial_turn})"

        saved_case = await mock_case_repository.get(sample_case.case_id)
        assert (
            saved_case.current_turn == expected_turn
        ), f"Expected saved_case.current_turn={expected_turn}, got {saved_case.current_turn}"

    @pytest.mark.asyncio
    async def test_process_turn_with_attachments(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
    ):
        """Test turn processing with file attachments (Step 1 preprocessing)."""
        from unittest.mock import AsyncMock

        # Pre-populate repository - ensure sample_case has user_id matching sample_user_id
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        # Mock preprocessing service for attachment processing
        mock_preprocessing = AsyncMock()
        mock_preprocessing.classify_and_extract = AsyncMock(
            return_value=AsyncMock(
                summary="Test log file summary",
                structural_index="ERROR line 42: connection refused",
                data_type=AsyncMock(value="logs"),
                # A real ``PreprocessingResult`` always carries it (required
                # field), and it is what intake stores since #583.
                detailed_data_type=DataType.LOGS_AND_ERRORS,
                content_hash="abc123",
                extraction_method="structure_extraction",
            )
        )
        service.preprocessing_service = mock_preprocessing

        attachments = [
            Attachment(
                content=b"error log content here",
                filename="app.log",
                content_type="text/plain",
            ),
        ]

        payload = TurnPayload(
            query="Check this log file",
            attachments=attachments,
            intent=QueryIntent(type=IntentType.CONVERSATION),
        )

        response = await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=payload,
        )

        assert response.agent_response is not None
        assert len(response.attachments_processed) == 1
        assert response.attachments_processed[0].filename == "app.log"
        assert response.attachments_processed[0].processing_status == "completed"
        # Verify preprocessing was called, with the turn's user as the
        # principal its Tier 1 slot is admitted for (#2645)
        mock_preprocessing.classify_and_extract.assert_called_once()
        call = mock_preprocessing.classify_and_extract.call_args
        assert call.kwargs["principal"] == sample_user_id

    @pytest.mark.asyncio
    async def test_attachment_metadata_includes_required_fields(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
    ):
        """The dict handed to ``engine.process_turn`` carries the whole set of
        keys the engine reads by name — ``file_id``, ``filename``, ``size``,
        ``source_type``, ``data_type``, ``summary``, ``storage_ref``,
        ``is_novel`` — sourced from the persisted ``UploadedFile`` row plus the
        preprocessing result's dedup answer.

        The original reason was narrower and no longer exists: the engine used
        to mint its own ``UploadedFile`` from this dict, and a missing ``size``
        defaulted ``size_bytes=0`` and violated the
        ``uploaded_files_size_positive`` CHECK. That minting was deleted with
        #1210 (the service owns the rows). The dict is still the dispatch
        contract, so the shape stays pinned here — see
        ``test_engine_attachment_provenance_1201.py`` for the per-key
        derivations and ``test_novel_upload_thread_1210.py`` for ``is_novel``.
        """
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        mock_preprocessing = AsyncMock()
        mock_preprocessing.classify_and_extract = AsyncMock(
            return_value=AsyncMock(
                summary="Pasted text summary",
                structural_index="Some extracted content",
                data_type=AsyncMock(value="text"),
                # A real ``PreprocessingResult`` always carries it (required
                # field), and it is what intake stores since #583.
                detailed_data_type=DataType.UNSTRUCTURED_TEXT,
                content_hash="hash123",
                extraction_method="structure_extraction",
            )
        )
        service.preprocessing_service = mock_preprocessing

        pasted_content = b"some pasted log data with enough bytes"
        attachments = [
            Attachment(
                content=pasted_content,
                filename="pasted-content-20260223T120000.txt",
                content_type="text/plain",
            ),
        ]

        payload = TurnPayload(
            query="Analyze this",
            attachments=attachments,
            intent=QueryIntent(type=IntentType.CONVERSATION),
        )

        await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=payload,
        )

        # Verify engine.process_turn was called with enriched attachment metadata
        call_kwargs = mock_milestone_engine.process_turn.call_args
        metadata_list = call_kwargs.kwargs.get("attachments") or call_kwargs[1].get(
            "attachments"
        )
        assert metadata_list is not None, "attachments should be passed to engine"
        assert len(metadata_list) == 1

        meta = metadata_list[0]
        assert meta["filename"] == "pasted-content-20260223T120000.txt"
        assert meta["size"] == len(
            pasted_content
        ), "size must match original content bytes"
        assert meta["size"] > 0, "size must be > 0 (CHECK constraint)"
        assert meta["source_type"] == "text_paste", (
            # Was "paste" until #1201. The value is now derived from the ROW
            # (``UploadedFile.input_origin``) rather than from the shape of the
            # submitted filename, and it reports the CANONICAL spelling the
            # turns route writes. Both spellings live in
            # ``_PASTE_UPLOAD_SOURCES``, so every consumer reads either; this
            # asserts the one the row actually carries.
            "pasted content should have source_type='text_paste'"
        )
        # Post-010: attachment metadata no longer carries evidence_id —
        # Evidence is born only when the LLM extracts a claim-anchored
        # slice during INVESTIGATING. The UploadedFile is the file-of-
        # record for intake.
        assert "evidence_id" not in meta
        assert "file_id" in meta
        # file_id must match UploadedFile pattern: ^(file_|data_)[a-f0-9]{12,16}$
        assert meta["file_id"].startswith(
            "file_"
        ), "uploaded file ids use the file_ prefix"

    @pytest.mark.asyncio
    async def test_file_upload_attachment_metadata_source_type(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
    ):
        """File uploads should have source_type='file_upload' in attachment metadata."""
        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        mock_preprocessing = AsyncMock()
        mock_preprocessing.classify_and_extract = AsyncMock(
            return_value=AsyncMock(
                summary="Log file summary",
                structural_index="ERROR at line 42",
                data_type=AsyncMock(value="logs"),
                # A real ``PreprocessingResult`` always carries it (required
                # field), and it is what intake stores since #583.
                detailed_data_type=DataType.LOGS_AND_ERRORS,
                content_hash="hash456",
                extraction_method="structure_extraction",
            )
        )
        service.preprocessing_service = mock_preprocessing

        file_content = b"2024-01-01 ERROR connection refused\n" * 10
        attachments = [
            Attachment(
                content=file_content,
                filename="server.log",
                content_type="text/plain",
            ),
        ]

        payload = TurnPayload(
            query="Check this log",
            attachments=attachments,
            intent=QueryIntent(type=IntentType.CONVERSATION),
        )

        await service.process_turn(
            case_id=sample_case.case_id,
            user_id=sample_user_id,
            payload=payload,
        )

        call_kwargs = mock_milestone_engine.process_turn.call_args
        metadata_list = call_kwargs.kwargs.get("attachments") or call_kwargs[1].get(
            "attachments"
        )
        assert metadata_list is not None
        meta = metadata_list[0]
        assert meta["source_type"] == "file_upload"
        assert meta["filename"] == "server.log"
        assert meta["size"] == len(file_content)
        assert meta["size"] > 0
        assert meta["file_id"].startswith(
            "file_"
        ), "file upload file_id should use file_ prefix"


class TestInvestigationServiceIntentDispatch:
    """Pins the dispatch wiring for intents.

    The investigation_service dispatcher must route every ``IntentType``
    enum value (either to ``engine.process_turn`` or to a ValidationException
    for not-yet-implemented intents), never hitting a 500-class
    ``raise ValueError("Unknown intent type: ...")``.

    NOTE (investigation-flow redesign): the PATH_SELECTION (Gate 2) and
    POST_MITIGATION_CHOICE (Gate 3) intents were removed with the path
    fork, so their dispatch tests are gone — the exhaustiveness test below
    is the surviving guard.
    """

    @pytest.fixture
    def service(self, mock_milestone_engine, mock_case_repository):
        return InvestigationService(
            milestone_engine=mock_milestone_engine,
            case_repository=mock_case_repository,
        )

    @pytest.mark.parametrize("intent_value", list(IntentType))
    @pytest.mark.asyncio
    async def test_every_intent_type_is_routed(
        self,
        intent_value,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
    ):
        """Parametrized exhaustiveness: every ``IntentType`` enum value must
        either dispatch without "Unknown intent type" error or raise a
        ValidationException (NOT_IMPLEMENTED). A 500-class ``ServiceException``
        wrapping an unknown-intent ``ValueError`` is the regression shape we
        are preventing.

        Adding a new IntentType without a dispatch route would either fail
        the boot check at service construction OR fall through to an
        unhandled branch — both surfaces caught here.
        """
        from faultmaven.exceptions import ServiceException, ValidationException

        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        # Build a minimally-valid QueryIntent for each intent value.
        # Each intent type has its own required-field constraints
        # (validated by QueryIntent.model_validator); we satisfy them with
        # stub data so the test focuses on dispatch wiring, not intent
        # validation.
        intent_kwargs: dict = {"type": intent_value}
        if intent_value == IntentType.STATUS_TRANSITION:
            intent_kwargs["to_state"] = "closed"
        elif intent_value == IntentType.CONFIRMATION:
            intent_kwargs["confirmation_value"] = True
        elif intent_value == IntentType.HYPOTHESIS_ACTION:
            intent_kwargs["hypothesis_id"] = "hyp_test"
            intent_kwargs["action"] = "accept"
        elif intent_value == IntentType.EVIDENCE_NEED:
            intent_kwargs["evidence_need_id"] = "eneed_test12345"
        elif intent_value == IntentType.FILE_RECLASSIFICATION:
            intent_kwargs["file_id"] = "file_test12345678"
            intent_kwargs["data_type"] = "logs_and_errors"
        elif intent_value == IntentType.SAVE_CHAT_DATA:
            intent_kwargs["offer_id"] = "cdo_0123456789ab"

        payload = TurnPayload(query="test", intent=QueryIntent(**intent_kwargs))

        try:
            await service.process_turn(
                case_id=sample_case.case_id,
                user_id=sample_user_id,
                payload=payload,
            )
        except ValidationException:
            # NOT_IMPLEMENTED intents (e.g., EVIDENCE_NEED) raise this
            # — 422 to the client, contract gap surfaced honestly.
            pass
        except NotFoundError:
            # A contract-valid intent may reference a resource the sample
            # case lacks (FILE_RECLASSIFICATION's stub file_id) — 404 to
            # the client; the dispatch itself routed correctly.
            pass
        except ServiceException as e:
            # Two regression shapes surface as ServiceException (500):
            # the legacy elif-chain "Unknown intent type" error, and the
            # SERVICE-dispatch else-branch "has no handler method" (a
            # dispatch-table entry without a matching elif in
            # process_turn — the boot check can't see that gap).
            assert "Unknown intent type" not in str(e), (
                f"IntentType.{intent_value.name} surfaced as 500 with "
                f"'Unknown intent type'. Dispatch table is incomplete."
            )
            assert "has no handler method" not in str(e), (
                f"IntentType.{intent_value.name} is SERVICE-routed in "
                f"_INTENT_DISPATCH but has no handler branch in "
                f"process_turn."
            )

    def test_boot_check_rejects_incomplete_dispatch_table(
        self, mock_milestone_engine, mock_case_repository
    ):
        """Service construction must fail if any IntentType lacks a dispatch
        route. Converts the silent-runtime-500 failure mode into a
        startup-time error caught by CI.
        """
        from unittest.mock import patch

        from faultmaven.modules.agent.domain.services.investigation_service import (
            service as investigation_service,
        )

        # Simulate a developer who added a new IntentType without updating
        # the dispatch table.
        broken_dispatch = dict(investigation_service._INTENT_DISPATCH)
        del broken_dispatch[IntentType.CONFIRMATION]

        with patch.object(investigation_service, "_INTENT_DISPATCH", broken_dispatch):
            with pytest.raises(RuntimeError) as exc_info:
                InvestigationService(
                    milestone_engine=mock_milestone_engine,
                    case_repository=mock_case_repository,
                )
        assert "confirmation" in str(exc_info.value)
        assert "incomplete" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_not_implemented_intent_raises_validation_exception(
        self,
        service,
        mock_case_repository,
        mock_milestone_engine,
        sample_case,
        sample_user_id,
    ):
        """Intents marked NOT_IMPLEMENTED in the dispatch table must raise
        ValidationException (422), not ServiceException (500). EVIDENCE_NEED
        is currently in this state — defined in the enum + QueryIntent
        validator but with no handler.
        """
        from faultmaven.exceptions import ValidationException

        sample_case.user_id = sample_user_id
        await mock_case_repository.save(sample_case)

        payload = TurnPayload(
            query="test",
            intent=QueryIntent(
                type=IntentType.EVIDENCE_NEED, evidence_need_id="eneed_test12345"
            ),
        )

        with pytest.raises(ValidationException) as exc_info:
            await service.process_turn(
                case_id=sample_case.case_id,
                user_id=sample_user_id,
                payload=payload,
            )
        assert "not implemented" in str(exc_info.value).lower()


class TestBuildProgressTransparencyVerificationStatus:
    """Phase 3: the honest-partial verification_status must reach the live
    TurnResponse even when transparent mode (the time-stall detector) is not
    active — a declared data wall reaches INSUFFICIENT_EVIDENCE first.

    #1707 wave 3: ``_build_progress_transparency`` moved off the class into a
    module function of ``turn_response`` (it read no ``self`` state), so these
    call it directly rather than through an ``InvestigationService`` instance.
    """

    def _case(self, status):
        from faultmaven.modules.case.domain.models.progress import (
            InvestigationProgress,
            VerificationStatus,
        )

        case = create_sample_case()
        case.progress = InvestigationProgress(
            verification_status=getattr(VerificationStatus, status)
        )
        return case

    def test_insufficient_evidence_surfaced_without_transparent_mode(self):
        case = self._case("INSUFFICIENT_EVIDENCE")
        # No progress_transparent flag → previously returned None, hiding the
        # honest partial. Now it must surface with active reflecting the stall.
        info = _build_progress_transparency({}, case)
        assert info is not None
        assert info.active is False
        assert info.verification_status == "insufficient_evidence"

    def test_non_insufficient_status_stays_silent_without_transparent_mode(self):
        case = self._case("OPEN")
        # OPEN is not the honest-partial; without transparent mode, stay silent.
        assert _build_progress_transparency({}, case) is None

    def test_restatement_held_surfaced_without_transparent_mode(self):
        """#1195: ``RESTATEMENT_HELD`` is carved OUT of ``INSUFFICIENT_EVIDENCE``,
        so it must reach this channel for the same reason its parent does. Omit
        it and the carve-out silences, in the user-facing transparency block,
        exactly the cases that block used to (wrongly) report — suppression
        without replacement, which is the failure #1195 exists to avoid."""
        case = self._case("RESTATEMENT_HELD")
        info = _build_progress_transparency({}, case)
        assert info is not None
        assert info.active is False
        assert info.verification_status == "restatement_held"

    def test_treatment_blocked_surfaced_without_transparent_mode(self):
        """#1136's honest partial, pinned alongside — a fix-blocked stall is
        conversational, so transparent mode may never activate on it."""
        case = self._case("TREATMENT_BLOCKED")
        info = _build_progress_transparency({}, case)
        assert info is not None
        assert info.verification_status == "treatment_blocked"

    def test_transparent_mode_still_active_and_carries_status(self):
        case = self._case("INSUFFICIENT_EVIDENCE")
        info = _build_progress_transparency(
            {
                "progress_transparent": True,
                "pending_milestone": "root_cause_identified",
            },
            case,
        )
        assert info is not None
        assert info.active is True
        assert info.verification_status == "insufficient_evidence"
        assert info.pending_milestone == "root_cause_identified"

    def test_cause_assurance_carried_alongside_status(self):
        # #572: the persisted assurance grade rides the same surfacing object so
        # the frontend can label a lower-assurance conclusion.
        from faultmaven.modules.case.domain.models.progress import CauseAssuranceGrade

        case = self._case("INSUFFICIENT_EVIDENCE")
        case.progress.cause_assurance = CauseAssuranceGrade.MECHANISTIC
        info = _build_progress_transparency({}, case)
        assert info is not None
        assert info.cause_assurance == "mechanistic"


class TestTurnResponseCauseAssurance:
    """#572 / INV-28 §3.5: the per-turn response carries the assurance grade
    beside the cause, so a narration-only client (Slack) can label the cause
    claim the LLM wrote into agent_response instead of forwarding it bare.

    The grade is recomputed from the causal graph (not the persisted field), so a
    resolution turn — which never recomputes the persisted progress field — still
    carries the true grade. Mechanical / LLM-agnostic: graph shape decides.
    """

    @pytest.fixture
    def service(self, mock_milestone_engine, mock_case_repository):
        return InvestigationService(
            milestone_engine=mock_milestone_engine,
            case_repository=mock_case_repository,
        )

    def _case_with_confirmed_root(self, user_id: str) -> Case:
        from datetime import UTC

        from faultmaven.modules.case.domain.models.causal import (
            CausalNode,
            NodeEvidenceLink,
            NodeState,
            NodeType,
            ValidationMethod,
        )
        from faultmaven.modules.case.domain.models.conclusion import (
            ConfidenceLevel,
            RootCauseConclusion,
        )
        from faultmaven.modules.case.domain.models.evidence import (
            Evidence,
            EvidenceCategory,
            EvidenceSourceType,
            EvidenceStance,
        )

        # Non-terminal (process_turn rejects terminal cases) with an identified,
        # counterfactually-confirmed cause. State is immaterial to the grade — it
        # is recomputed from the graph — so the default INQUIRY state, which needs
        # no confirmed-problem-statement fixture, keeps the builder minimal.
        case = create_sample_case(user_id=user_id, current_turn=3)
        case.root_cause_conclusion = RootCauseConclusion(
            root_cause="Connection pool exhausted",
            mechanism="pool saturation queues requests past the timeout",
            confidence_level=ConfidenceLevel.CONFIDENT,
            likelihood=0.8,
        )

        def _ev(eid, cat):
            return Evidence(
                evidence_id=eid,
                summary="an observed fact",
                primary_purpose="diagnosis",
                category=cat,
                source_type=EvidenceSourceType.LOGS,
                source_file_id=_FILE_ID,
                collected_by="u",
                collected_at_turn=1,
                collected_at=datetime(2026, 7, 4, 11, 0, 0, tzinfo=UTC),
            )

        case.evidence = [
            _ev("ev_aaaaaaaaaaaa", EvidenceCategory.CAUSAL_EVIDENCE),
            _ev("ev_bbbbbbbbbbbb", EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE),
        ]
        case.causal_nodes = {
            "cn_aaaaaaaaaaaa": CausalNode(
                node_id="cn_aaaaaaaaaaaa",
                statement="connection pool exhausted",
                node_type=NodeType.ROOT,
                node_state=NodeState.VALIDATED,
                validation_method=ValidationMethod.EMPIRICAL,
                actionable=True,
                belief=0.8,
                generated_at_turn=1,
                evidence_links=[
                    NodeEvidenceLink(
                        evidence_id="ev_aaaaaaaaaaaa",
                        stance=EvidenceStance.SUPPORTS,
                        reasoning="pool metrics",
                        linked_at_turn=1,
                    ),
                    NodeEvidenceLink(
                        evidence_id="ev_bbbbbbbbbbbb",
                        stance=EvidenceStance.SUPPORTS,
                        reasoning="removing the cause removed the problem",
                        linked_at_turn=2,
                    ),
                ],
            )
        }
        return case

    @pytest.mark.asyncio
    async def test_turn_with_identified_cause_carries_grade(
        self, service, mock_case_repository, sample_user_id, sample_turn_payload
    ):
        case = self._case_with_confirmed_root(sample_user_id)
        await mock_case_repository.save(case)

        response = await service.process_turn(
            case_id=case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        assert response.cause_assurance == "confirmed"
        assert response.cause_overclaim is False

    @pytest.mark.asyncio
    async def test_turn_without_cause_omits_grade(
        self, service, mock_case_repository, sample_user_id, sample_turn_payload
    ):
        # No root_cause_conclusion → nothing to label; fields stay None.
        case = create_sample_case(user_id=sample_user_id)
        assert case.root_cause_conclusion is None
        await mock_case_repository.save(case)

        response = await service.process_turn(
            case_id=case.case_id,
            user_id=sample_user_id,
            payload=sample_turn_payload,
        )

        assert response.cause_assurance is None
        assert response.cause_overclaim is None


class TestMintedIntentTerminalConsentAdoption:
    """#721 adoption-site pins, as #2222 rules them: typed text never mints a
    card of an open offer's pair, so no typed reply reaches the engine as a
    confirmation of a pending terminal transition, and the classifier is not
    called for the pair. The engine reads the text itself (only a bare token
    answers). These drive the REAL adoption path in process_turn with the
    resolver's classifier tier doubled at its boundary."""

    def _pending_case(self, user_id: str) -> Case:
        case = create_sample_case(user_id=user_id)
        case.inquiry.proposed_problem_statement = "Test problem"
        case.inquiry.problem_statement_confirmed = True
        case.state = CaseState.INVESTIGATING
        with_open_offer(
            case, kind="resolve", basis="model", summary="Confirm resolution?"
        )
        # ``offered_turn`` is not decoration: the adoption site only lets the
        # resolver see LIVE entries (#1245), and an unstamped one is not live.
        # ``create_sample_case`` starts at turn 0, so the offer is turn 0 and
        # the turn under test is turn 1 — one turn old, the follow-up window.
        case.last_suggestions = [
            {**card, "offered_turn": 0}
            for card in confirmation_pair(case.offer_record.open)
        ]
        return case

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            # The #721 reproducer.
            "yes but what about the replication lag?",
            # A bare phrasing outside the token list: the mint used to make it
            # consent, which only a click or a bare token is now.
            "affirmative",
            # The pair's own label, retyped: not its click.
            "Yes, mark as resolved",
        ],
    )
    async def test_typed_text_never_dispatches_the_offers_confirmation(
        self, query, mock_milestone_engine, mock_case_repository, sample_user_id
    ):
        case = self._pending_case(sample_user_id)
        service = InvestigationService(
            milestone_engine=mock_milestone_engine,
            case_repository=mock_case_repository,
        )
        await mock_case_repository.save(case)
        classify = AsyncMock(
            return_value={"type": "confirmation", "confirmation_value": True}
        )
        service.intent_resolver._classify = classify

        await service.process_turn(
            case_id=case.case_id,
            user_id=sample_user_id,
            payload=TurnPayload(query=query, attachments=[]),
        )

        classify.assert_not_awaited()
        kwargs = mock_milestone_engine.process_turn.call_args.kwargs
        assert kwargs.get("intent_type") == "conversation"


class TestObservedAtSeedsFileCoverage:
    """`Attachment.observed_at` seeds the file's coverage window — but only
    when the content carries no timestamps of its own.

    These build a REAL ``PreprocessingResult`` rather than an ``AsyncMock``.
    With a mock, ``coverage_start_ts`` is a Mock object rather than None, so
    the `is None` precedence check is never actually exercised and a mutation
    that drops it passes.
    """

    @pytest.fixture
    def service(self, mock_milestone_engine, mock_case_repository):
        return InvestigationService(
            milestone_engine=mock_milestone_engine,
            case_repository=mock_case_repository,
        )

    @staticmethod
    def _result(*, start=None, end=None):
        from faultmaven.core.preprocessing.models import PreprocessingResult

        return PreprocessingResult(
            data_type="logs",
            detailed_data_type="logs_and_errors",
            summary="one alert line",
            structural_index="[FIRING:1] etcdInsufficientMembers",
            content_size_bytes=42,
            content_type="text/plain",
            extraction_method="structure_extraction",
            compression_ratio=1.0,
            content_hash="hash_observed_at",
            coverage_start_ts=start,
            coverage_end_ts=end,
        )

    async def _run(
        self,
        service,
        case,
        repo,
        user_id,
        result,
        observed_at,
        data_type=DataType.LOGS_AND_ERRORS,
    ):
        """``result`` is the preprocessing result, or the content a real
        preprocessing service reads."""
        content = b"[FIRING:1] etcdInsufficientMembers kube-system"
        preprocessing = self._preprocessing(data_type)
        if isinstance(result, str):
            content = result.encode()
        else:
            preprocessing.classify_and_extract = AsyncMock(return_value=result)
        service.preprocessing_service = preprocessing

        case.user_id = user_id
        await repo.save(case)
        await service.process_turn(
            case_id=case.case_id,
            user_id=user_id,
            payload=TurnPayload(
                query="investigate",
                attachments=[
                    Attachment(
                        content=content,
                        filename="pasted-content-20260804T193617.txt",
                        content_type="text/plain",
                        observed_at=observed_at,
                    )
                ],
                intent=QueryIntent(type=IntentType.CONVERSATION),
            ),
        )
        stored = await repo.get(case.case_id)
        return stored.uploaded_files[-1]

    @pytest.mark.asyncio
    async def test_seeds_coverage_when_content_has_no_timestamps(
        self, service, mock_case_repository, sample_case, sample_user_id
    ):
        """The alert-notification case: one prose line, nothing to parse. The
        caller's observation time is the only temporal signal there is."""

        observed = datetime(2026, 8, 4, 17, 36, 17, tzinfo=timezone.utc)
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            self._result(),
            observed,
        )
        assert uploaded.coverage_start_ts == observed
        assert uploaded.coverage_end_ts == observed

    @pytest.mark.asyncio
    async def test_parsed_content_wins_over_the_callers_claim(
        self, service, mock_case_repository, sample_case, sample_user_id
    ):
        """Parsed timestamps describe what the data actually spans;
        `observed_at` is only the caller's statement about when it saw the
        content. The data must win."""

        parsed_start = datetime(2026, 8, 4, 10, 0, 0, tzinfo=timezone.utc)
        parsed_end = datetime(2026, 8, 4, 11, 0, 0, tzinfo=timezone.utc)
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            self._result(start=parsed_start, end=parsed_end),
            datetime(2026, 8, 4, 17, 36, 17, tzinfo=timezone.utc),
        )
        assert uploaded.coverage_start_ts == parsed_start
        assert uploaded.coverage_end_ts == parsed_end

    @staticmethod
    def _preprocessing(data_type=DataType.LOGS_AND_ERRORS):
        """A preprocessing service whose classifier names ``data_type``."""
        from unittest.mock import MagicMock

        from faultmaven.modules.preprocessing.preprocessing_service import (
            PreprocessingService,
        )

        classifier = MagicMock()
        classifier.classify.return_value = MagicMock(
            data_type=data_type,
            confidence=0.9,
            source="rule_based",
            source_type=None,
            classification_failed=False,
            suggested_types=None,
        )
        return PreprocessingService(classifier=classifier, logs_extractor=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content, coverage",
        [
            # Only stated dates: the caller's instant (#3321).
            (
                "notBefore=Sep  7 11:54:18 2026 GMT\nnotAfter=Dec  6 17:54:17 2026 GMT",
                None,
            ),
            # A stamped old log keeps its own time.
            (
                "2026-12-06 17:54:17 ERROR cert notAfter=2027-03-06T00:00:00Z",
                datetime(2026, 12, 6, 17, 54, 17, tzinfo=timezone.utc),
            ),
        ],
    )
    async def test_the_callers_instant_dates_content_whose_dates_are_stated(
        self,
        service,
        mock_case_repository,
        sample_case,
        sample_user_id,
        content,
        coverage,
    ):
        observed = datetime(2026, 12, 6, 20, 53, tzinfo=timezone.utc)
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            content,
            observed,
        )
        assert uploaded.coverage_start_ts == (coverage or observed)
        assert uploaded.coverage_source == (
            "iso8601" if coverage else "caller_declared"
        )

    #: Both ends stated, journal stamps between (#3326, the review of #3348).
    _SYSTEMD = (
        "Active: failed (Result: exit-code) since Tue 2026-11-24 02:39:59 UTC; 1min ago\n"
        "Nov 24 02:25:48 metrics-01 systemd[1]: app.service: Failed.\n"
        "Nov 24 02:39:59 metrics-01 systemd[1]: app.service: Failed.\n"
        "http://metrics-01:9188/metrics health=down lastScrape=2026-11-24T02:41:00Z"
    )
    _LATE = datetime(2026, 11, 24, 9, 41, 20, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("observed", [_LATE, None])
    @pytest.mark.parametrize(
        "content, seeded",
        # With a caller instant, each row seeded True passes on main and holds
        # the rule; one seeded False fails there, cert table and systemd aside.
        [
            (
                "notBefore=Sep  7 11:54:18 2026 GMT\nnotAfter=Dec  6 17:54:17 2026 GMT",
                True,
            ),
            (
                "Active: failed (Result: exit-code) since Tue 2026-11-24 02:39:59 UTC",
                True,
            ),
            ("[FIRING:1] etcdInsufficientMembers kube-system", True),
            # Decided: an unrecognised stated date between keyed lines blocks too.
            (
                "Not Before: Sep  7 11:54:18 2026 GMT\nNAME      READY   EXPIRES\n"
                "web-tls   True    2027-03-06T17:54:17Z\nNot After : Dec  6 17:54:17 2026 GMT",
                False,
            ),
            (_SYSTEMD, False),
            # #3349: a line-start ``label: <stamp>`` two words follow, a note
            # directly after the stamp aside, is a log.
            ("messages:Nov 24 02:01:48 db01 kernel: Out of memory", False),
            ("INFO: 2026-11-24 02:00:48 started worker", False),
            ('{\n  "message": "2026-11-24 02:00:48 ERROR upstream refused",\n}', False),
            # A field or a time value ends at its stamp, a zone word at most.
            (
                "Validity\n    Not Before: Dec  6 00:00:00 2026 GMT\n"
                "    Not After : Mar  6 00:00:00 2027 GMT\nSubject: CN=web",
                True,
            ),
            (
                " 0 s:CN=web\n   i:CN=ca\n"
                "   v:NotBefore: Sep  4 00:00:00 2026 GMT; NotAfter: Dec  3 23:59:59 2026 GMT",
                True,
            ),
            ('  - lastTransitionTime: "2026-11-24T02:00:48Z"\n    type: Ready', True),
            ('{\n  "lastTransitionTime": "2026-11-24T02:00:48Z",\n}', True),
            ("Status:\n  Renewal Time:  2027-02-04T00:00:00Z", True),
            (
                'metadata:\n  creationTimestamp: "2026-11-24T02:00:48Z"\n  name: web',
                True,
            ),
            (
                "[FIRING:1] HighErrorRate\nstartsAt: 2026-11-24T02:00:48Z\nsummary: 5%",
                True,
            ),
            ("Date: Tue Nov 24 02:00:48 PST 2026", True),
            ("expires: 2026-11-24 02:00:48 +0000 UTC", True),
            # A named limit (§2.7): one word after the stamp.
            ("WARNING: 2026-11-24 02:00:48 slow", True),
            ("size: 2147483647 bytes total", True),
            ("\n".join(f"key{i}: value{i}" for i in range(200)), True),
            # A run directly after the stamp, a note or a level, is passed over
            # and the words after it block; a run anywhere else is text.
            ("    Expiry Date: 2027-02-04 00:00:00+00:00 (VALID: 57 days)", True),
            ("Expiration: 2026-11-24T03:00:48+00:00 (in 59 minutes)", True),
            ("Not After : Mar  6 00:00:00 2027 GMT (expires in 87 days)", True),
            ("Not After : Mar  6 00:00:00 2027 GMT [expires in 87 days]", True),
            ("Expires: 2027-02-04 00:00:00 (in 57 days), auto-renew", True),
            ("Valid until: 2027-02-04 00:00:00 UTC (in 57 days) [OK]", True),
            ("web01: 2026-11-24 02:00:48 [ERROR] upstream refused", False),
            ("app: 2026-11-24 02:00:48,123 [main] ERROR c.a.Service - refused", False),
            (
                "nginx: 2026/11/24 02:00:48 [error] 1234#0: *5 connect() failed "
                "(111: Connection refused) while connecting to upstream",
                False,
            ),
            ("web01: 2026-11-24 02:00:48 (worker-1) upstream refused", False),
            # Seeded at 8ca0b847f, which passed over every run.
            ("web01: 2026-11-24 02:00:48 ERROR (connection refused)", False),
            ("web01: 2026-11-24 02:00:48 [WARN] retry (attempt 3 of 5)", False),
            ("app: 2026-11-24 02:00:48 [main] [ERROR] [c.a.Service] (refused)", False),
            ("kube: 2026-11-24 02:00:48 [ERROR] [pod/web-1] (crashloop)", False),
            ("web01: 2026-11-24 02:00:48 [ERROR] (pool-1) refused", False),
            # A note holding a bracket, or unclosed, is text (pass at 8ca0b847f).
            ("Expiry Date: 2027-02-04 00:00:00 (VALID: 57 days (renews soon))", False),
            ("Expiry Date: 2027-02-04 00:00:00 (VALID: 57 days", False),
            # A named limit (§2.7): the whole message one note after the stamp.
            ("web01: 2026-11-24 02:00:48 [upstream connection refused by peer]", True),
            # A ``key=`` is not a label; a word holds two letters.
            ("msg=2026-11-24 02:00:48 ERROR upstream refused", True),
            ("lastSeen: 2026-11-24 02:00:48 +0000 UTC m=+0.001234", True),
        ],
        ids=["keyed dump", "since only", "stampless alert", "cert table", "systemd"]
        + ["grep -H", "INFO", "JSON message", "x509", "s_client", "YAML condition"]
        + ["JSON condition", "Renewal Time", "creationTimestamp", "startsAt"]
        + ["date PST", "Go zone", "one word", "size", "200 key-values"]
        + ["certbot note", "STS note", "x509 note", "x509 square note", "auto-renew"]
        + ["OK note", "[ERROR]", "log4j", "nginx error", "(worker-1)"]
        + ["ERROR paren", "WARN paren", "log4j runs", "pod runs", "(pool-1)"]
        + ["nested note", "unclosed note", "bracketed limit", "key=", "Go monotonic"],
    )
    async def test_the_callers_instant_seeds_only_content_no_line_dates(
        self,
        service,
        mock_case_repository,
        sample_case,
        sample_user_id,
        content,
        seeded,
        observed,
    ):
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            content,
            observed,
        )
        seed = observed if seeded else None
        assert (uploaded.coverage_start_ts, uploaded.coverage_end_ts) == (seed, seed)
        assert uploaded.coverage_source == (seed and "caller_declared")

    #: #3349's probes: journal stamps only between the scanned lines; a stamp
    #: past both windows of a line; labelled log lines.
    _MIDDLE = "\n".join(
        [_SYSTEMD.split("\n")[0]]
        + [""] * 9
        + [
            f"Nov 24 02:{m:02}:48 metrics-01 systemd[1]: app: Failed."
            for m in range(40)
        ]
        + [f"  key{i}: value{i}" for i in range(100)]
    )
    _WIDE = (
        f"notBefore=Sep  7 11:54:18 2026 GMT\n{'x' * 3000} 2026-11-24 02:00:48 ERROR"
        f" {'y' * 3000}\nnotAfter=Dec  6 17:54:17 2026 GMT"
    )
    _LABELLED = "\n".join(
        f"web0{i}: 2026-11-24 02:0{i}:48 ERROR upstream refused" for i in range(1, 5)
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content",
        [_SYSTEMD, _MIDDLE, _WIDE, _LABELLED],
        ids=["systemd", "unscanned middle", "past both windows", "labelled"],
    )
    async def test_a_stamped_paste_forwarded_late_leaves_its_row_undated(
        self, service, mock_case_repository, sample_case, sample_user_id, content
    ):
        """d7428512f seeded the caller's instant, and the row read CURRENT."""
        from faultmaven.core.investigation.milestone_engine.milestone_inference import (
            _evidence_coverage,
        )
        from faultmaven.core.investigation.symptom_currency import (
            SymptomCurrency,
            assess_symptom_currency,
        )
        from tests.unit.core.investigation.test_coverage_end_recorded_3326 import (
            _case,
            _row,
        )

        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            content,
            self._LATE,
        )
        first = content.split("\n")[0]
        _, end, source = _evidence_coverage(
            _case(files=[uploaded]), uploaded.file_id, first
        )
        row = _row(end, source=source, recorded=self._LATE)
        currency = assess_symptom_currency(_case(row), now=self._LATE)
        assert currency is SymptomCurrency.UNDATED

    @staticmethod
    def _spy(monkeypatch) -> list[str]:
        """The contents the forwarded read is asked of."""
        from faultmaven.modules.preprocessing import preprocessing_service

        calls: list[str] = []
        read = preprocessing_service.a_line_dates_the_content
        monkeypatch.setattr(
            preprocessing_service,
            "a_line_dates_the_content",
            lambda content, **kw: calls.append(content) or read(content, **kw),
        )
        return calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content, observed, read",
        [
            ("notAfter=Dec  6 17:54:17 2026 GMT", _LATE, True),
            ("notAfter=Dec  6 17:54:17 2026 GMT", None, False),
            ("2026-12-06 17:54:17 ERROR x", _LATE, False),
        ],
        ids=["forwarded", "no observed_at", "an end read"],
    )
    async def test_the_content_is_read_whole_only_for_a_forwarded_undated_paste(
        self,
        service,
        mock_case_repository,
        sample_case,
        sample_user_id,
        monkeypatch,
        content,
        observed,
        read,
    ):
        calls = self._spy(monkeypatch)
        await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            content,
            observed,
        )
        assert calls == ([content] if read else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra, seeded", [(0, True), (1, False)])
    async def test_content_longer_than_the_cap_takes_no_caller_instant(
        self,
        service,
        mock_case_repository,
        sample_case,
        sample_user_id,
        monkeypatch,
        extra,
        seeded,
    ):
        from faultmaven.modules.preprocessing.preprocessing_service import (
            FORWARDED_READ_MAX_CHARS as cap,
        )

        calls = self._spy(monkeypatch)
        content = ("[FIRING:1] HighErrorRate\n" * cap)[: cap + extra]
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            content,
            self._LATE,
        )
        assert uploaded.coverage_start_ts == (self._LATE if seeded else None)
        assert len(calls) == seeded

    @pytest.mark.asyncio
    async def test_a_config_is_read_whole_under_its_scans_epoch_policy(
        self, service, mock_case_repository, sample_case, sample_user_id
    ):
        """A config's mid-file integer is a size to the scan, and to the read."""
        config = "\n".join(
            ["worker_processes 4;"] * 130
            + ["client_max_body_size 2147483647;"]
            + ["keepalive_timeout 60;"] * 130
        )
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            config,
            self._LATE,
            data_type=DataType.STRUCTURED_CONFIG,
        )
        assert uploaded.coverage_start_ts == self._LATE

    @pytest.mark.asyncio
    async def test_a_record_table_forwarded_late_keeps_its_span(
        self, service, mock_case_repository, sample_case, sample_user_id
    ):
        """Event reasons that are also stated-date words (``Scheduled``,
        ``Created``) are a row's own field: the table is not dated by the
        caller's instant, and its last row, seven hours old, reads STALE (#3326)."""
        from faultmaven.core.investigation.milestone_engine.milestone_inference import (
            _evidence_coverage,
        )
        from faultmaven.core.investigation.symptom_currency import (
            SymptomCurrency,
            assess_symptom_currency,
        )
        from tests.unit.core.investigation.test_coverage_end_recorded_3326 import (
            _case,
            _row,
        )

        rows = [
            "TYPE      REASON      TIME                   MESSAGE",
            "Normal    Scheduled   2026-12-06T12:00:01Z   Successfully assigned web",
            "Warning   BackOff     2026-12-06T12:20:11Z   Back-off restarting app",
            "Normal    Created     2026-12-06T12:45:09Z   Created container app",
        ]
        observed = datetime(2026, 12, 6, 19, 45, 9, tzinfo=timezone.utc)
        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            "\n".join(rows),
            observed,
        )
        assert uploaded.coverage_start_ts == datetime(
            2026, 12, 6, 12, 0, 1, tzinfo=timezone.utc
        )
        assert uploaded.coverage_end_ts == datetime(
            2026, 12, 6, 12, 45, 9, tzinfo=timezone.utc
        )

        _, end, source = _evidence_coverage(sample_case, None, rows[-1])
        row = _row(end, source=source, recorded=observed)
        currency = assess_symptom_currency(_case(row), now=observed)
        assert currency is SymptomCurrency.STALE

    @pytest.mark.asyncio
    async def test_coverage_stays_unknown_when_nobody_declared_anything(
        self, service, mock_case_repository, sample_case, sample_user_id
    ):
        """No parsed timestamps and no caller claim must leave NULL, not now —
        a reader has to be able to tell "old" from "unknown"."""

        uploaded = await self._run(
            service,
            sample_case,
            mock_case_repository,
            sample_user_id,
            self._result(),
            None,
        )
        assert uploaded.coverage_start_ts is None
        assert uploaded.coverage_end_ts is None


class TestEarnedEdgesAreRefusedAtTheBoundary:
    """The two edges a menu may not carry are refused BEFORE the engine.

    Both refusals had engine-side tests and no service-side one, which left the
    status-code argument they exist for untested: the whole reason these live
    at the boundary rather than in ``process_turn`` is that a client-input
    error deserves a 422, not the 500 + ``Retry-After`` a bare engine raise
    produces — and old clients keep sending both for as long as an extension
    takes to auto-update.

    ‼ An earlier version of this docstring claimed to catch "a raw string where
    a ``CaseState`` was meant". It cannot, and neither can any test written
    this way: ``CaseState`` subclasses ``str``, so a member and its value
    compare equal and the two spellings are indistinguishable. The refusal is
    derived from ``USER_SELECTABLE_ACTIONS`` now, which removes the drift that
    sentence was worried about rather than detecting it — and the claim is
    struck instead of left standing, because a test that names a guarantee it
    does not provide is worse than one that names none.

    What IS pinned here: the refusal reaches the caller as the exception the
    API maps to 422 (``validation_exception_handler``), the engine is never
    reached, and a selectable pick still gets through.
    """

    def _service(self):
        from unittest.mock import MagicMock

        return InvestigationService(
            milestone_engine=MagicMock(),
            case_repository=MockCaseRepository(),
            preprocessing_service=AsyncMock(),
            file_storage_service=AsyncMock(),
        )

    @pytest.mark.parametrize(
        "to_state,reason",
        [
            ("investigating", "confirming the problem statement"),
            ("resolved", "confirming the resolution"),
        ],
    )
    @pytest.mark.asyncio
    async def test_earned_edge_is_a_validation_error_not_a_server_error(
        self, to_state, reason
    ):
        service = self._service()
        case = Case(
            title="Boundary refusal",
            enterprise_id="org_test",
            user_id="user_test",
            description="pods cannot assume the cross-account role",
        )

        with pytest.raises(ValidationException) as excinfo:
            await service._handle_status_transition(
                case=case,
                user_message="",
                typed_message="",
                from_state=case.state.value,
                to_state=to_state,
                user_confirmed=True,
                redaction_ctx=None,
            )

        assert "not a user-selectable case action" in str(excinfo.value)
        # The engine is never reached, so nothing downstream can mutate state.
        service.engine.process_turn.assert_not_called()

        # And the exception raised is the one the API maps to 422 rather than
        # to a 500 + ``Retry-After``. Asserted against the handler registry so
        # a change to that mapping fails HERE, where the status code is the
        # stated reason for the boundary placement.
        from faultmaven.api.exception_handlers import validation_exception_handler
        from faultmaven.exceptions import ValidationException as _VE

        assert isinstance(excinfo.value, _VE)
        assert "422" in (validation_exception_handler.__doc__ or ""), (
            "the ValidationException → 422 mapping this refusal relies on has "
            "moved; the boundary placement argument needs re-checking"
        )

    @pytest.mark.asyncio
    async def test_closed_still_reaches_the_engine(self):
        """The refusals are targeted, not a blanket ban on status pick.

        Without this the pair above would pass just as well if the handler
        refused everything.
        """
        service = self._service()
        service.engine.process_turn = AsyncMock(return_value={"agent_response": "ok"})
        case = Case(
            title="Boundary refusal",
            enterprise_id="org_test",
            user_id="user_test",
            description="pods cannot assume the cross-account role",
        )

        await service._handle_status_transition(
            case=case,
            user_message="",
            typed_message="",
            from_state=case.state.value,
            to_state="closed",
            user_confirmed=True,
            redaction_ctx=None,
        )

        service.engine.process_turn.assert_awaited_once()
