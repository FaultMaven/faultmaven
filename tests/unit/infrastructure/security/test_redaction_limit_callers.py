"""What each caller does when redaction cannot read its text in time.

``DataSanitizer`` then gives none of the text back and raises
``RedactionLimitReached``. No caller may fall back to the text it holds: here
every one of them is given a text that meets the limit, over the real
sanitizer, and nothing of it reaches a model, a store, an error or the log.
One row a caller; the first column is where it redacts.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.api.exception_handlers import global_service_exception_http_exception
from faultmaven.core.investigation.intent_resolver import IntentResolver
from faultmaven.core.investigation.llm_error_handler import ErrorAction, LLMErrorHandler
from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.text_budget import (
    TOOL_RESULT_NOT_READ,
    TOOL_RESULT_WITHHELD,
)
from faultmaven.core.preprocessing.tier2.local_service import LocalTier2Service
from faultmaven.exceptions import LLMException, ServiceException
from faultmaven.infrastructure.security import redaction, redaction_limits
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.security.redaction import (
    RedactionLimitReached,
    RedactionUnavailableError,
)
from faultmaven.infrastructure.security.secrets import reading
from faultmaven.infrastructure.security.secrets.engine import Reading
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.domain.services import out_of_band
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.case_evidence_qa import AnswerFromCaseEvidence
from faultmaven.modules.agent.tools.deep_analysis_tool import DeepAnalysisTool
from faultmaven.modules.agent.tools.kb_tool_adapter import CaseEvidenceQAAdapter
from faultmaven.modules.case.api import title_generation
from faultmaven.modules.knowledge.domain.item_title import sanitize_item_title
from tests.unit.architecture import test_model_refusal_propagates_1998 as turns
from tests.unit.core.investigation import (
    test_rebuilt_prompts_are_redacted_1949 as prompts,
)
from tests.unit.modules.knowledge import (
    test_conversion_model_boundary_redaction_1901 as conversion,
)
from tests.utils import regex_only_sanitizer, sanitize_pii_pinned

pytestmark = [pytest.mark.unit, pytest.mark.security]

#: A text holding this meets the limit.
COSTLY = "zq9costly"
SANITIZER = regex_only_sanitizer()
TEXT = f"the replica rejects {COSTLY} after the upgrade"


@pytest.fixture(autouse=True)
def limit(monkeypatch):
    """The finder's own answer for a text past its deadline."""
    real = redaction.reading.read

    def read(text, **kwargs):
        if COSTLY in text:
            return Reading([], "deadline")
        return real(text, **kwargs)

    monkeypatch.setattr(redaction.reading, "read", read)
    with sanitize_pii_pinned(True):
        yield


@pytest.fixture(autouse=True)
def nothing_in_the_log(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    assert COSTLY not in caplog.text


def _context() -> CaseRedactionContext:
    return CaseRedactionContext(case_id="case_limit", sanitizer=SANITIZER, enabled=True)


class _Router:
    """A model that records every request it is sent."""

    def __init__(self, content: str = "ok") -> None:
        self.calls: list[dict] = []
        self.content = content

    async def route(self, **kwargs):
        self.calls.append(kwargs)
        return turns._llm(self.content)


def _tool_context() -> ToolContext:
    return ToolContext(
        session_id="case_limit",
        case_id="case_limit",
        enterprise_id="ent",
        user_id="user",
        kb_scope_filter={"scope": "global"},
        in_memory_case=None,
        redaction_ctx=_context(),
    )


# --- generation.py: the prompts and the tool results ------------------------


def _generator(calls: list, *, fail_tools: bool = False, tool_result=None):
    async def generate(**kwargs):
        calls.append(kwargs)
        messages = kwargs.get("messages") or []
        if messages and fail_tools:
            raise RuntimeError("provider rejected tools")
        if tool_result and not any(m.get("role") == "tool" for m in messages):
            return prompts._search_call()
        return prompts._schema_call()

    registry = MagicMock()
    registry.get_all_tools.return_value = []
    registry.execute_tool = AsyncMock(return_value=tool_result)
    return prompts._engine(generate, registry=registry).generator


async def test_generation_starting_prompt():
    calls: list = []
    with pytest.raises(Exception) as raised:
        await _generator(calls).generate_structured_output(
            TEXT, prompts._Schema, redaction_ctx=_context()
        )
    assert calls == []
    assert COSTLY not in str(raised.value)
    assert global_service_exception_http_exception(raised.value).status_code == 422


async def test_generation_rebuilt_prompt_after_the_tools_failed():
    """The rebuilt prompt is refused; the one already redacted is sent."""
    calls: list = []
    await _generator(calls, fail_tools=True).generate_structured_output(
        "short prompt",
        prompts._Schema,
        investigation_tools=[prompts._SEARCH_TOOL],
        tool_context=MagicMock(),
        redaction_ctx=_context(),
        fallback_prompt_builder=lambda gathered: TEXT,
    )
    sent = [c for c in calls if not c.get("messages")]
    assert [c["prompt"] for c in sent] == ["short prompt"]
    assert all(COSTLY not in prompts._sent_text(c) for c in calls)


async def test_generation_minimal_prompt_after_an_overflow():
    calls: list = []

    async def generate(**kwargs):
        calls.append(kwargs)
        raise LLMException(
            "prompt is too long: 250000 tokens > 200000 maximum", status_code=400
        )

    case = MagicMock()
    case.case_id = "case_limit"
    with (
        patch(
            "faultmaven.core.investigation.prompts.templates.fallback."
            "get_fallback_prompt_for_case",
            return_value=TEXT,
        ),
        pytest.raises(Exception) as raised,
    ):
        await prompts._engine(generate).generator.generate_structured_output(
            "short prompt",
            prompts._Schema,
            redaction_ctx=_context(),
            case=case,
            user_message="why?",
        )
    assert [c["prompt"] for c in calls] == ["short prompt"]
    assert COSTLY not in str(raised.value)


async def test_generation_tool_result_is_withheld_alone():
    """The model is told so, and the turn goes on."""
    calls: list = []
    result = await _generator(
        calls, tool_result=ToolResult(success=True, data=TEXT)
    ).generate_structured_output(
        "short prompt",
        prompts._Schema,
        investigation_tools=[prompts._SEARCH_TOOL],
        tool_context=MagicMock(),
        redaction_ctx=_context(),
    )
    assert result.agent_response == "done"
    [answer] = [m for m in calls[-1]["messages"] if m.get("role") == "tool"]
    assert TOOL_RESULT_WITHHELD in answer["content"]
    assert all(COSTLY not in prompts._sent_text(c) for c in calls)


async def test_generation_tool_result_that_waited_is_left_out_alone(monkeypatch):
    """Other long texts hold the slot: the result waits its own short time, not
    the turn's, and the model is told it was not read."""
    monkeypatch.setattr(generation, "TOOL_RESULT_WAIT_SECONDS", 0.05)
    waits: list[float] = []

    class Slot(reading.Slot):
        def acquire(self, size, seconds):
            waits.append(seconds)
            return super().acquire(size, seconds)

    monkeypatch.setattr(redaction, "_READING", Slot())
    before = redaction_limits.limit_counts().get(("sanitizer", "busy"), 0)
    calls: list = []
    long_result = "the disk is full\n" * 2_000
    assert redaction._READING.acquire(1, 1.0)
    waits.clear()
    try:
        result = await _generator(
            calls, tool_result=ToolResult(success=True, data=long_result)
        ).generate_structured_output(
            "short prompt",
            prompts._Schema,
            investigation_tools=[prompts._SEARCH_TOOL],
            tool_context=MagicMock(),
            redaction_ctx=_context(),
        )
    finally:
        redaction._READING.release()
    assert waits == [0.05]
    assert result.agent_response == "done"
    [answer] = [m for m in calls[-1]["messages"] if m.get("role") == "tool"]
    assert TOOL_RESULT_NOT_READ in answer["content"]
    assert all("the disk is full" not in prompts._sent_text(c) for c in calls)
    assert redaction_limits.limit_counts()[("sanitizer", "busy")] == before + 1


async def test_an_analyzer_that_is_down_still_fails_the_tool_result(monkeypatch):
    """Only a text that waited is left out: an outage is no such text."""
    monkeypatch.setattr(
        generation,
        "case_redacted_head",
        AsyncMock(side_effect=RedactionUnavailableError("the analyzer is down")),
    )
    with pytest.raises(RedactionUnavailableError):
        await _generator([])._redact_tool_result("a result", _context())


async def test_generation_carried_results():
    carried = await _generator([])._carried_results(
        [
            generation.ToolFinding("search_file", TEXT),
            generation.ToolFinding("search_file", "the disk is full"),
        ],
        _context(),
    )
    assert carried[0] == TOOL_RESULT_WITHHELD
    assert "the disk is full" in carried[1] and len(carried) == 2


# --- The other calls a turn makes -------------------------------------------


async def test_a_turn_answers_422_and_sends_nothing(monkeypatch):
    """The whole turn: the triage and the intent reader stand aside, and the
    prompt refuses it."""
    sent: list = []
    answer = turns._TurnModel.answer

    def recording(self, kwargs):
        sent.append(kwargs)
        return answer(self, kwargs)

    monkeypatch.setattr(turns._TurnModel, "answer", recording)
    monkeypatch.setattr(turns, "_QUERY", TEXT)
    monkeypatch.setattr(turns, "disabled_redaction", lambda case_id: _context())
    with pytest.raises(ServiceException) as raised:
        await turns._turn(False, suggestions=True)
    assert all(COSTLY not in prompts._sent_text(kwargs) for kwargs in sent)
    answer = global_service_exception_http_exception(raised.value)
    assert (answer.status_code, answer.headers["x-error-code"]) == (
        422,
        "REDACTION_LIMIT",
    )
    assert "smaller part" in answer.detail and "Retry-After" not in answer.headers


async def test_the_retry_loop_fails_at_once_and_says_why():
    with pytest.raises(RedactionLimitReached) as raised:
        SANITIZER.sanitize(TEXT)
    result = await LLMErrorHandler().handle_error(raised.value)
    assert (result.action, result.error_code) == (ErrorAction.FAIL, "REDACTION_LIMIT")


async def test_intent_resolver_reads_no_choice():
    router = _Router("1")
    choices = [{"label": "Yes", "payload": "yes", "intent": {"type": "conversation"}}]
    resolver = IntentResolver(router)
    assert await resolver._classify(TEXT, choices, redaction_ctx=_context()) is None
    assert router.calls == []


async def test_out_of_band_triage_reads_incident_work():
    router = _Router("2")
    case = turns._investigating_case(suggestions=False, material=False)
    triage = out_of_band.OutOfBandTriage(router)
    assert await triage._classify(case, TEXT, redaction_ctx=_context()) is None
    assert router.calls == []


async def test_out_of_band_answer_is_the_fixed_one():
    router = _Router()
    case = turns._investigating_case(suggestions=False, material=False)
    answer = await out_of_band.answer_out_of_band(
        router,
        case,
        TEXT,
        out_of_band.OutOfBandKind.OFF_TOPIC,
        redaction_ctx=_context(),
    )
    assert router.calls == [] and COSTLY not in answer
    assert "I can't reach a model" in answer


async def test_document_qa_fails_its_tool():
    class Store:
        async def search(self, **_):
            return [{"content": TEXT, "metadata": {"title": "a.log"}, "score": 0.95}]

    router = _Router()
    adapter = CaseEvidenceQAAdapter(
        AnswerFromCaseEvidence(vector_store=Store(), llm_router=router)
    )
    result = await adapter.execute_with_context(
        {"question": "what fixes it?"}, _tool_context()
    )
    assert router.calls == [] and not result.success
    assert COSTLY not in f"{result.data} {result.error}"


async def test_tier2_deep_analysis_fails_its_tool():
    router = _Router()
    storage = SimpleNamespace(retrieve_file=AsyncMock(return_value=TEXT.encode()))
    context = _tool_context()
    context.in_memory_case = turns._investigating_case(suggestions=False, material=True)
    result = await DeepAnalysisTool(
        LocalTier2Service(router, storage)
    ).execute_with_context(
        {"evidence_id": turns._FILE_ID, "query": "replica rejects"}, context
    )
    storage.retrieve_file.assert_awaited_once()
    assert router.calls == [] and not result.success
    assert COSTLY not in f"{result.data} {result.error}"


async def test_the_router_sends_nothing(monkeypatch):
    provider = turns.FakeProvider([turns._llm("ok")], name="fake")
    router = turns._real_router(provider, monkeypatch)
    from faultmaven.infrastructure.security.model_content import non_case_text

    for sent in (
        {"prompt": non_case_text(TEXT)},
        {"messages": [{"role": "user", "content": non_case_text(TEXT)}]},
    ):
        with pytest.raises(RedactionLimitReached) as raised:
            await router.route(**sent)
        assert COSTLY not in str(raised.value)
    assert provider.calls == []


# --- Titles -----------------------------------------------------------------


def _titled(statement: str):
    case = turns._titled_case()
    case.inquiry.proposed_problem_statement = statement
    return case


async def _title(case, router, monkeypatch):
    service = turns._title_case_service(case)
    monkeypatch.setattr(
        title_generation, "load_case_redaction", AsyncMock(return_value=_context())
    )
    return service, title_generation._generate_and_persist_title(
        case=case,
        case_id=case.case_id,
        user_id="user",
        case_service=service,
        llm_provider=router,
        max_words=8,
        hint=None,
        sanitizer=SANITIZER,
        redis_client=None,
    )


async def test_title_source_makes_no_title(monkeypatch, caplog):
    router = _Router("Replica Rejects Logins")
    service, title = await _title(_titled(TEXT), router, monkeypatch)
    with pytest.raises(title_generation._TitleDisclosureGateUnavailable):
        await title
    assert router.calls == []
    service.update_case.assert_not_awaited()
    # The operator reads which limit it was, not an outage of the analyzer.
    assert "RedactionLimitReached" in {
        getattr(record, "reason", None) for record in caplog.records
    }


async def test_title_candidate_is_not_stored(monkeypatch):
    router = _Router(f"Replica Rejects {COSTLY.title()} Logins")
    monkeypatch.setattr(redaction.reading, "read", _costly_in_any_case())
    service, title = await _title(_titled("the replica is down"), router, monkeypatch)
    with pytest.raises(title_generation._TitleDisclosureGateUnavailable):
        await title
    assert len(router.calls) == 1
    service.update_case.assert_not_awaited()


def _costly_in_any_case():
    read = redaction.reading.read
    return lambda text, **kw: read(COSTLY if COSTLY in text.lower() else text, **kw)


async def test_title_prompt_falls_back_without_the_model(monkeypatch):
    """The prompt alone meets the limit: the title is cut from the sources,
    each read already."""
    marker = "technical support conversation"
    read = redaction.reading.read
    monkeypatch.setattr(
        redaction.reading,
        "read",
        lambda text, **kw: read(COSTLY if marker in text else text, **kw),
    )
    router = _Router("Replica Rejects Logins")
    case = _titled("the replica rejects every login")
    service, title = await _title(case, router, monkeypatch)
    _, source, _ = await title
    assert router.calls == [] and source != "llm"


async def test_item_title_is_not_stored():
    from sqlalchemy import String, column

    from faultmaven.modules.knowledge.exceptions import ItemTitleScrubUnavailable

    with pytest.raises((RedactionLimitReached, ItemTitleScrubUnavailable)) as raised:
        await sanitize_item_title(SANITIZER, TEXT, SimpleNamespace(type=String(512)))
    assert COSTLY not in str(raised.value)


# --- Knowledge --------------------------------------------------------------


async def test_knowledge_query_is_not_searched():
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        KnowledgeService,
    )

    store = MagicMock()
    store.hybrid_search = AsyncMock(return_value=[])
    service = KnowledgeService.__new__(KnowledgeService)
    service._sanitizer = SANITIZER
    service._vector_store = store
    service._tracer = MagicMock()
    with pytest.raises(RedactionLimitReached):
        await service.search_knowledge(TEXT)
    store.hybrid_search.assert_not_awaited()


@pytest.mark.parametrize(
    "stage, sent",
    [
        ("triage", []),
        ("analysis", ["triage"]),
        ("conversion", ["triage", "analysis"]),
    ],
)
async def test_conversion_stops_at_the_call(stage, sent, tmp_path, monkeypatch):
    """``document_preprocessor``, ``pipeline`` and ``conversion_service``: the
    text one call sends meets the limit, and no later call is made."""
    marker, read = conversion.STAGE_MARKERS[stage], redaction.reading.read
    monkeypatch.setattr(
        redaction.reading,
        "read",
        lambda text, **kw: read(COSTLY if marker in text else text, **kw),
    )
    router = conversion.RecordingRouter()
    with pytest.raises(RedactionLimitReached) as raised:
        await conversion._convert_document(tmp_path, router, SANITIZER)
    assert router.stages() == sent
    assert global_service_exception_http_exception(raised.value).status_code == 422


async def test_the_conversion_route_answers_422(monkeypatch, tmp_path):
    from fastapi import HTTPException

    marker, read = conversion.STAGE_MARKERS["analysis"], redaction.reading.read
    monkeypatch.setattr(
        redaction.reading,
        "read",
        lambda text, **kw: read(COSTLY if marker in text else text, **kw),
    )
    monkeypatch.setattr(
        turns, "sanitize_pii_pinned", lambda value: sanitize_pii_pinned(True)
    )
    with pytest.raises(HTTPException) as raised:
        await turns._convert_route(False, 1)
    assert raised.value.status_code == 422
    assert raised.value.headers["x-error-code"] == "REDACTION_LIMIT"


# --- What an operator sees --------------------------------------------------


def test_the_limit_is_counted():
    before = redaction_limits.limit_counts().get(("sanitizer", "deadline"), 0)
    with pytest.raises(RedactionLimitReached, match="analyzer is not involved"):
        SANITIZER.sanitize({"note": [TEXT]})
    assert redaction_limits.limit_counts()[("sanitizer", "deadline")] == before + 1
