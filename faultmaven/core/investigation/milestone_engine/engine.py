"""MilestoneEngine: process_turn and the investigation-turn state machine."""

import asyncio
import logging
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

# Module initialization
logger = logging.getLogger(__name__)


from faultmaven.core.investigation.chat_data import (
    TURN_METADATA_CHAT_DATA_OFFER,
    mint_chat_data_offer,
)
from faultmaven.core.investigation.hypothesis_manager import create_hypothesis_manager
from faultmaven.core.investigation.kb_push import TURN_METADATA_KB_PROMPTED
from faultmaven.core.investigation.kb_question import (
    KB_QUESTION_INTENT_KEY,
    KbLookup,
    kb_question_of,
)
from faultmaven.core.investigation.lifecycle_metrics import (
    inquiry_handshake_deferred_total,
)
from faultmaven.core.investigation.llm_error_handler import LLMErrorHandler
from faultmaven.core.investigation.milestone_engine.dependencies import (
    EngineDeps,
    resolve_da_target,
    turn_routing,
)
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.core.investigation.milestone_engine.hypothesis_updates import (
    _apply_hypothesis_action_intent,
)
from faultmaven.core.investigation.milestone_engine.kb_prefetch import (
    KbPrefetcher,
    drop_context_not_for,
    inquiry_symptom_query,
)
from faultmaven.core.investigation.milestone_engine.kb_question_lookup import (
    look_up_kb_question,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    ResponseApplier,
)
from faultmaven.core.investigation.milestone_engine.runbook_creation import (
    RunbookCreator,
)
from faultmaven.core.investigation.milestone_engine.terminal_turns import (
    TerminalTurnHandler,
)
from faultmaven.core.investigation.milestone_engine.transition_consent import (
    gate1_bare_consent,
    gate1_offer_key,
    offer_click_refusal,
    pending_gate_verdict,
)
from faultmaven.core.investigation.milestone_engine.transition_turns import (
    _close_on_explicit_intent,
    _confirm_pending_transition,
    _decline_bare_reply,
    _refuse_offer_click,
    _represent_pending_transition,
    _resolve_on_reopen_chip,
)
from faultmaven.core.investigation.milestone_engine.transitions import TransitionManager
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _apply_turn_response,
    drop_unrendered_tokens,
)
from faultmaven.core.investigation.milestone_engine.turn_commit import TurnCommitPlan
from faultmaven.core.investigation.milestone_engine.turn_completion import (
    _compose_turn_reply,
    _finalize_turn,
)
from faultmaven.core.investigation.milestone_engine.turn_generation import (
    _generate_turn_response,
)
from faultmaven.core.investigation.milestone_engine.turn_records import (
    _report_turn_uploads,
)
from faultmaven.core.investigation.milestone_engine.vectorization import (
    EvidenceVectorizer,
)
from faultmaven.core.investigation.narration.codes import NoticeCode
from faultmaven.core.investigation.offers import answer_offer, open_terminal_offer
from faultmaven.core.investigation.problem_status import (
    cancel_revision,
    decline_revision,
)
from faultmaven.core.investigation.progress_monitor import ProgressMonitor
from faultmaven.core.investigation.prompts.templates.assembly import PromptReport
from faultmaven.core.investigation.state_validator import StateValidator
from faultmaven.core.investigation.terminal_transitions import (
    ClosureReadiness,
    closure_verdict,
    is_question,
    resolve_reopen_admitted,
)
from faultmaven.infrastructure.llm.metering import (
    TurnTokenTracker,
    active_token_tracker,
)
from faultmaven.infrastructure.llm.usage_ledger import (
    capture_attribution,
    flush_turn,
    warn_attribution_error,
)
from faultmaven.infrastructure.security.case_redaction import load_case_redaction
from faultmaven.models.interfaces import IAgentToolRegistry, ILLMProvider
from faultmaven.modules.agent.tools.vectorize_file_tool import VECTORIZED_SYSTEM_MESSAGE
from faultmaven.modules.case.contracts import (
    AnswerKind,
    AnswerVia,
    Case,
    CaseState,
    OfferKind,
    ProblemStatus,
    TurnOutcome,
)
from faultmaven.modules.case.domain.services.case_action_manager import (
    earned_edge_refusal,
)
from faultmaven.modules.knowledge.contracts import IKnowledgeService
from faultmaven.utils.exception_name import exception_log_name

from .affordances import _gate1_is_pending, gate1_statement_is_confirmable
from .stage_gates import _add_system_feedback, apply_held_relief_all, record_decision
from .statement_revision import (
    confirm_revision,
    declined_workarounds,
    revision_offer,
    revision_pending,
    staged_work_summary,
)
from .turn_narration import narrate_turn, outcome_baseline

# =============================================================================
# Evidence Category - Milestone Mapping (Option 2.5: System-Inferred Attribution)
# =============================================================================
#
# This mapping defines which milestones each evidence category can potentially advance.
# Used for automatic milestone attribution via the _infer_milestones() function.
#
# Design Reference:
# - docs/working/MILESTONE-ADVANCEMENT-ANALYSIS.md (Option 2.5)
# - docs/working/DESIGN-DISCUSSION-SUMMARY-2026-02-11.md
#
# Derived from MILESTONE_EVIDENCE_EXPECTATIONS in evidence_processor.py
#
# Three-Tier Logic:
#   Tier 1: MilestoneUpdates drives state (turn-level, LLM specifies)
#   Tier 2: System infers advances_milestones from this map (handles 90% of cases)
#   Tier 3: LLM can override with explicit specification (handles 10% edge cases)


# The pending-transition gate's consumption rule (#1783, ruling (a)). Without
# an LLM turn, it answers with the proposal's buttons, every time and never
# recording a refusal: a consent-shaped reply that is not bare and that
# ``is_substantive_reply`` does not call substantive (the set the gate used to
# execute on); a status-dropdown re-pick of the pending target (#1838); and a
# short (at most this many characters) question-free non-answer ("hm"). It
# NEVER consumes a turn carrying an upload, nor a non-answer longer than this
# or carrying a question mark (``is_question``, #1840) — new evidence, a
# question, an instruction to keep investigating: those withdraw the proposal,
# record no decline (#2222) and are processed as a normal investigation turn,
# so the gate can never swallow them. The same bound
# splits a decline of a CLOSE offer: a bare one is acknowledged without an LLM
# turn (``_decline_bare_reply``), a longer one is processed. A decline of a
# RESOLVE offer is always processed, whatever its length (#2223, ruling (b)).
_PENDING_GATE_SUBSTANTIVE_LEN = 40


def _commit_gate1(case: Case, *, via: str) -> None:
    """Commit Gate 1 (the problem-statement confirmation) on ``case``.

    The one commit section 0c makes, whichever of its two readers decided it:
    a confirmation intent (a click naming the statement shown, or a mint on a
    bare token), or a bare typed consent while Gate 1 is pending, with no
    intent at all (#1841, ruling (b)). One helper, so the two cannot drift.
    ``via`` names the reader, for the log line only.

    There is no path fork (redesign R5): the investigation proceeds
    opportunistically once INVESTIGATING begins. Nothing transitions here: the
    engine runs ``TransitionManager.transition_on_gate1`` after section 0c and
    the turn's INQUIRY KB step, before the prompt is built, so the turn this
    commits on is the first INVESTIGATING turn. It is prompted and answered on
    the investigation schema, and records and verifies from the data submitted
    before the confirmation (#3048). It is never answered on the INQUIRY
    schema, so the statement changes only by a revision the user re-confirms.
    """
    case.inquiry.problem_statement_confirmed = True
    case.inquiry.problem_statement_confirmed_at = datetime.now(UTC)
    logger.info(
        f"Case {case.case_id}: Gate 1 confirmed via {via} "
        f"(transitioning to INVESTIGATING)"
    )


def _rerouted_for_state(
    case: Case,
    intent_data: dict[str, Any] | None,
    attachments: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """``intent_data`` with its ``query_mode`` re-derived for the state the
    prompt is built in (#3048).

    The service applied ``attachment_reroute`` at intake, under INQUIRY. A
    turn the engine moved to INVESTIGATING before the prompt takes the same
    rule again, so a fresh evidence-bearing upload on it drives Directed
    Analysis (#708) as on any INVESTIGATING turn. A copy: the caller's dict
    is not changed. Nothing to re-derive without a ``query_mode`` (a turn the
    service did not classify, a DECIDE click among them) or without an
    evidence-bearing attachment.
    """
    from faultmaven.modules.agent.domain.services.query_classifier import (
        ProcessingMode,
        attachment_reroute,
    )

    mode = (intent_data or {}).get("query_mode")
    if mode not in {m.value for m in ProcessingMode} or not any(
        a.get("evidence_bearing") for a in attachments or []
    ):
        return intent_data
    rerouted = attachment_reroute(case.state, ProcessingMode(mode))
    if rerouted is None:
        return intent_data
    return {**(intent_data or {}), "query_mode": rerouted.value}


# KB pre-fetch (`_prefetch_kb_context`) fetch depth vs. prompt-surface cap.
# Retrieval returns CHUNK-level results, so a single long runbook can occupy
# several of the top-ranked slots. The fetch depth is the RERANKER'S candidate
# pool on the hybrid path: ``hybrid_search`` recalls max(3k, 15) vector and 2k
# keyword candidates for a fetch of k and reranks them, so k decides which
# runbooks can reach the prompt at all, not merely how many are kept.
# Render only the top KB_CONTEXT_MAX_ENTRIES into `case.kb_context`. Lowering
# the depth to the surface cap is a retrieval-quality change, not a cleanup
# (it was sized when a deeper consumer existed; that consumer is gone, the
# pool is what remains).


# =============================================================================
# Tool-loop per-call bound: the estimator (#612, #614)
# =============================================================================


# =============================================================================
# Resolution Summary Helpers
# =============================================================================


# The honest rendering of "the engine holds no established root cause" (#987).
# This state is REAL and legitimate — a case can be stabilized, or resolved
# out-of-band, without the cause ever being established — and before this
# string existed there was no sanctioned way to SAY it, so the recap reached
# for whatever text was lying around and rendered the early-stage placeholder
# ("Investigating potential causes - awaiting hypothesis generation") at the
# most trust-sensitive moment of the case. Naming the state is the fix; the
# placeholder leak was the symptom.


#: one says only "the user was mid-decision when the turn began", which is what
#: the resolution backstop needs to know before opening a competing offer.


# =============================================================================
# Milestone Engine - Main Implementation
# =============================================================================


# The kb_qa relay wrapper, split so the truncation path can protect the tail.
# The SUFFIX is instructions, not prose: the citation format and "return via the
# schema tool, do not reply with plain text". Head-first truncation would delete
# how the model is told to answer, so its length is needed at the truncation
# site as well as at the formatting site.


class MilestoneEngine:
    """
    Data-Driven and Opportunistic Investigation Engine.

    The agent completes milestones opportunistically based on available
    data, rather than following a rigid phase pipeline.

    Responsibilities:
    - Generate prompts based on case status (INQUIRY, INVESTIGATING, RESOLVED)
    - Invoke LLM with appropriate schema
    - Process LLM responses and update case state
    - Track milestone completion and turn progress
    - Automatic status transitions when milestones complete

    Key Design Principles:
    - No phase orchestration - milestones complete when data is available
    - Status-based prompts instead of phase-based
    - Multiple milestones can complete in single turn
    - Repository abstraction for persistence (no direct DB access)
    """

    def __init__(
        self,
        llm_provider: ILLMProvider,
        repository: Any,  # Case repository abstraction (duck typing)
        investigation_tools: IAgentToolRegistry | None,
        knowledge_service: IKnowledgeService | None = None,
        da_target: Any | None = None,
        sanitizer: Any | None = None,
        redis_client: Any | None = None,
        report_service: Any | None = None,
        team_service: Any | None = None,
        share_repository: Any | None = None,
        runbook_kb: Any | None = None,
        conversion_service: Any | None = None,
    ):
        """Initialize milestone engine.

        Args:
            llm_provider: LLM provider implementation (ILLMProvider interface)
            repository: Case repository with save/get methods
            investigation_tools: The investigation tool registry
                (search_file, deep_analysis, etc.) DA turns search evidence
                with during generation. None when no tool is available: every
                turn then takes the tool-less path.
            knowledge_service: Optional knowledge service for KB searches
            da_target: Resolves ``(da_provider, da_model)`` once per turn:
                the dedicated DA provider (``DA_PROVIDER``) and its model, or
                ``(None, None)`` to send through llm_provider. None: always
                the latter.
            sanitizer: DataSanitizer for case-scoped PII redaction.
                When None, PII redaction at the engine level is disabled.
            redis_client: Async Redis client for persisting redaction
                registries across turns. When None, registries are
                in-memory only (consistent within turn).
            report_service: Optional ReportGenerationService that renders the
                terminal summary on a terminal transition. The row commits with
                the turn (#1882); a render failure does not block the
                transition.
            team_service: Optional team-membership resolver used by the KB
                pre-fetch to widen the case's effective DRIVER's KB read
                scope with the driver's team-shared runbooks (ADR-013 §D4;
                ``retrieval_scope.retrieval_principal``). None in
                standalone — the team arm then resolves empty.
            share_repository: Optional ``IShareRepository`` backing that team
                arm. Both degrade gracefully to global ∪ driver-personal.
            runbook_kb: Optional ``RunbookKnowledgeBase`` for terminal-turn
                runbook deduplication, injected explicitly (fm#1030 — the old
                ``hasattr(knowledge_service, "runbook_kb")`` probe was
                permanently False; no such attribute exists on any
                ``IKnowledgeService``). None is legitimate: local dev without
                ChromaDB reaches the dedup site, and
                ``evaluate_runbook_suggestion`` then takes its honest "did not
                run" caveat.
            conversion_service: Optional ``ConversionService`` that turns a
                resolved case into a runbook draft. None when the service is
                unavailable; the runbook paths then report that no draft can
                be created.
        """
        self.deps = EngineDeps(
            llm_provider=llm_provider,
            repository=repository,
            knowledge_service=knowledge_service,
            investigation_tools=investigation_tools,
            da_target=da_target,
            sanitizer=sanitizer,
            redis_client=redis_client,
            report_service=report_service,
            team_service=team_service,
            share_repository=share_repository,
            runbook_kb=runbook_kb,
            conversion_service=conversion_service,
            hypothesis_manager=create_hypothesis_manager(),
            state_validator=StateValidator(),
            progress_monitor=ProgressMonitor(),
            llm_error_handler=LLMErrorHandler(),
        )

        # G10: Per-case asyncio locks to prevent concurrent process_turn
        # calls on the same case from interleaving and corrupting state
        self._case_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

        logger.info("MilestoneEngine initialized with structured output engine")
        self.vectorizer = EvidenceVectorizer(deps=self.deps)
        self.generator = StructuredOutputGenerator(
            deps=self.deps, vectorizer=self.vectorizer
        )
        self.kb_prefetcher = KbPrefetcher(deps=self.deps)
        self.responses = ResponseApplier(
            deps=self.deps, kb_prefetcher=self.kb_prefetcher
        )
        self.runbooks = RunbookCreator(case_locks=self._case_locks, deps=self.deps)
        self.terminal = TerminalTurnHandler(
            deps=self.deps, generator=self.generator, runbooks=self.runbooks
        )
        self.transitions = TransitionManager(
            deps=self.deps, kb_prefetcher=self.kb_prefetcher
        )

    @staticmethod
    def _kb_question(
        intent_data: dict[str, Any] | None, user_message: str
    ) -> dict | None:
        """The turn's question about the knowledge base, or ``None``.

        The investigation service records it on every path into the engine,
        a recorded ``None`` meaning it read the message and found none. Only a
        direct engine call carries no key; the message is then read here, over
        the same bounded window detection reads, so a megabyte paste costs
        what a short message does.
        """
        if KB_QUESTION_INTENT_KEY in (intent_data or {}):
            return kb_question_of(intent_data)
        from faultmaven.modules.agent.domain.services.query_classifier import (
            classify_query,
        )

        derived = classify_query(user_message or "").kb_question
        return kb_question_of(
            {KB_QUESTION_INTENT_KEY: derived.as_intent_data() if derived else None}
        )

    async def _kb_lookup(
        self, case: Case, intent_data: dict[str, Any] | None, user_message: str
    ) -> KbLookup | None:
        """This turn's knowledge-base question lookup, or ``None`` when the
        message asked none (§5.6 of ``orchestration-capabilities.md``)."""
        question = self._kb_question(intent_data, user_message)
        if question is None:
            return None
        return await look_up_kb_question(self.deps, case, question)

    @staticmethod
    def _asks_about_the_assistant(
        case: Case, intent_data: dict[str, Any] | None, user_message: str
    ) -> bool:
        """Whether this turn is a question about the assistant itself
        (``agent_meta``): the service's recorded mode, or on a direct engine
        call, the classification the prompt builder falls back to."""
        mode = (intent_data or {}).get("query_mode")
        if not mode:
            from faultmaven.modules.agent.domain.services.query_classifier import (
                classify_query,
            )

            mode = classify_query(
                user_message or "", has_attachments=bool(case.evidence)
            ).mode.value
        return mode == "agent_meta"

    async def _turn_redaction(self, case: Case, redaction_ctx: Any | None) -> Any:
        """The turn's case redaction context: the one the service handed in,
        or, on a direct engine call, the case's own through the shared loader
        (#1956)."""
        if redaction_ctx is not None:
            return redaction_ctx
        return await load_case_redaction(
            case.case_id, self.deps.sanitizer, self.deps.redis_client
        )

    async def process_turn(
        self,
        case: Case,
        user_message: str,
        attachments: list[dict[str, Any]] | None = None,
        intent_type: str | None = None,
        intent_data: dict[str, Any] | None = None,
        user_id: str | None = None,
        typed: bool = False,
        *,
        redaction_ctx: Any | None,
        typed_message: str | None = None,
    ) -> dict[str, Any]:
        """
        Process a single conversation turn with optional structured intent.

        This is the main entry point for the milestone engine. It:
        1. Routes based on intent_type (if provided) or processes normally
        2. Generates status-appropriate prompt
        3. Invokes LLM with structured output
        4. Processes response and updates case state
        5. Records turn progress
        6. Checks for automatic status transitions

        Args:
            case: Current case
            user_message: User's message this turn
            attachments: Optional file attachments
            intent_type: Optional structured intent type (status_transition, confirmation, etc.)
            intent_data: Optional intent-specific data
            user_id: Authenticated principal for this turn. Keys the KB read
                allowlist handed to the agent's tools (owner + team arms,
                ADR-013 §D4). ``None`` means no principal — an engine-internal
                turn — and collapses the allowlist to the global corpus.
            typed: True when the service MINTED ``intent_type`` from typed text
                (the intent resolver) rather than receiving it from a click. A
                minted intent answers no offer (#2222): 0b and 0b' read the
                click or the text, and 0c commits a minted Gate 1 confirmation
                only on a bare consent (#1794). A keyword of its own, not an
                ``intent_data`` key: that dict is filled from the client's
                intent payload, and server facts never ride in it (the same
                reason ``user_id`` is kept out).
            redaction_ctx: The turn's case redaction context
                (``CaseRedactionContext``), which the investigation service
                loads once per turn and hands to every model call it makes on
                the turn's behalf (#1956): this turn's prompts, its tools' own
                model calls and the reply's reversal all use the one registry.
                Required: ``None`` (said explicitly, by a direct engine call)
                loads the case's context here, through the same loader, where a
                model call needs it.
            typed_message: The text the user typed this turn: only this is
                searched for the chat-data offer's blocks (#2717). It is
                ``""`` when ``user_message`` is a chosen chip, a client's
                generated text or the service's composed implicit query.
                ``None`` means ``user_message`` is what the user typed (a
                direct engine call).

        Writes nothing the turn owns (#1882). The case is mutated in memory
        and returned; the rows the turn produced (report rows)
        and the work that must wait for its commit (gates) are collected in
        the returned ``commit_plan``. The caller commits both in one
        transaction (``turn_commit.commit_turn_plan``) or not at all. The
        writes that remain here do not depend on the turn committing (class C
        in the #1882 design): the LLM spend ledger (``flush_turn``), the
        redaction registry, and the evidence vectorization tasks.

        Returns:
            {
                "agent_response": str,        # Natural language response to user
                "case_updated": Case,         # Updated case object, uncommitted
                "commit_plan": TurnCommitPlan,  # What commits with it
                "metadata": {
                    "turn_number": int,
                    "milestones_completed": List[str],
                    "progress_made": bool,
                    "status_transitioned": bool,
                    "outcome": TurnOutcome
                }
            }

        Raises:
            MilestoneEngineError: If processing fails
        """
        # G10: Acquire per-case lock to prevent concurrent turns from
        # interleaving reads/writes on the same case state
        async with self._case_locks[case.case_id]:
            # Bind a per-turn spend tracker for the duration of this turn. Every
            # billed LLM call made while handling the turn — main generation,
            # tool loop, KB Q&A, classifier, synthesis, and any fallback
            # attempts — accrues to it via the registry metering chokepoint.
            #
            # Who pays and who acted are captured HERE, in the context every
            # call of the turn runs in, and the turn's address with them: the
            # service has already advanced the message clock for this turn, so
            # ``current_turn`` at entry IS this turn's number (#640).
            #
            # Capturing them must not fail the turn: a raise here leaves the
            # turn unattributed (counted ``attribution_error`` at the flush) and
            # the turn runs on.
            tracker = TurnTokenTracker(actor_user_id=user_id or "")
            turn_number = 0
            investigation_turn = 0
            try:
                turn_number = case.current_turn
                tracker.attribution = capture_attribution(user_id)
                investigation_turn = case.investigation_turn_at(turn_number)
            except Exception as exc:
                tracker.attribution = None
                tracker.attribution_failed = True
                investigation_turn = 0
                warn_attribution_error(exc)
            routing_token = turn_routing.set({"da": resolve_da_target(self.deps)})
            token = active_token_tracker.set(tracker)
            # The turn's commit plan (#1882). Every site that used to commit
            # mid-turn adds to it instead; the caller commits it with the case.
            plan = TurnCommitPlan()
            try:
                result = await self._process_turn_impl(
                    case,
                    user_message,
                    attachments,
                    intent_type,
                    intent_data,
                    plan=plan,
                    user_id=user_id,
                    typed=typed,
                    redaction_ctx=redaction_ctx,
                    typed_message=typed_message,
                )
                result["commit_plan"] = plan
            except BaseException:
                # The plan never reaches a commit: nothing waiting on it may
                # start (a spawned runbook conversion ends at its gate).
                plan.cancel_gates()
                raise
            finally:
                active_token_tracker.reset(token)
                turn_routing.reset(routing_token)
                try:
                    logger.info(
                        "turn_token_spend",
                        extra={
                            "case_id": getattr(case, "case_id", None),
                            "input_tokens": tracker.input_tokens,
                            "output_tokens": tracker.output_tokens,
                            "cache_read_tokens": tracker.cache_read_tokens,
                            "cache_write_tokens": tracker.cache_write_tokens,
                            "total_tokens": tracker.total_tokens,
                            # Cost-weighted spend (cache reads down-weighted) —
                            # the SAME measure the soft-budget alert and hard
                            # ceiling compare against, emitted every turn so
                            # budget headroom is visible without recomputation.
                            "spend_weighted_tokens": tracker.spend_weighted_tokens,
                            "total_calls": tracker.total_calls,
                            "estimated_cost_usd": round(tracker.cost_usd, 6),
                            "unpriced_calls": tracker.unpriced_calls,
                        },
                    )
                    # Soft per-turn budget alert (observability only; no behavior
                    # change) — surfaces high-spend turns for the prompt-sizing work.
                    from faultmaven.config.settings import get_settings

                    _turn_budget = get_settings().prompt_budget.turn_token_budget
                    # Compare on the same cost-weighted measure as the hard
                    # ceiling (cache reads down-weighted) so the two spend guards
                    # are directly comparable; report the raw total too.
                    if _turn_budget and tracker.spend_weighted_tokens > _turn_budget:
                        logger.warning(
                            "turn_token_budget_exceeded",
                            extra={
                                "case_id": getattr(case, "case_id", None),
                                "spend_weighted_tokens": tracker.spend_weighted_tokens,
                                "total_tokens": tracker.total_tokens,
                                "total_calls": tracker.total_calls,
                                "turn_token_budget": _turn_budget,
                            },
                        )
                except Exception:
                    pass
                # Persist the turn's spend (#640). Fails open by contract —
                # flush_turn never raises — so a ledger outage cannot cost a
                # turn its answer; what it did not persist is counted instead.
                await flush_turn(
                    tracker,
                    case_id=case.case_id,
                    turn_number=turn_number,
                    investigation_turn=investigation_turn,
                )
            return result

    async def _process_turn_impl(
        self,
        case: Case,
        user_message: str,
        attachments: list[dict[str, Any]] | None = None,
        intent_type: str | None = None,
        intent_data: dict[str, Any] | None = None,
        *,
        plan: TurnCommitPlan,
        user_id: str | None = None,
        typed: bool = False,
        redaction_ctx: Any | None,
        typed_message: str | None = None,
    ) -> dict[str, Any]:
        """Inner implementation of process_turn, called under per-case lock."""
        # Refused FIRST, before any state is touched. INVESTIGATING is not a
        # user-selectable case action (#1608) — it is earned by a confirmed
        # problem statement, which Gate 1 performs.
        #
        # Placement is load-bearing, not tidiness. Section 0b below answers a
        # contradicting open offer (recording the fm#1122 decline) before
        # reaching the per-target branches, so refusing down there unwound
        # past that answer with no save: the open close offer survived with no
        # decline recorded, and the engine re-fired it on the next turn — the
        # re-nag fm#1122 exists to prevent.
        #
        # ``InvestigationService._handle_status_transition`` rejects this at
        # the boundary with a 422, so this is the backstop for direct engine
        # callers rather than the path a client takes.
        #
        # ONE guard, DERIVED from ``USER_SELECTABLE_ACTIONS``. It was two
        # hand-written comparisons, and the second one blinded the static test
        # that pins the first's placement: that test anchors on the phrase
        # "not a user-selectable case action", ``str.find`` returns the FIRST
        # occurrence, and both refusals sat above the mutators — so deleting
        # the Gate-1 refusal entirely left all 58 lifecycle-invariant tests
        # green. Verified by mutation. One guard, one anchor, and the refusal
        # now moves with the dict instead of alongside it.
        #
        # One admission, and it does not make RESOLVED selectable (#1895): the
        # "Mark it resolved" chip re-presents the resolution the user declined,
        # named by the key of the declined entry that decline stands on, and
        # is let through only while that entry still covers the case. The
        # service boundary applies the same rule; this is its backstop.
        if intent_type == "status_transition":
            _refusal = earned_edge_refusal(
                case.state, (intent_data or {}).get("to_state") or ""
            )
            if _refusal and not resolve_reopen_admitted(
                case,
                (intent_data or {}).get("to_state"),
                (intent_data or {}).get("proposal_id"),
            ):
                raise ValueError(_refusal)

        # Add intent information to logger for tracing
        # Note: current_turn has already been incremented by investigation_service before this point
        intent_info = f" [intent={intent_type}]" if intent_type else ""
        logger.info(
            f"Processing turn {case.current_turn} for case {case.case_id} "
            f"(state: {case.state}){intent_info}"
        )

        # Debug logging for Turn 2 issue
        # Note: current_turn already incremented before this point
        if case.state == CaseState.INQUIRY:
            logger.info(
                f"Turn {case.current_turn} starting: state={case.state.value}, "
                f"confirmed={case.inquiry.problem_statement_confirmed}"
            )
        else:
            logger.info(
                f"Turn {case.current_turn} starting: state={case.state.value}, "
                f"stage={case.current_stage}"
            )

        try:
            # Initialize metadata early so it can be used throughout the function
            metadata = {
                "milestones_completed": [],
                "evidence_added": [],
                "evidence_slots": [],
                "hypotheses_generated": [],
                "hypotheses_validated": [],
                "solutions_proposed": [],
                # Evidence-needs Phase 3: IDs of needs created or updated
                # this turn. Used by Phase 6 to resolve ``new_index_N``
                # references on ``SuggestedFollowUp.evidence_need_id``.
                "evidence_needs_updated": [],
                "progress_made": False,
                "status_transitioned": False,
                "outcome": TurnOutcome.CONVERSATION,
            }
            # The record as the turn found it, before any write of the turn:
            # the outcome statement under the reply compares against it
            # (#2811 S2c-3a). A local, not metadata, which the reply's row
            # persists.
            baseline = outcome_baseline(case)

            # The turn's uploads, derived ONCE, above the path fork (#1229).
            # Every branch below — the terminal short-circuit, the
            # deterministic gate/dropdown returns, and the generation path —
            # reports the same reading, and the two degradation warnings in
            # ``_report_turn_uploads`` fire wherever the degradation happens
            # rather than only on the path that used to own the derivation.
            #
            # Deriving the reading here is ALL that happens here. The progress
            # side of it is applied per path, and deliberately not hoisted:
            # ``turns_without_progress`` is read DURING a generation turn — the
            # prompt's "N since last progress" line, the momentum bands, the
            # evidence-need page cursor — and Step 5.8 updates it only after
            # those have run. Resetting it up here made an ordinary turn
            # carrying a novel upload render "0 since last progress" where base
            # rendered "5", which is a change to what the model is told about
            # its own stall state and no part of #1229. The generation path
            # keeps Step 5.8; the deterministic branches apply the same reading
            # in ``_finish_deterministic_turn``, which runs before their save.
            upload_report = _report_turn_uploads(case, attachments)
            metadata.update(upload_report)

            # 0a. Terminal case handling — Q&A and report regeneration only
            if case.is_terminal:
                return await self.terminal.process_terminal_turn(
                    case,
                    user_message,
                    metadata,
                    plan=plan,
                    user_id=user_id,
                    redaction_ctx=await self._turn_redaction(case, redaction_ctx),
                    kb_question=self._kb_question(intent_data, user_message),
                )

            # Set when section 0b or 0b' consumed this turn's confirmation
            # intent: a click naming the standing offer, or any confirmation
            # intent on a turn the gate answered (a decline at 0b; a confirm or
            # decline at 0b'), clicked or minted. A mint carries no answer
            # (#2222): the gate answered from the text. Such an intent skips
            # 0c's confirmation branch, which neither refuses nor logs it: it
            # was never Gate 1's (#2223). A mint on a turn the gate set aside
            # (a question, an upload) still reaches that branch.
            confirmation_consumed_by_gate = False
            # Set when 0b recorded a resolve decline from a bare message: not
            # substantive, no upload. That is the turn #2223 routes to the
            # model, and the one turn it exempts from forcing tools; a
            # substantive answer, a withdrawal or an upload is not exempted.
            bare_resolve_decline = False

            # 0b. The open resolve or close offer — short-circuit before LLM
            # When an offer is open (User-Agent Handshake), check if
            # the user is confirming or declining BEFORE calling the LLM. This
            # avoids unnecessary LLM calls and prevents schema validation errors
            # from blocking the confirmation.
            #
            # Two detection paths (checked in order):
            # 1. Intent-based: DECIDE suggestion clicks carry
            #    intent_type="confirmation" + confirmation_value — deterministic,
            #    and the offer the card presents (``proposal_id``). A click
            #    naming any other offer is refused before the verdict (#1812).
            #    A status-dropdown pick names a state, not an offer: a re-pick
            #    of the offer's target re-shows the card and executes nothing
            #    (#1838).
            # 2. Text-based: for users who type instead of clicking. Only a
            #    BARE consent or decline token answers (#1783, #1813); an
            #    intent minted from typed text answers nothing (#2222).
            offer = open_terminal_offer(case)
            if offer is not None:
                # Every branch below that falls through to normal processing
                # ANSWERS the offer first (declined or withdrawn), and an
                # offer answered on this turn keeps the engine's proposers
                # quiet for the rest of it (``offers.
                # terminal_offer_answered_this_turn``): a user part-way through
                # deciding about a close, whose next word is "yes", must not
                # have that word land on a resolve offer they were shown while
                # asking about the close.

                def _answer(answer: AnswerKind, via: AnswerVia) -> None:
                    case.offer_record = answer_offer(
                        case,
                        proposal_id=offer.proposal_id,
                        answer=answer,
                        via=via,
                        actor_id=user_id,
                    )

                # Shared gate-reply classification: a question is never a
                # gate answer regardless of length; otherwise length is the
                # substance proxy. Computed once so the decline and
                # non-answer branches below cannot drift apart.
                stripped_message = (user_message or "").strip()
                message_is_substantive = bool(stripped_message) and (
                    len(stripped_message) > _PENDING_GATE_SUBSTANTIVE_LEN
                    or is_question(stripped_message)
                )

                # Contradicting status_transition intent answers the open
                # offer. Example: user was offered a resolution, then picked
                # Close from the menu — the resolve offer is answered and the
                # new intent processed normally.
                if (
                    intent_type == "status_transition"
                    and intent_data
                    and intent_data.get("to_state") != offer.kind.to_state
                ):
                    new_target = intent_data.get("to_state")
                    # Picking a different target is an unmistakable refusal
                    # of the open offer (fm#1122), with one exception: a
                    # Close on a resolvable case whose resolution offer is
                    # open is pivoted straight back to that resolution
                    # (INV-37), so recording "the user refused resolve" would
                    # bind the offer the engine is about to make. Withdrawn,
                    # then. (While a resolve decline stands the close is not
                    # pivoted and closes, #2360; the decline it would record
                    # is the one already standing.)
                    pivots_back = (
                        new_target == CaseState.CLOSED.value
                        and offer.kind == OfferKind.RESOLVE
                        and closure_verdict(case) == ClosureReadiness.SUGGEST_RESOLVE
                    )
                    _answer(
                        AnswerKind.WITHDRAWN if pivots_back else AnswerKind.DECLINED,
                        AnswerVia.MENU,
                    )
                    logger.info(
                        f"Open {offer.kind.value} offer answered — user "
                        f"requested a transition to '{new_target}' for case "
                        f"{case.case_id}"
                    )
                    # Fall through to normal intent processing (section 0c)
                else:
                    # The answer the turn's intent carries, if any.
                    intent_confirms = (
                        intent_type == "confirmation"
                        and (intent_data or {}).get("value") is True
                    )
                    # A status_transition intent naming the offer's target: the
                    # status dropdown picked again (typed text never mints a
                    # status_transition, #2222). It is NOT consent (#1838,
                    # ruling (b)): the pick names a state, not an offer, and a
                    # double submit, a client retry or a second tab sends it as
                    # surely as a deliberate second pick. It is forced to a
                    # re-ask below, never left to its text: the dropdown's text
                    # ("Close this case as unresolved. Summarize what we found
                    # so far.") is over the substantive bound, and as text it
                    # would escape and withdraw the offer.
                    status_repick_clicked = (
                        intent_type == "status_transition"
                        and (intent_data or {}).get("to_state") == offer.kind.to_state
                    )
                    intent_declines = (
                        intent_type == "confirmation"
                        and (intent_data or {}).get("value") is False
                    )
                    # A CLICK answers only the offer it names (#1812, ruling
                    # (a)). One that names another offer, or none, executes
                    # nothing, withdraws nothing and records nothing: the reply
                    # says so and re-shows the open offer. A minted intent
                    # (``typed``) is not a click: it carries no answer, the
                    # text decides and the key is not consulted (#2222).
                    clicked = (intent_confirms or intent_declines) and not typed
                    if clicked:
                        refusal = offer_click_refusal(intent_data, offer.proposal_id)
                        if refusal is not None:
                            return _refuse_offer_click(
                                case=case,
                                upload_report=upload_report,
                                user_message=user_message,
                                standing="terminal",
                                reason=refusal,
                            )
                        confirmation_consumed_by_gate = True
                    # One verdict, from the click or the text (#1783, ruling
                    # (a); #2222). An offer is answered only by its click or
                    # by a BARE typed consent or decline token. The verdict
                    # also names how the user confirmed, for the turn record
                    # (#1748). A clicked re-pick of the offer's target is a
                    # re-ask that records nothing (#1838): the open offer's
                    # card comes back, and only its click or a bare typed
                    # consent executes it.
                    if status_repick_clicked:
                        verdict, confirmed_via = "reask", None
                    else:
                        verdict, confirmed_via = pending_gate_verdict(
                            user_message,
                            offer.kind.to_state,
                            clicked=intent_confirms if clicked else None,
                        )
                    # How the answer arrived, for the record: a click, or a
                    # bare typed token.
                    gate_via = AnswerVia.CLICK if clicked else AnswerVia.TOKEN
                    # A turn carrying an upload is never consumed by the gate:
                    # the file is new data and must be analysed, whatever the
                    # caption says ("logs", "", "ok here are the logs"). Only
                    # a consent executes on it, as it always did.
                    turn_carries_upload = bool(attachments)

                    if verdict == "confirm":
                        return await _confirm_pending_transition(
                            self.deps.report_service,
                            self.deps.repository,
                            self.terminal,
                            case=case,
                            plan=plan,
                            upload_report=upload_report,
                            user_message=user_message,
                            confirmed_via=confirmed_via,
                            via=gate_via,
                        )
                    elif verdict == "decline":
                        _answer(AnswerKind.DECLINED, gate_via)
                        # A confirmation intent on a turn the gate answered is
                        # consumed here, clicked or minted, as a click is
                        # above: a mint's answer came from the bare token, and
                        # it never reaches 0c (#2223).
                        if intent_confirms or intent_declines:
                            confirmation_consumed_by_gate = True
                        bare_resolve_decline = (
                            offer.kind == OfferKind.RESOLVE
                            and not message_is_substantive
                            and not turn_carries_upload
                        )

                        if (
                            offer.kind == OfferKind.RESOLVE
                            or message_is_substantive
                            or turn_carries_upload
                        ):
                            # A declined RESOLUTION is always answered by the
                            # model, bare or not (#2223, ruling (b)): the
                            # prompt carries the decline as context
                            # (``RESOLVE_DECLINED_THIS_TURN_LINE``), so it can
                            # ask what the user still needs to see, and the
                            # decline recorded above binds its proposal
                            # (#1895). A declined CLOSE reaches the model only
                            # when it carries substance beyond a bare "no" —
                            # new data, a question, a redirection ("no, we did
                            # not do anything yet — did you see anything
                            # wrong?"), or an upload — so nothing the user said
                            # or sent is swallowed by the gate.
                            logger.info(
                                f"Open {offer.kind.value} offer declined for "
                                f"case {case.case_id} (substantive="
                                f"{message_is_substantive}, upload="
                                f"{turn_carries_upload}) — processing "
                                f"message normally"
                            )
                            # Fall through to normal processing (section 0c)
                        else:
                            # A bare decline of a close: the length test is
                            # close-only now.
                            return _decline_bare_reply(
                                case=case,
                                upload_report=upload_report,
                                user_message=user_message,
                            )
                    else:
                        # ``reask`` (consent-shaped but not bare, or a clicked
                        # re-pick of the offer's target, #1838), or
                        # ``not_an_answer``. A SUBSTANTIVE non-answer (long, or
                        # carrying a question) is not an answer to the gate at
                        # all, and neither is a turn carrying an upload:
                        # holding the gate against those swallowed every typed
                        # turn with no LLM call and bricked the case (#656,
                        # turns 12-13). The offer is withdrawn instead and the
                        # message processed as a normal turn; it returns on a
                        # later turn while it is still earned (fm#1122).
                        # Everything else — a re-ask, a short question-free
                        # reply ("I can't call it resolved yet."), blank input
                        # — is answered with the proposal's buttons again,
                        # every time it is sent. None of these is worth an LLM
                        # turn.
                        text_escapes = (
                            verdict == "not_an_answer" and message_is_substantive
                        )
                        if text_escapes or turn_carries_upload:
                            # Withdrawn, never declined: only a click or a
                            # whole-message bare token answers an offer, and a
                            # typed reply that is not one never records a
                            # decline (#2222, ruling 2026-10-30).
                            _answer(AnswerKind.WITHDRAWN, AnswerVia.TYPED)
                            logger.info(
                                f"Open offer answered for case "
                                f"{case.case_id}: message is not a gate "
                                f"answer (substantive="
                                f"{message_is_substantive}, upload="
                                f"{turn_carries_upload}) — processing "
                                f"message normally"
                            )
                            # Fall through to normal processing (section 0c)
                        else:
                            return _represent_pending_transition(
                                case=case,
                                upload_report=upload_report,
                                user_message=user_message,
                            )

            # 0b'. A revised problem statement awaiting re-confirmation
            # (statement_revision.py). The offer record's one slot holds it,
            # so 0b above found no resolve or close offer on this turn. The click names its offer
            # (#1812); the text is read by the disposition gate's own grammar
            # (``pending_gate_verdict``), and a minted intent answers nothing
            # (#2222): a click or a bare "yes" confirms and
            # the revision commits BEFORE the LLM call, so the model works this
            # turn on the revised statement with the staged cause work already
            # replayed; a decline returns the case to where it was; anything
            # substantive is answered as an ordinary turn, the revision still
            # standing and its card composed again.
            if revision_pending(case) and intent_type in (
                None,
                "conversation",
                "confirmation",
            ):
                revision_intent: bool | None = None
                if intent_type == "confirmation":
                    raw_value = (intent_data or {}).get("value")
                    revision_intent = (
                        True
                        if raw_value is True
                        else False if raw_value is False else None
                    )
                    if not typed:
                        refusal = offer_click_refusal(intent_data, revision_offer(case))
                        if refusal is not None:
                            return _refuse_offer_click(
                                case=case,
                                upload_report=upload_report,
                                user_message=user_message,
                                standing="revision",
                                reason=refusal,
                            )
                        confirmation_consumed_by_gate = True
                # A click's value answers; a mint carries none (#2222).
                revision_clicked = None if typed else revision_intent
                revision_verdict, _ = pending_gate_verdict(
                    user_message, None, clicked=revision_clicked
                )
                # Consumed on a turn the gate answered, clicked or minted.
                if revision_intent is not None and revision_verdict in (
                    "confirm",
                    "decline",
                ):
                    confirmation_consumed_by_gate = True
                revision_via = (
                    AnswerVia.CLICK if revision_clicked is not None else AnswerVia.TOKEN
                )
                if revision_verdict == "confirm":
                    await confirm_revision(
                        self.responses, case, metadata, via=revision_via
                    )
                elif revision_verdict == "decline":
                    declined = decline_revision(case, via=revision_via)
                    apply_held_relief_all(case, declined, metadata)
                    turn = case.progress.relief_declined_in_turn
                    discarded = staged_work_summary(declined, turn)
                    metadata["problem_status_changed"] = True
                    _add_system_feedback(
                        metadata,
                        "The user declined the revised problem statement"
                        + (f" ('{declined.text[:160]}')" if declined else "")
                        + "; the confirmed statement stands. Work from their "
                        "clarification."
                        + (
                            f" The cause work held for that revision ({discarded}) "
                            "was discarded, not recorded: re-send what still holds "
                            "once the problem is verified."
                            if discarded
                            else ""
                        )
                        + (
                            f" The user declined relief at turn {turn}: do not "
                            "re-send the workaround(s) held before it."
                            if declined_workarounds(declined, turn)
                            else ""
                        ),
                    )

            # 0c. Detect explicit user intent to close/resolve case
            # This handles cases where user explicitly says "close this case" or "mark as resolved"
            # without relying on LLM to set solution_verified=True
            #
            # CRITICAL DISTINCTION:
            # - CLOSED (without solution): User abandons investigation without finding solution
            # - RESOLVED (with solution): User confirms problem is fixed/resolved
            #
            # ‼ ONE PATH, not two. This described "TWO COMPLEMENTARY PATHS"
            # — an explicit intent, and a NATURAL LANGUAGE "pattern matching
            # fallback (below)" with a 2026-02-08 fix for "close as
            # unresolved" matching resolution patterns. There is no such
            # fallback below, and there is no natural-language transition
            # detector anywhere: ``pending_gate_verdict`` only answers a
            # STANDING pending, and ``IntentResolver`` matches typed text
            # against suggestions already on screen. A typed "mark this
            # resolved" with nothing standing reaches the state machine solely
            # by the MODEL emitting ``proposed_transition``.
            #
            # So: a structured ``status_transition`` intent is handled below
            # (CLOSE only — the earned edges are refused at the top of this
            # method), and everything else is the model's job.
            # ============================================================
            # USER INTENT DETECTION - EXPLICIT STATUS TRANSITION (Frontend Buttons)
            # ============================================================
            # BUG FIX (2026-02-09): Status dropdown transitions not working
            # ROOT CAUSE: intent_type="status_transition" skipped pattern matching but had no handler
            # FIX: Add explicit handler before pattern matching section
            if intent_type == "status_transition" and intent_data:
                to_status_str = intent_data.get("to_state")
                from_status_str = intent_data.get("from_state")

                if not to_status_str:
                    raise ValueError(
                        "to_state is required for status_transition intent"
                    )

                logger.info(
                    f"Explicit status_transition intent: {from_status_str} → {to_status_str} "
                    f"for case {case.case_id}"
                )

                from faultmaven.core.investigation.terminal_transitions import (
                    assess_closure_readiness,
                )

                # Handle each status transition
                if to_status_str == "closed":
                    # The user's own close moves past a revision awaiting
                    # re-confirmation: it is withdrawn, not declined (INV-45),
                    # and the turn's record carries what that took (#3343).
                    if revision_pending(case):
                        withdrawn = cancel_revision(case, via=AnswerVia.MENU)
                        apply_held_relief_all(case, withdrawn, metadata, closing=True)
                        turn = case.progress.relief_declined_in_turn
                        discarded = staged_work_summary(withdrawn, turn)
                        _add_system_feedback(
                            metadata,
                            f"At turn {case.current_turn} the user asked to close "
                            "the case; that withdrew the revised problem statement"
                            + (f" ('{withdrawn.text[:160]}')" if withdrawn else "")
                            + ", which was not confirmed. The wording is not "
                            "declined: propose the revision again if the evidence "
                            "still shows it."
                            + (
                                f" The cause work held for it ({discarded}) was "
                                "discarded, not recorded: re-send what still holds "
                                "once the problem is verified."
                                if discarded
                                else ""
                            )
                            + (
                                f" The user declined relief at turn {turn}: do not "
                                "re-send the workaround(s) held before it."
                                if declined_workarounds(withdrawn, turn)
                                else ""
                            ),
                            prepend=True,
                        )
                        narrate_turn(case, metadata)
                        drop_unrendered_tokens(case, metadata)
                    return _close_on_explicit_intent(
                        assess_closure_readiness=assess_closure_readiness,
                        case=case,
                        upload_report=upload_report,
                        user_message=user_message,
                        metadata=metadata,
                    )

                # ``resolved`` reaches here only as the reopen chip (#1895):
                # the guard at the top of this method refuses every other
                # RESOLVED pick. The chip re-presents the resolution the user
                # declined; it proposes on a READY case and never confirms.
                # The branch that used to live here took ANY pick, ran the
                # readiness check AFTER it and then argued with it (propose /
                # pivot to close / ask for what is missing), and one of its
                # arms confirmed a standing resolve proposal without
                # re-reading readiness — executing RESOLVED on a case carrying
                # no qualifying ``causal_absence_evidence`` row. Deciding
                # whether to OFFER retires the argument and the bypass
                # together.
                elif to_status_str == "resolved":
                    return _resolve_on_reopen_chip(
                        case=case,
                        upload_report=upload_report,
                        user_message=user_message,
                    )

                # ``investigating`` never reaches here — the guard at the top
                # of this method refuses it before any state is touched. The
                # branch that used to live here accepted the request and fell
                # through to the LLM on a synthetic user message ("I want to
                # start a formal investigation to find the root cause"), which
                # read as established problem-solving intent and pulled a
                # problem statement out of cases that had none (#1608).

                else:
                    raise ValueError(f"Unknown to_state: {to_status_str}")

            # A confirmation intent 0b or 0b' consumed is skipped
            # (``confirmation_consumed_by_gate``, #2223).
            elif intent_type == "confirmation" and not confirmation_consumed_by_gate:
                # THE ANSWER THE USER GAVE. A confirmation intent carries one
                # (``QueryIntent`` refuses to validate without it), and this
                # branch commits a gate, so it must read it — a branch that
                # decides off ``intent_type`` alone answers the gate for the
                # user. Section 0b's two reads above are the same rule; the
                # scan that holds all three to it is
                # ``tests/unit/core/investigation/test_gate_one_decline_1464.py``.
                confirmation_value = (intent_data or {}).get("value")

                logger.info(
                    f"Explicit confirmation intent for case {case.case_id} "
                    f"(value={confirmation_value}, has_pending_statement="
                    f"{bool(case.inquiry.proposed_problem_statement)})"
                )

                # A CLICK answers only the offer it names (#1812, ruling (a)).
                # Not one a gate consumed (``confirmation_consumed_by_gate``):
                # those skip this branch. The only offer a click can answer
                # here is Gate 1: while it is pending, every other click is
                # checked against its key. With Gate 1 not pending, nothing a
                # click can answer is standing, so any click is refused.
                gate1_standing = _gate1_is_pending(case)
                if not typed:
                    refusal = offer_click_refusal(
                        intent_data,
                        (
                            gate1_offer_key(case.inquiry.proposed_problem_statement)
                            if gate1_standing
                            else None
                        ),
                    )
                    if refusal is not None:
                        return _refuse_offer_click(
                            case=case,
                            upload_report=upload_report,
                            user_message=user_message,
                            standing="gate1" if gate1_standing else None,
                            reason=refusal,
                        )

                if case.state != CaseState.INQUIRY:
                    logger.warning(
                        f"Received confirmation intent for case {case.case_id} but status is {case.state.value}"
                    )
                elif not gate1_statement_is_confirmable(
                    case.inquiry.proposed_problem_statement
                ):
                    # Same predicate as the LLM path and the minted path. This
                    # site runs BEFORE ``_apply_inquiry_updates``, so nothing
                    # can have revised the statement yet and both arguments are
                    # the standing text — the rule degrades to "a statement
                    # stands", which is what this branch always meant. Routed
                    # through the shared predicate anyway so the three consent
                    # sites cannot drift apart again (fm#918).
                    logger.warning(
                        f"Received confirmation intent for case {case.case_id} but no proposed problem statement exists"
                    )
                elif confirmation_value is not True:
                    # #1464: Gate 1 commits on AFFIRMATIVE CONSENT ONLY. This
                    # branch used to be blind to the value, so "Not quite, let
                    # me clarify" (``confirmation_value: False``, the engine's
                    # own decline affordance) started the investigation on the
                    # statement the user was asking to refine.
                    #
                    # The decline is NOT a no-op turn — it falls through to
                    # normal LLM processing exactly as section 0b's substantive
                    # decline does, so the message is answered and the LLM can
                    # rewrite ``proposed_problem_statement`` (it stays mutable
                    # precisely because Gate 1 did not commit). ``_gate1_is_pending``
                    # is a pure function of that state, so the confirmation pair
                    # is re-offered on the refined statement with no bookkeeping
                    # here. Nothing to answer either: Gate 1 is not an offer
                    # on the record, which is why this arm has no counterpart
                    # to 0b's recorded decline.
                    if confirmation_value is False:
                        logger.info(
                            f"Case {case.case_id}: Gate 1 DECLINED via confirmation "
                            f"intent — nothing committed, processing the message "
                            f"normally so the problem statement can be refined"
                        )
                    else:
                        logger.warning(
                            f"Case {case.case_id}: confirmation intent carried no "
                            f"value ({confirmation_value!r}) — Gate 1 not committed. "
                            f"Only an explicit True is consent"
                        )
                elif typed and not gate1_bare_consent(user_message):
                    # A MINTED confirmation commits Gate 1 only on a bare
                    # consent token (#1794, ruling (a)), the same screen as
                    # the LLM's flag and the adoption guard. Nothing commits;
                    # the turn is processed normally, Gate 1 stays pending and
                    # the engine composes its card (#1607).
                    inquiry_handshake_deferred_total.labels(reason="not_bare").inc()
                    logger.info(
                        f"Case {case.case_id}: minted Gate 1 confirmation on "
                        f"text that is not one bare consent token — not "
                        f"committed, processing the message normally"
                    )
                else:
                    _commit_gate1(case, via="confirmation intent")

            # ============================================================
            # GATE 1 - A bare typed consent, with no intent (#1841)
            # ============================================================
            # Gate 1's presentation says "reply with the single word yes"
            # (#1814), so the engine reads that reply itself while Gate 1 is
            # pending, as ``pending_gate_verdict`` reads the terminal gate
            # (#1841, ruling (b)). Without this, a typed "yes" committed only
            # through the LLM's flag or a resolver mint, and an aside that had
            # cleared ``last_suggestions`` left the resolver nothing to match.
            # The LLM's ``user_confirmed_investigation`` and the resolver mint
            # stay screened as before (``gate1_bare_consent``, #1794). Same
            # commit as the click branch above (``_commit_gate1``).
            elif (
                intent_type in (None, "conversation")
                and _gate1_is_pending(case)
                and gate1_bare_consent(user_message)
            ):
                _commit_gate1(case, via="a bare typed consent")

            # ============================================================
            # HYPOTHESIS ACTION - Explicit Intent (Frontend/IntentResolver)
            # ============================================================
            # Applies the state change BEFORE LLM processing so the agent
            # sees updated hypothesis state in its context and can acknowledge.
            elif (
                intent_type == "hypothesis_action"
                and intent_data
                and case.progress.problem_status == ProblemStatus.INVALIDATED
            ):
                # A false alarm holds the hypotheses where they stand: there is
                # no problem to refute or validate a cause against. Rendered
                # after the record: this response can withdraw the finding or
                # revise the statement in step 2c (#3468).
                record_decision(metadata, NoticeCode.HYPOTHESIS_ACTION_HELD)
            elif intent_type == "hypothesis_action" and intent_data:
                _apply_hypothesis_action_intent(
                    self.deps.hypothesis_manager,
                    case,
                    intent_data,
                    user_message,
                    metadata,
                )

                # Fall through to normal LLM processing for acknowledgment

            # ‼ There is NO natural-language transition detector. This said
            # one lived in ``InvestigationService._detect_transition_intent``;
            # no such function exists anywhere in the tree. A typed "mark this
            # resolved" reaches here as ``conversation`` and its only route to
            # the state machine is the MODEL emitting ``proposed_transition``
            # (the COMPLETION prompt's "user expresses transition intent"
            # branch). ``IntentResolver`` cannot substitute — it matches typed
            # text against suggestions ALREADY on screen, so with nothing
            # standing it has nothing to match.
            #
            # Worth knowing before promising a deterministic typed path: the
            # engine-owned openers are Gate 1 and the INV-43 resolution
            # backstop, both driven by case state rather than by what the user
            # typed. A structured ``status_transition`` intent is handled above
            # and is now CLOSED-only.

            # 1. Gather Context & Build Prompt
            # Knowledge reaches this turn three ways: the push on the case
            # (``kb_prefetch``: fired at case transitions and the root-cause
            # edge, and on INQUIRY for the symptom just below), the ``kb_qa``
            # pull the model may elect during generation, and — when the user
            # asked about the knowledge base itself — the lookup below, run
            # here so the prompt reports it on every route, the tool-less
            # single shot included. All three scope through
            # ``case_retrieval_scope`` (the driver's knowledge, ADR-020 D9).

            # Initialize case-scoped PII redaction context.
            # Created fresh each turn — the assembled prompt contains raw
            # structural indices from ALL evidence files, so a single
            # sanitize() call builds a collision-free registry. Redis
            # load() provides cross-turn numbering consistency (same IP
            # keeps the same placeholder across turns) but is not required
            # for correctness.
            # What this turn's prompt carried from the KB push, as the prompt
            # build reports it: the entries that survived the section budget in
            # the prompt the model answered from (none for a template without
            # the slot or the minimal fallback). The turn's ``sources`` are
            # built from it. ``case.kb_context`` read afterwards would also
            # hold what a pre-fetch fired during application below (a Gate 1
            # the model's flag commits, the root-cause edge) wrote AFTER the
            # answer.
            metadata[TURN_METADATA_KB_PROMPTED] = []
            # Context pre-fetched for a previous driver is re-fetched for this
            # one before the prompt is built (ADR-020 D9), or cleared if it
            # cannot be.
            symptom = (
                inquiry_symptom_query(case) if case.state == CaseState.INQUIRY else ""
            )
            if case.state == CaseState.INQUIRY:
                # Only runbooks found for the current statement, none before one
                # (``drop_context_not_for``): ahead of the driver refresh, which
                # would re-run an older query.
                drop_context_not_for(case, symptom)
            await self.kb_prefetcher.refresh_for_driver(case)
            kb_lookup = await self._kb_lookup(case, intent_data, user_message)
            if symptom and not self._asks_about_the_assistant(
                case, intent_data, user_message
            ):
                # The statement's runbooks, in this INQUIRY prompt: nothing else
                # puts a runbook in front of an INQUIRY reply on a case with
                # no files. Beside a question lookup too: that searched what
                # the message asked, this the symptom the case states.
                await self.kb_prefetcher.prefetch_symptom(case, symptom)
            # A Gate 1 section 0c committed moves the case to INVESTIGATING
            # here, before the prompt and the schema read the state (#3048):
            # data the user submitted before confirming is evidence of the
            # confirmed problem, recorded and verified on this turn. After
            # INQUIRY's KB step above, so context from another query is
            # dropped first. The transition's search of the statement is
            # skipped when that step's search of the same query completed (a
            # hit or a miss, ``prefetch_symptom``); after a failed one it is
            # tried again. Its side effects run once; the check
            # after the response finds the case INVESTIGATING. A Gate 1 the
            # model's flag commits still transitions after the response.
            if await self.transitions.transition_on_gate1(case, metadata):
                intent_data = _rerouted_for_state(case, intent_data, attachments)
            redaction_ctx = await self._turn_redaction(case, redaction_ctx)
            # The state the prompt is rendered in, and whether the model
            # answered from the minimal fallback instead (#2811 S2c-3b).
            prompted_state = case.state
            prompt_report = PromptReport()
            response_obj = await _generate_turn_response(
                self.deps.investigation_tools,
                self.deps.llm_provider,
                self.deps.repository,
                self.generator,
                case=case,
                redaction_ctx=redaction_ctx,
                intent_data=intent_data,
                user_id=user_id,
                user_message=user_message,
                bare_resolve_decline=bare_resolve_decline,
                kb_rendered=metadata[TURN_METADATA_KB_PROMPTED],
                kb_lookup=kb_lookup,
                prompt_report=prompt_report,
            )
            # 4. Apply state from the final accepted response (exactly once)
            case_updated, record_inputs = await _apply_turn_response(
                self.deps.hypothesis_manager,
                self.deps.progress_monitor,
                self.deps.state_validator,
                self.responses,
                self.transitions,
                attachments=attachments,
                case=case,
                metadata=metadata,
                response_obj=response_obj,
                upload_report=upload_report,
                user_message=user_message,
            )
            # How the prompt fit its budget, counted once per turn and only
            # beside the record that keeps it (#3411).
            record_inputs.fields["prompt_allocation"] = prompt_report.observe(case)

            # System output the user typed into this message, offered back for
            # them to declare (#1930). Here, on the live turn only: the blocks
            # ride the response, not ``state_updates``, so a staged
            # statement-revision replay (which re-applies state updates) can
            # never mint one. The offer never holds the turn's own work back;
            # it reasons from the block as the user's claim. Blocks are located
            # only in what the user typed, never in a chosen chip, a client's
            # generated text or the composed query of a turn carrying only data
            # (#2717); the state request reads the message the turn was given,
            # whoever wrote it.
            chat_data_offer = mint_chat_data_offer(
                case_updated,
                user_message=user_message,
                typed_message=typed_message,
                named_blocks=getattr(response_obj, "chat_data_blocks", None),
                state_report=getattr(response_obj, "system_state_report", None),
                submitted_data=bool(attachments),
                reverse=redaction_ctx.reverse if redaction_ctx else (lambda t: t),
            )
            if chat_data_offer is not None:
                metadata[TURN_METADATA_CHAT_DATA_OFFER] = chat_data_offer.offer_id

            # Step 7: finish the turn in memory. No save: the case commits
            # once, at the service, with the plan's rows (#1882).
            follow_ups, summary_failed, summary_payload = await _finalize_turn(
                self.terminal,
                case_updated=case_updated,
                metadata=metadata,
                plan=plan,
                redaction_ctx=redaction_ctx,
                response_obj=response_obj,
                record_inputs=record_inputs,
            )

            # A synthesized placeholder (#1442) is not the model's reply, so
            # the compositions below start from NOTHING rather than from it:
            # an engine gate notice then stands alone instead of arriving under
            # "[No response generated]", and the turn is a real engine answer
            # rather than a placeholder. Restored below, before the turn record
            # is re-read, only when nothing was composed.
            return await _compose_turn_reply(
                self.deps.llm_provider,
                self.deps.report_service,
                self.deps.repository,
                case_updated=case_updated,
                follow_ups=follow_ups,
                metadata=metadata,
                plan=plan,
                redaction_ctx=redaction_ctx,
                response_obj=response_obj,
                stagnation_str=record_inputs.stagnation_str,
                summary_failed=summary_failed,
                summary_payload=summary_payload,
                validation_repairs=record_inputs.validation_repairs,
                baseline=baseline,
                prompted_state=prompted_state,
                prompt_fallback_reason=prompt_report.fallback_reason,
            )

        except Exception as e:
            # Use LLMErrorHandler's classification instead of duplicating patterns
            is_external = self.deps.llm_error_handler.is_retryable_error(e)

            if is_external:
                logger.warning(
                    f"External service error for case {case.case_id}: {exception_log_name(e)}",
                    extra={"case_id": case.case_id, "turn": case.current_turn},
                )
            else:
                logger.error(
                    f"Error processing turn for case {case.case_id}: {exception_log_name(e)}",
                    exc_info=True,
                    extra={"case_id": case.case_id, "turn": case.current_turn},
                )

            raise MilestoneEngineError(
                f"Turn processing failed: {e}",
                error_code=getattr(e, "error_code", None),
            ) from e

    # =========================================================================
    # Prompt Generation
    # =========================================================================

    # ================================================================
    # Vectorization tracking (v5.2) — mechanical safety nets
    # Same pattern as deep_analysis_count / MAX_DEEP_ANALYSIS above.
    # ================================================================

    #: Re-exported from the tool that owns it so all emission sites
    #: carry the same text and the same rule. They used to hold separate copies (#941).
    _VECTORIZED_SYSTEM_MESSAGE = VECTORIZED_SYSTEM_MESSAGE

    # =========================================================================
    # Response Processing
    # =========================================================================

    # Post-010 (strict evidence model): NO evidence creation during
    # INQUIRY. Evidence presupposes a confirmed claim; during INQUIRY
    # the claim is still being formed. Uploaded files persist in
    # ``case.uploaded_files`` with their preprocessing artifacts
    # (summary, structural_index, data_type, coverage timestamps);
    # the LLM evaluates them and emits ``evidence_to_add`` once the
    # case transitions to INVESTIGATING.
    # See docs/architecture/investigation-engine/
    # evidence-driven-investigation-framework.md §5.

    # =========================================================================
    # Evidence Need apply-layer (Phase 3 of evidence-needs rollout)
    # =========================================================================

    # =========================================================================
    # State Management
    # =========================================================================

    # v3: `_check_fast_track_resolution` and `KB_FAST_TRACK_THRESHOLD` removed.
    # KB-driven cases follow the standard INVESTIGATING path
    # (investigation-lifecycle-logic.md §1.2), and the RESOLVED disposition
    # requires the explicit confirm turn (#722).

    # =========================================================================
    # Helper Methods
    # =========================================================================

    # #1210: ``_create_uploaded_file_from_attachment`` is gone. The engine does
    # not mint ``UploadedFile`` rows — ``investigation_service
    # ._preprocess_attachment`` builds the authoritative row and appends it to
    # the case aggregate before ``process_turn`` runs; the turn's own aggregate
    # save is what persists it (#1878). The row the engine built
    # from the attachment metadata was a strict subset of that one and was
    # discarded on every turn once #1209 gated the append.

    # Post-010: auto-Evidence creation at file-upload time is gone.
    # Under the strict evidence model, files are data (uploaded_files)
    # and evidence is a claim-anchored extract that the LLM produces
    # via evidence_to_add during INVESTIGATING. The previous
    # ``_create_evidence_from_attachment`` and ``_infer_evidence_category``
    # helpers (auto-DOCUMENT path) have been removed.

    # =============================================================================
    # Phase 4 Housekeeping & Helpers
    # =============================================================================


# =============================================================================
# Exceptions
# =============================================================================
