"""Runbook dedup must never conclude a negative from a search that never ran (#944).

Two independent sites concluded "no similar runbook exists" without issuing a
valid query, and both were live with a completely healthy stack:

1. ``ReportRecommendationService`` searched with ``[]`` as the embedding.
   ChromaDB rejects a 0-dim vector; the error was swallowed; the service read
   the resulting ``[]`` as "none found" and answered ``action="generate"``
   every single time.
2. ``terminal_transitions`` probed ``hasattr(runbook_kb, "search_by_text")`` —
   permanently False, since no such method existed — then called
   ``search_runbooks(query_text=...)`` against a signature taking
   ``query_embedding``, raising ``TypeError`` into an ``except`` returning [].

The tests below therefore check two distinct properties:

- **The query is actually issued** — a real 1024-dim vector, under the
  searching principal's scope filter. Asserting only on the returned
  recommendation would pass against both the broken and the fixed code,
  because both return "generate" when the KB is genuinely empty. That is the
  trap that let this rot silently, so the signature/arguments are pinned
  directly.
- **A search that could not run never reads as "none found"**.

fm#1030 additions: dedup reads the LIVE writer's rows under the KB scope
model, and the auto-"reuse"/EXISTING_COVERS verdict is withheld (owner
decision) — a strong match is surfaced by title and score for the user to
judge. Both are pinned here.
"""

import asyncio
import inspect
from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.core.investigation import terminal_transitions as tt
from faultmaven.core.investigation.milestone_engine.dependencies import EngineDeps
from faultmaven.core.investigation.milestone_engine.turn_commit import TurnCommitPlan
from faultmaven.infrastructure.knowledge.runbook_kb import RunbookKnowledgeBase
from faultmaven.infrastructure.query_embedder import QueryEmbedUnavailable
from faultmaven.models.exceptions import KnowledgeBaseError
from faultmaven.models.report import RunbookMatch
from faultmaven.modules.report.domain.services.report_recommendation_service import (
    ReportRecommendationService,
)
from tests.utils import admit_every_parent

pytestmark = [pytest.mark.unit]

_EMBED_QUERY = "faultmaven.infrastructure.query_embedder.embed"

_SCOPE = {
    "$or": [
        {
            "$and": [
                {"scope": "global"},
                {"enterprise_id": {"$in": ["org-1", STANDALONE_ENTERPRISE_ID]}},
            ]
        },
        {"$and": [{"owner_id": "user-1"}, {"enterprise_id": "org-1"}]},
    ]
}


async def _scope_resolver():
    return dict(_SCOPE)


def _kb(search_result=None) -> RunbookKnowledgeBase:
    kb = RunbookKnowledgeBase(vector_store=MagicMock(), admit=admit_every_parent)
    kb.search_runbooks = AsyncMock(return_value=search_result or [])
    return kb


def _case() -> MagicMock:
    case = MagicMock()
    case.runbook_use = "all"
    case.case_id = "case-1"
    case.title = "Pods OOMKilled after deploy"
    case.description = "memory limit too low"
    case.user_id = "user-1"
    case.effective_driver_id = "user-1"  # the creator drives
    case.organization_id = "org-1"
    case.tags = ["oom"]
    case.root_cause_conclusion = None
    case.solutions = []
    return case


# ---------------------------------------------------------------------------
# The search must actually be issued
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recommendation_issues_a_real_embedding_under_the_requesters_scope():
    """Pins the arguments, not just the verdict.

    The old code reached the same ``action="generate"`` while passing ``[]``
    as the embedding, so a verdict-only assertion cannot tell the fix from
    the defect.
    """
    kb = _kb()
    service = ReportRecommendationService(runbook_kb=kb, knowledge_service=None)

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        await service.get_available_report_types(
            case=_case(),
            requester_user_id="user-1",
            requester_enterprise_id="org-1",
        )

    kwargs = kb.search_runbooks.await_args.kwargs
    assert (
        len(kwargs["query_embedding"]) == 1024
    ), "the runbook search is still being issued without a usable embedding"
    assert kwargs["scope_filter"] == _SCOPE, "requester scope predicate lost"


@pytest.mark.asyncio
async def test_terminal_dedup_issues_a_real_query():
    """The terminal-resolution arm, which previously never queried at all."""
    kb = _kb()

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        await tt._find_similar_runbooks_for_case(_case(), kb, dict(_SCOPE))

    assert kb.search_runbooks.await_count == 1, "dedup still never queries"
    kwargs = kb.search_runbooks.await_args.kwargs
    assert len(kwargs["query_embedding"]) == 1024
    assert kwargs["scope_filter"] == _SCOPE


def test_search_by_text_exists_with_the_signature_both_callers_use():
    """The `hasattr` probe is gone, so a rename now breaks loudly. This pins
    the contract that made the probe silently False for so long."""
    sig = inspect.signature(RunbookKnowledgeBase.search_by_text)
    assert "query_text" in sig.parameters
    assert "scope_filter" in sig.parameters
    assert sig.parameters["scope_filter"].kind is inspect.Parameter.KEYWORD_ONLY


# ---------------------------------------------------------------------------
# A search that could not run is never "none found"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unavailable_embedder_refuses_instead_of_recommending_generate():
    service = ReportRecommendationService(runbook_kb=_kb(), knowledge_service=None)

    with patch(
        _EMBED_QUERY, new=AsyncMock(side_effect=QueryEmbedUnavailable("no model"))
    ):
        with pytest.raises(KnowledgeBaseError) as excinfo:
            await service.get_available_report_types(
                case=_case(),
                requester_user_id="user-1",
                requester_enterprise_id="org-1",
            )

    assert "No similar runbooks found" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_chromadb_failure_is_not_flattened_into_no_similar_runbooks():
    vector_store = MagicMock()
    vector_store.query_by_embedding = AsyncMock(side_effect=RuntimeError("unreachable"))
    kb = RunbookKnowledgeBase(vector_store=vector_store, admit=admit_every_parent)

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        with pytest.raises(KnowledgeBaseError):
            await kb.search_by_text(query_text="oom", scope_filter=dict(_SCOPE))


@pytest.mark.asyncio
async def test_failed_dedup_yields_a_caveat_not_a_clean_suggestion(ready_case):
    """``SUGGEST`` means "checked, nothing similar". An unchecked case must not
    reach it, or the verdict states a dedup result never obtained."""
    kb = _kb()

    with patch(
        _EMBED_QUERY, new=AsyncMock(side_effect=QueryEmbedUnavailable("no model"))
    ):
        suggestion = await tt.evaluate_runbook_suggestion(
            ready_case, kb, scope_resolver=_scope_resolver
        )

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "could not check" in suggestion.message


@pytest.mark.asyncio
async def test_an_unreadable_result_set_caveat_names_the_right_remedy(ready_case):
    """The caveat must not tell the user to wait for something already working.

    Every other dedup failure is transient and clears on retry.
    ``RUNBOOK_RESULTS_UNREADABLE`` never does: the knowledge base answered, and
    the closest runbooks stay unreadable until someone re-indexes them. Saying
    "the knowledge base search is unavailable" points at a subsystem that is
    not broken.

    This is the agent-facing half of the fix made for the HTTP 503. It was
    missed the first time and nothing failed — the message had no test.
    """
    kb = _kb()
    kb.search_by_text = AsyncMock(
        side_effect=KnowledgeBaseError(
            "matched rows could not be read",
            error_code="RUNBOOK_RESULTS_UNREADABLE",
        )
    )

    suggestion = await tt.evaluate_runbook_suggestion(
        ready_case, kb, scope_resolver=_scope_resolver
    )

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "could not check" in suggestion.message
    assert "need re-indexing" in suggestion.message
    assert "knowledge base search is unavailable" not in suggestion.message


@pytest.mark.asyncio
async def test_a_skipped_dedup_blames_nothing(ready_case):
    """No knowledge base wired: the search did not run, nothing is broken.

    The remedy flags are only ever ASSIGNED in the exception handler, so every
    path that never raises — no KB, no scope resolver, too little case content —
    keeps their initial values. Flipping either initialiser is invisible to a
    test that exercises only the raising path: with ``dedup_unreadable``
    initialised ``True`` this caveat claimed runbooks "need re-indexing" for a
    knowledge base that does not exist, and 129 tests passed.
    """
    suggestion = await tt.evaluate_runbook_suggestion(ready_case, runbook_kb=None)

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "did not run" in suggestion.message
    assert "re-indexing" not in suggestion.message
    assert "unavailable" not in suggestion.message


@pytest.mark.asyncio
async def test_a_case_with_no_usable_enterprise_is_a_skip_not_an_outage(ready_case):
    """#1775: every arm of the dedup scope carries the case's enterprise, so a
    case with none cannot be searched honestly — and retrying never supplies
    one. That is the "did not run" skip (#912), not "unavailable"; neither the
    resolver nor the search runs."""
    ready_case.enterprise_id = None
    kb = _kb()
    resolver = AsyncMock(side_effect=AssertionError("resolver must not run"))

    suggestion = await tt.evaluate_runbook_suggestion(
        ready_case, kb, scope_resolver=resolver
    )

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "did not run" in suggestion.message
    assert "unavailable" not in suggestion.message
    resolver.assert_not_awaited()
    kb.search_runbooks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_transient_dedup_failure_keeps_the_unavailable_wording(ready_case):
    """The transient causes keep the wording that fits them.

    Pins the other side of the branch: without it, always emitting the
    re-indexing text would satisfy the test above while misdescribing every
    genuine outage.
    """
    kb = _kb()
    kb.search_by_text = AsyncMock(
        side_effect=KnowledgeBaseError(
            "chromadb unreachable", error_code="RUNBOOK_SEARCH_FAILED"
        )
    )

    suggestion = await tt.evaluate_runbook_suggestion(
        ready_case, kb, scope_resolver=_scope_resolver
    )

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "knowledge base search is unavailable" in suggestion.message
    assert "re-indexing" not in suggestion.message


@pytest.mark.asyncio
async def test_absent_kb_also_yields_a_caveat(ready_case):
    suggestion = await tt.evaluate_runbook_suggestion(ready_case, runbook_kb=None)

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "could not check" in suggestion.message


@pytest.mark.asyncio
async def test_a_clean_dedup_still_reaches_plain_suggest(ready_case):
    """The gate must be able to PASS.

    Without this, always returning the caveat would satisfy every assertion
    above while destroying the feature — "checked, nothing similar found" is a
    real and useful verdict that must stay reachable.
    """
    kb = _kb()

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        suggestion = await tt.evaluate_runbook_suggestion(
            ready_case, kb, scope_resolver=_scope_resolver
        )

    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST


@pytest.mark.asyncio
async def test_an_existing_similar_runbook_is_still_detected(ready_case):
    """The other direction of the same gate: dedup must still be able to FIRE."""
    match = RunbookMatch(
        item_id="kb-1",
        title="OOMKilled recovery",
        scope="global",
        similarity_score=0.91,
    )
    kb = _kb(search_result=[match])

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        suggestion = await tt.evaluate_runbook_suggestion(
            ready_case, kb, scope_resolver=_scope_resolver
        )

    assert suggestion.verdict == tt.RunbookSuggestion.SIMILAR_FOUND
    assert "OOMKilled recovery" in suggestion.message
    assert "91%" in suggestion.message


# ---------------------------------------------------------------------------
# The similar-match verdict: no coverage claim, and no rhetorical question
# (owner decision + fm#1030 review CORE 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_even_a_near_perfect_match_never_claims_coverage(ready_case):
    """Best-chunk-max detects OVERLAP, not whole-runbook equivalence, and the
    old ≥0.85 auto-suppression threshold never fired against any real
    distribution. However strong the match, the verdict names the candidate
    without ASSERTING it covers the case — there is no EXISTING_COVERS
    verdict left to return, and the wording states overlap explicitly."""
    match = RunbookMatch(
        item_id="kb-1",
        title="OOMKilled recovery",
        scope="global",
        similarity_score=0.99,
    )
    kb = _kb(search_result=[match])

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        suggestion = await tt.evaluate_runbook_suggestion(
            ready_case, kb, scope_resolver=_scope_resolver
        )

    assert not hasattr(tt.RunbookSuggestion, "EXISTING_COVERS")
    assert suggestion.verdict == tt.RunbookSuggestion.SIMILAR_FOUND
    assert "not full coverage" in suggestion.message
    assert "already covered" not in suggestion.message


def _similar_match_kb() -> RunbookKnowledgeBase:
    return _kb(
        search_result=[
            RunbookMatch(
                item_id="kb-1",
                title="OOMKilled recovery",
                scope="global",
                similarity_score=0.91,
            )
        ]
    )


@pytest.mark.asyncio
async def test_a_similar_match_stops_creation_and_offers_generate_anyway(
    ready_case, monkeypatch
):
    """The engine-level half of the stop: on SIMILAR_FOUND, NO draft is
    created on this turn, the candidate is named, and the follow-up carries
    the explicit "generate anyway" payload so the question is answerable on
    the next turn. Without this, the ≥0.70 band asked "generate a new one, or
    review first?" and then created the draft in the same breath — a
    rhetorical question with the duplicate already made (fm#1030 review,
    CORE 2)."""
    from faultmaven.core.investigation.milestone_engine.terminal_replies import (
        GENERATE_RUNBOOK_ANYWAY_PAYLOAD,
    )

    engine = _engine_for_creation()
    engine.deps.runbook_kb = _similar_match_kb()

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        result = await engine.runbooks.handle_runbook_creation(
            ready_case, metadata={}, plan=TurnCommitPlan()
        )

    engine.runbooks._run_runbook_conversion.assert_not_called()
    assert "OOMKilled recovery" in result["agent_response"]
    assert "Creating a runbook draft" not in result["agent_response"]
    # The location clause is true after a hand-off on a terminal case: a later
    # reader resolves "whoever drove the case at that point", not "the driver".
    assert (
        "The existing runbook is in the knowledge searched for whoever drove "
        "the case at that point; review it there, or generate a new one anyway."
    ) in result["agent_response"]
    payloads = [s.get("payload") for s in result["suggested_follow_ups"]]
    assert GENERATE_RUNBOOK_ANYWAY_PAYLOAD in payloads, (
        "the stop turn must carry the affordance that makes the question "
        "answerable on the next turn"
    )


@pytest.mark.asyncio
async def test_generate_anyway_proceeds_past_the_similar_match(ready_case, monkeypatch):
    """The user has seen the candidate and chosen: ``dedup_confirmed=True``
    waives the similar-match stop (and only that stop) and the draft is
    created. Without this the stop turn's question would be unanswerable —
    clicking the affordance would just re-run dedup and stop again."""
    engine = _engine_for_creation()
    engine.deps.runbook_kb = _similar_match_kb()

    monkeypatch.setattr(
        "faultmaven.modules.knowledge.domain.models.conversion."
        "CaseConversionRequest.from_case",
        classmethod(lambda cls, case, scope="personal": MagicMock()),
    )

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        result = await engine.runbooks.handle_runbook_creation(
            ready_case, metadata={}, dedup_confirmed=True, plan=TurnCommitPlan()
        )

    assert "Creating a runbook draft" in result["agent_response"]


@pytest.mark.asyncio
async def test_the_confirm_payload_dispatches_with_dedup_confirmed():
    """The exact-match dispatch routes the "generate anyway" payload back
    into creation with ``dedup_confirmed=True`` — same click-only side-effect
    policy as every other terminal action."""
    from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
    from faultmaven.core.investigation.milestone_engine.runbook_creation import (
        RunbookCreator,
    )
    from faultmaven.core.investigation.milestone_engine.terminal_replies import (
        GENERATE_RUNBOOK_ANYWAY_PAYLOAD,
    )
    from faultmaven.core.investigation.milestone_engine.terminal_turns import (
        TerminalTurnHandler,
    )
    from faultmaven.modules.case.contracts import CaseState

    engine = MilestoneEngine.__new__(MilestoneEngine)
    engine.deps = EngineDeps()
    engine.runbooks = RunbookCreator(
        case_locks=defaultdict(asyncio.Lock), deps=engine.deps
    )
    engine.runbooks.handle_runbook_creation = AsyncMock(return_value={"routed": True})
    engine.terminal = TerminalTurnHandler(
        deps=engine.deps, generator=None, runbooks=engine.runbooks
    )
    case = MagicMock()
    case.runbook_use = "all"
    case.state = CaseState.RESOLVED

    plan = TurnCommitPlan()
    result = await engine.terminal.process_terminal_turn(
        case,
        GENERATE_RUNBOOK_ANYWAY_PAYLOAD,
        metadata={},
        plan=plan,
        redaction_ctx=None,
    )

    assert result == {"routed": True}
    engine.runbooks.handle_runbook_creation.assert_awaited_once_with(
        case, {}, plan=plan, dedup_confirmed=True
    )


@pytest.mark.asyncio
async def test_the_plain_generate_payload_still_stops_on_a_similar_match(
    ready_case, monkeypatch
):
    """The backstop's PRIMARY entry, pinned end-to-end through the dispatch.

    The stop tests above call ``_handle_runbook_creation`` directly, so a
    one-line regression at the dispatch site — the plain "Generate a runbook"
    payload passing ``dedup_confirmed=True``, or the parameter's default
    flipping — would silently restore same-turn duplicate creation with every
    one of them green (fm#1030 review, survivor M-D). This dispatches the
    ordinary payload through ``_process_terminal_turn`` and asserts the stop
    actually happens: nothing created, the similar-match message returned.
    """
    from faultmaven.core.investigation.milestone_engine.terminal_replies import (
        GENERATE_RUNBOOK_PAYLOAD,
    )
    from faultmaven.modules.case.contracts import CaseState

    engine = _engine_for_creation()
    engine.deps.runbook_kb = _similar_match_kb()
    ready_case.state = CaseState.RESOLVED

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        result = await engine.terminal.process_terminal_turn(
            ready_case,
            GENERATE_RUNBOOK_PAYLOAD,
            metadata={},
            plan=TurnCommitPlan(),
            redaction_ctx=None,
        )

    engine.runbooks._run_runbook_conversion.assert_not_called()
    assert "OOMKilled recovery" in result["agent_response"]
    assert "Creating a runbook draft" not in result["agent_response"]


@pytest.mark.asyncio
async def test_the_recommendation_service_never_answers_reuse():
    """The route-side half of the same decision: a 0.99 best match yields
    ``review_or_generate`` with an honest KB-item ref, never ``reuse`` — and
    the action Literal no longer admits "reuse" at all."""
    from faultmaven.modules.case.contracts import RunbookRecommendation

    match = RunbookMatch(
        item_id="kb-1",
        title="OOMKilled recovery",
        scope="global",
        similarity_score=0.99,
    )
    service = ReportRecommendationService(runbook_kb=_kb(), knowledge_service=None)

    rec = service._generate_runbook_recommendation([match])

    assert rec.action == "review_or_generate"
    assert rec.existing_runbook.item_id == "kb-1"
    assert rec.existing_runbook.title == "OOMKilled recovery"
    assert rec.existing_runbook.scope == "global"
    assert rec.similarity_score == pytest.approx(0.99)
    with pytest.raises(Exception):
        RunbookRecommendation(action="reuse", reason="should not validate")


# ---------------------------------------------------------------------------
# The caveat must reach the USER, not just the verdict object
# ---------------------------------------------------------------------------


def _resolved_case() -> MagicMock:
    case = _case()
    case.root_cause_conclusion = MagicMock(root_cause="memory limit too low")
    solution = MagicMock()
    solution.title = "raise the limit"
    case.solutions = [solution]
    return case


@pytest.fixture
def ready_case(monkeypatch):
    """A case whose content readiness is READY.

    ``assess_runbook_readiness`` is pinned rather than satisfied for real: it
    requires a CONFIRMED cause-assurance grade backed by a causal graph, which
    is a large, unrelated fixture. These tests are about the *dedup* factor, so
    readiness is held constant to isolate it — the readiness logic has its own
    coverage elsewhere.
    """
    monkeypatch.setattr(
        tt,
        "assess_runbook_readiness",
        lambda case: MagicMock(verdict=tt.RunbookReadiness.READY, message="ready"),
    )
    return _resolved_case()


def _engine_for_creation() -> "object":
    from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
    from faultmaven.core.investigation.milestone_engine.runbook_creation import (
        RunbookCreator,
    )

    engine = MilestoneEngine.__new__(MilestoneEngine)
    engine.deps = EngineDeps()
    engine.deps.knowledge_service = MagicMock()
    engine.deps.runbook_kb = _kb()
    engine.deps.team_service = None
    engine.deps.share_repository = None
    engine.deps.conversion_service = MagicMock()
    engine.deps.conversion_service.get_conversion_by_case = AsyncMock(return_value=None)
    # report_service/repository stay unset (None): _remaining_regens_for, now
    # a plain function, returns its documented default (MAX_REGENERATIONS)
    # when either is unavailable rather than reaching a real repository --
    # no test here asserts on the exact count, only that creation succeeds.
    engine.runbooks = RunbookCreator(
        case_locks=defaultdict(asyncio.Lock), deps=engine.deps
    )
    engine.runbooks._run_runbook_conversion = AsyncMock()
    from faultmaven.core.investigation.milestone_engine.terminal_turns import (
        TerminalTurnHandler,
    )

    engine.terminal = TerminalTurnHandler(
        deps=engine.deps, generator=None, runbooks=engine.runbooks
    )
    return engine


@pytest.mark.asyncio
async def test_the_dedup_caveat_reaches_the_user_visible_turn(ready_case, monkeypatch):
    """Asserts on ``agent_response`` — the text the user actually reads.

    The tests above assert on ``suggestion.message``, an intermediate return
    value. That is insufficient on its own: ``_handle_runbook_creation``
    surfaces ``suggestion.message`` for NOT_READY only, so a
    SUGGEST_WITH_CAVEATS message can be produced correctly and still never be
    shown — the verdict-object assertions would pass while the user is told,
    unqualified, that a draft is being created. That is the same
    assert-on-an-intermediate mistake this campaign exists to close, so the
    property is pinned at the surface.
    """
    engine = _engine_for_creation()

    monkeypatch.setattr(
        "faultmaven.modules.knowledge.domain.models.conversion."
        "CaseConversionRequest.from_case",
        classmethod(lambda cls, case, scope="personal": MagicMock()),
    )

    with patch(
        _EMBED_QUERY, new=AsyncMock(side_effect=QueryEmbedUnavailable("no model"))
    ):
        result = await engine.runbooks.handle_runbook_creation(
            ready_case, metadata={}, plan=TurnCommitPlan()
        )

    assert "could not check" in result["agent_response"], (
        "the dedup caveat never reached the user — the turn claims a draft is "
        "being created with no mention that duplicates were not ruled out"
    )


@pytest.mark.asyncio
async def test_a_clean_dedup_turn_carries_no_caveat(ready_case, monkeypatch):
    """The gate must be able to pass: a real, empty dedup adds no warning."""
    engine = _engine_for_creation()

    monkeypatch.setattr(
        "faultmaven.modules.knowledge.domain.models.conversion."
        "CaseConversionRequest.from_case",
        classmethod(lambda cls, case, scope="personal": MagicMock()),
    )

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        result = await engine.runbooks.handle_runbook_creation(
            ready_case, metadata={}, plan=TurnCommitPlan()
        )

    assert "could not check" not in result["agent_response"]


# ---------------------------------------------------------------------------
# A search that was never ISSUED is also not "nothing found"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_case_with_no_query_content_did_not_check_for_duplicates(ready_case):
    """``_find_similar_runbooks_for_case`` returns without searching when the
    case yields no query text. That is "unchecked", not "checked and clean", so
    it must not reach the plain SUGGEST verdict."""
    ready_case.title = None
    ready_case.root_cause_conclusion = None
    ready_case.solutions = []
    kb = _kb()

    with patch(_EMBED_QUERY, new=AsyncMock(return_value=[0.1] * 1024)):
        suggestion = await tt.evaluate_runbook_suggestion(
            ready_case, kb, scope_resolver=_scope_resolver
        )

    assert kb.search_runbooks.await_count == 0, "expected no search to be issued"
    assert suggestion.verdict == tt.RunbookSuggestion.SUGGEST_WITH_CAVEATS
    assert "could not check" in suggestion.message
