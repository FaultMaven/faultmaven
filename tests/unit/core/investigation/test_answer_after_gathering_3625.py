"""#3625: where tools switch a model's reasoning off, the tool loop only
gathers and a call without tools writes the answer.

``gpt-6-luna`` takes function tools only with ``reasoning_effort: "none"``, so
an answer given through the loop's schema tool is never reasoned: on the
reported case it kept asking for output it had been shown instead of proposing
the fix. The bar here: on such a model the loop is offered no way to answer, the
answer call carries no tools and sees what the tools returned, and every other
model's requests are what they were.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.api.exception_handlers import llm_service_error_http_exception
from faultmaven.core.investigation import turn_budget
from faultmaven.core.investigation.milestone_engine import (
    generation,
    turn_generation,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    FINISH_GATHERING_TOOL,
    _build_da_system_instruction,
)
from faultmaven.core.investigation.prompts.templates import (
    blocks,
    diagnosis,
    inquiry,
    investigation,
    treatment,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    PromptReport,
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.exceptions import LLMException, ServiceException
from faultmaven.infrastructure.llm.providers.base import (
    LLMResponse,
    StopReason,
    ToolCall,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputMode,
    StructuredOutputStrategy,
)
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import KbCitations
from faultmaven.modules.case.contracts import Case, CaseState, InvestigationStage
from faultmaven.utils import model_context
from faultmaven.utils.token_estimation import estimate_tokens
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_fallback_keeps_tool_results_3253 import _case
from tests.unit.core.investigation.test_rebuilt_prompts_are_redacted_1949 import (
    _SEARCH_TOOL,
    PSEUDONYM,
    RAW,
    _MarkingRedaction,
    _Schema,
)

pytestmark = pytest.mark.unit

FOUND = "labels: app=frontend"


def _response(*calls, content="", stop=StopReason.UNKNOWN, thinking=None):
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=10,
        response_time_ms=1,
        thinking_tokens=thinking,
        stop_reason=stop,
        tool_calls=[
            ToolCall(
                id=f"call_{i}_{name}",
                type="function",
                function={"name": name, "arguments": json.dumps(args)},
            )
            for i, (name, args) in enumerate(calls)
        ]
        or None,
    )


SEARCH = ("search_file", {"query": "labels"})
FINISH = (FINISH_GATHERING_TOOL, {})


def _answer(text="Allow the frontend.", **kw):
    return _response(content=json.dumps({"agent_response": text}), **kw)


class _Provider:
    """Answers from a script and records each request; no model is called."""

    provider_name = "test"

    def __init__(self, *script, disables_reasoning=True):
        self.script = list(script)
        self.requests: list[dict] = []
        self.disables_reasoning = disables_reasoning

    def supports_tool_calling(self, model=None):
        return True

    def tools_disable_reasoning(self, model=None):
        return self.disables_reasoning

    def get_structured_output_capability(self, model=None):
        return StructuredOutputCapability.STRICT

    def get_structured_output_strategy(self, schema, model=None):
        return StructuredOutputStrategy(
            capability=StructuredOutputCapability.STRICT,
            mode=StructuredOutputMode.JSON_SCHEMA_STRICT,
            include_schema_in_prompt=False,
            response_format={"type": "json_schema"},
        )

    async def route(self, **kwargs):
        # The loop appends to the list it sent: keep what this request held.
        self.requests.append({**kwargs, "messages": [*kwargs.get("messages", [])]})
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        return step

    @property
    def gathering(self):
        return [r for r in self.requests if r.get("tools")]

    @property
    def answers(self):
        return [r for r in self.requests if not r.get("tools")]


async def _run(
    provider,
    *results,
    tool="search_file",
    builder=lambda gathered, **kw: "REBUILT\n" + "\n".join(gathered),
    citations=None,
    redaction_ctx=None,
    da=None,
    **kw,
):
    registry = MagicMock()
    registry.get_all_tools.return_value = []
    registry.execute_tool = AsyncMock(
        side_effect=[
            (
                r
                if isinstance(r, (ToolResult, Exception))
                else ToolResult(success=True, data=r)
            )
            for r in results
        ]
    )
    repo = MagicMock()
    repo.save = AsyncMock()
    engine = MilestoneEngine(
        llm_provider=provider,
        repository=repo,
        investigation_tools=registry,
        da_target=(lambda: (da, "da-model")) if da is not None else None,
    )
    engine.deps.llm_error_handler.calculate_delay = lambda retry_count: 0.0
    result = await engine.generator.generate_structured_output(
        "LOOP PROMPT",
        _Schema,
        investigation_tools=[
            {"type": "function", "function": {**_SEARCH_TOOL["function"], "name": tool}}
        ],
        tool_context=SimpleNamespace(kb_citations=citations or KbCitations()),
        redaction_ctx=redaction_ctx or disabled_redaction(),
        fallback_prompt_builder=builder,
        **kw,
    )
    return result, registry


def _tool_names(request):
    return [t["function"]["name"] for t in request["tools"]]


# ---------------------------------------------------------------------------
# The split
# ---------------------------------------------------------------------------


async def test_the_answer_is_a_call_without_tools_that_sees_the_results():
    provider = _Provider(_response(SEARCH), _response(FINISH), _answer())

    result, _ = await _run(provider, FOUND, force_tool_use=True)

    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 2
    for request in provider.gathering:
        # Nothing the loop is offered can carry an answer.
        assert _tool_names(request) == ["search_file", FINISH_GATHERING_TOOL]
    (answer,) = provider.answers
    assert answer["prompt"] == f"REBUILT\n{FOUND}"
    assert answer["response_format"] == {"type": "json_schema"}
    # No intent: the provider's default for a structured call applies.
    assert "reasoning_intent" not in answer


async def test_a_model_that_reasons_beside_tools_still_answers_in_the_loop():
    provider = _Provider(
        _response(SEARCH),
        _response(("_Schema", {"agent_response": "In the loop."})),
        disables_reasoning=False,
    )

    result, _ = await _run(provider, FOUND, force_tool_use=True)

    assert result.agent_response == "In the loop."
    assert provider.answers == []
    assert _tool_names(provider.gathering[0]) == ["search_file", "_Schema"]


async def test_a_provider_without_the_capability_method_is_not_split():
    provider = _Provider(_response(("_Schema", {"agent_response": "Loop."})))
    provider.tools_disable_reasoning = None
    assert (await _run(provider))[0].agent_response == "Loop."


async def test_without_a_builder_the_loop_answers():
    """The answer would have neither the results nor a prompt for no tools."""
    provider = _Provider(_response(("_Schema", {"agent_response": "Loop."})))
    assert (await _run(provider, builder=None))[0].agent_response == "Loop."


async def test_a_terminal_case_is_not_split():
    generator = MilestoneEngine(
        _Provider(_answer()), MagicMock(), investigation_tools=None
    ).generator
    assert generator._answers_after_gathering(SimpleNamespace(is_terminal=True)) is (
        False
    )
    assert generator._answers_after_gathering(SimpleNamespace(is_terminal=False))


# ---------------------------------------------------------------------------
# Every way gathering ends, the answer is asked
# ---------------------------------------------------------------------------


async def test_a_text_reply_ends_gathering_and_is_not_the_answer():
    provider = _Provider(_response(content="The labels are missing."), _answer())
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 1


async def test_a_forced_call_answered_in_text_is_asked_once_more_for_a_tool():
    provider = _Provider(
        _response(content="I think..."), _response(SEARCH), _response(FINISH), _answer()
    )
    await _run(provider, FOUND, force_tool_use=True)
    nudge = provider.gathering[1]["messages"][-1]["content"]
    assert FINISH_GATHERING_TOOL in nudge and "agent_response" not in nudge
    assert FOUND in provider.answers[0]["prompt"]


async def test_the_last_round_is_the_answer_not_a_forced_finish():
    rounds = generation.StructuredOutputGenerator.MAX_TOOL_ITERATIONS
    provider = _Provider(*[_response(SEARCH)] * rounds, _answer())
    await _run(provider, *[FOUND] * rounds)
    assert len(provider.gathering) == rounds
    assert len(provider.answers) == 1


async def test_a_tool_called_beside_the_finish_call_still_runs():
    provider = _Provider(_response(SEARCH, FINISH), _answer())
    _, registry = await _run(provider, FOUND)
    registry.execute_tool.assert_awaited_once()
    assert len(provider.gathering) == 1
    assert FOUND in provider.answers[0]["prompt"]


async def test_a_refused_gathering_call_is_not_reissued():
    provider = _Provider(_response(stop=StopReason.CONTENT_FILTER), _answer())
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.gathering) == 1


async def test_a_gathering_call_that_fails_keeps_what_was_found():
    provider = _Provider(
        _response(SEARCH), LLMException("boom", status_code=500), _answer()
    )
    result, _ = await _run(provider, FOUND)
    assert result.agent_response == "Allow the frontend."
    assert FOUND in provider.answers[0]["prompt"]


async def test_the_answer_prompt_is_redacted():
    provider = _Provider(_response(SEARCH), _response(FINISH), _answer())
    await _run(
        provider,
        f"owner {RAW}",
        builder=lambda gathered, **kw: f"{RAW}\n" + "\n".join(gathered),
        redaction_ctx=_MarkingRedaction(),
    )
    assert provider.answers[0]["prompt"] == f"{PSEUDONYM}\nowner {PSEUDONYM}"


# ---------------------------------------------------------------------------
# What the answer is given
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shown", [True, False])
async def test_a_runbook_is_cited_only_when_the_answer_was_shown_it(shown):
    entry = {"title": "NetworkPolicy", "parent_document_id": "rb_1"}
    citations = KbCitations()
    citations.start_loop = lambda: None  # keep the entry the tool would add
    citations.add([entry])
    provider = _Provider(
        _response(("kb_qa", {"question": "q"})), _response(FINISH), _answer()
    )

    await _run(
        provider,
        # A source line is asked for only when the answer lists one (#3650).
        "Allow the caller's label.\n\nSources: NetworkPolicy",
        tool="kb_qa",
        builder=lambda gathered, **kw: "\n".join(gathered) if shown else "DROPPED",
        citations=citations,
    )

    assert citations.confirmed == ([entry] if shown else [])
    if shown:
        prompt = provider.answers[0]["prompt"]
        assert "Allow the caller's label." in prompt
        assert "SOURCE CITATION" in prompt
        # The answer has no schema tool to call.
        assert "schema tool" not in prompt


async def test_a_runbook_answer_without_sources_asks_for_no_schema_tool():
    """Its closing instructions differ (#3650), and lose the same last lines."""
    provider = _Provider(
        _response(("kb_qa", {"question": "q"})), _response(FINISH), _answer()
    )
    await _run(provider, "No runbook covers this.", tool="kb_qa")
    prompt = provider.answers[0]["prompt"]
    assert "NO SOURCES: This answer draws on no runbook." in prompt
    assert "schema tool" not in prompt


async def test_no_runbook_is_cited_when_the_answer_prompt_was_not_rebuilt():
    """The loop's own prompt holds no ``kb_qa`` answer, whatever the last
    gathering request carried."""

    def broken(gathered, **kw):
        raise RuntimeError("no prompt")

    entry = {"title": "NetworkPolicy", "parent_document_id": "rb_1"}
    citations = KbCitations()
    citations.start_loop = lambda: None
    citations.add([entry])
    provider = _Provider(
        _response(("kb_qa", {"question": "q"})), _response(FINISH), _answer()
    )

    await _run(provider, "Allow it.", tool="kb_qa", builder=broken, citations=citations)

    assert "LOOP PROMPT" in provider.answers[0]["prompt"]
    assert citations.confirmed == []


async def test_the_answer_is_told_a_reclassification_failed():
    provider = _Provider(
        _response(("reclassify_evidence", {"evidence_id": "ev_1"})),
        _response(FINISH),
        _answer(),
    )
    failed = ToolResult(success=False, data=None, error="The file has no stored copy.")

    await _run(provider, failed, tool="reclassify_evidence")

    assert (
        "The file was not reclassified: the attempt failed."
        in provider.answers[0]["prompt"]
    )


async def test_the_answer_is_told_a_search_failed():
    """It cannot search again: untold, it reads a search that failed as one
    never made, or as one that found nothing."""
    provider = _Provider(_response(SEARCH), _response(FINISH), _answer())
    failed = ToolResult(
        success=False,
        data=None,
        error="Regex search is unavailable; retry search_file with a keyword.",
    )

    await _run(provider, failed)

    prompt = provider.answers[0]["prompt"]
    assert "A file search failed, so it shows nothing either way." in prompt
    # The error tells the loop what to call next; this prompt gives no tool (#1939).
    assert "search_file" not in prompt and "keyword" not in prompt


async def test_the_answer_is_told_the_index_held_nothing():
    from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
        CaseEvidenceConfig,
    )

    config = CaseEvidenceConfig()
    empty = config.empty_result_for(
        search_file_offered=True, readable_files=" app.log (ev-1)"
    )
    provider = _Provider(
        _response(("case_evidence_search", {"question": "q"})),
        _response(FINISH),
        _answer(),
    )

    await _run(
        provider,
        config.format_response(empty, [], 0, 0.0),
        tool="case_evidence_search",
    )

    prompt = provider.answers[0]["prompt"]
    assert "no file of this case is indexed" in prompt
    assert "search_file" not in prompt


def test_every_carried_tool_has_words_for_its_failure():
    assert set(generation._FAILED_CALL_LEADS) == generation._GATHERED_TOOLS - {
        "reclassify_evidence"
    }


async def test_a_reclassification_is_the_last_result_a_cut_reaches():
    """The prompt lists the last result first and cuts from the other end."""
    provider = _Provider(
        _response(("reclassify_evidence", {"evidence_id": "ev_1"})),
        _response(("reclassify_evidence", {"evidence_id": "ev_1"}), SEARCH),
        _response(FINISH),
        _answer(),
    )
    handed = []

    await _run(
        provider,
        {"evidence_id": "ev_1", "data_type": "logs"},
        ToolResult(success=False, data=None, error="Already a log."),
        tool="reclassify_evidence",
        builder=lambda gathered, **kw: handed.append(gathered) or "REBUILT",
    )

    (gathered,) = handed
    assert '"data_type": "logs"' in gathered[-2]
    assert gathered[-1] == "The file was not reclassified: the attempt failed."


@pytest.mark.parametrize("dedicated", [True, False])
async def test_the_answer_prompt_is_sized_for_the_model_that_writes_it(
    monkeypatch, dedicated
):
    sized = {}

    def builder(gathered, **kw):
        sized.update(kw)
        return "REBUILT"

    async def finish(provider, **kwargs):
        return _response(FINISH)

    monkeypatch.setattr(generation, "send_to_model", finish)
    monkeypatch.setattr(generation, "record_provider_call", MagicMock())
    monkeypatch.setattr(
        generation,
        "prompt_sizing_identity",
        lambda llm, role="structured_output": ("routed", f"{role}-model"),
    )
    chat = _Provider(_answer() if dedicated else _response(FINISH), _answer())

    await _run(chat, builder=builder, da=_Provider(None) if dedicated else None)

    assert (sized["sizing_provider"], sized["sizing_model"]) == (
        ("test", "da-model") if dedicated else ("routed", "da-model")
    )


def _answer_prompt_text(gathered, **kw):
    case = _case()
    return get_prompt_for_case(
        case,
        "that is a log file",
        processing_mode="directed_analysis",
        provider_name="openai",
        model_name="gpt-6-luna",
        gathered_results=gathered,
        **kw,
    )


def test_the_answer_prompt_does_not_deny_what_the_tools_did():
    without, carrying = _answer_prompt_text(()), _answer_prompt_text(("a result",))
    for denial in (
        "your reply does not change the file's",
        "The knowledge base cannot be searched on",
    ):
        assert denial in without
        assert denial not in carrying
    assert "says whether the file was reclassified this turn" in carrying
    # A result cut from the prompt is not a reclassification that did not happen.
    assert "without saying whether the classification changed" in _flat(carrying)


def _flat(text):
    return " ".join(text.split())


#: Every rule that says where a fact comes from on a turn that gives no tool.
_SOURCE_RULES = {
    "unseen text": blocks.unseen_text_rule,
    "evidence grounding": blocks.evidence_grounding_block,
    "knowledge query": blocks.knowledge_query_instructions,
    "next data point": investigation.next_data_point_fetch,
    "mitigation runbook": treatment._mitigation_runbook_step,
    "specific patterns": treatment._specific_patterns,
    "kb first": diagnosis._kb_first,
    "kb none": diagnosis._kb_none,
    "search strategy": diagnosis._search_strategy,
    "zone 2": diagnosis._zone_searches,
    "timeline": diagnosis._timeline_anchor,
    "symptom": diagnosis._symptom_signature_step,
    "inquiry knowledge": inquiry.inquiry_knowledge_help,
    "inquiry files": inquiry.inquiry_reading_uploaded_files,
}


@pytest.mark.parametrize("rule", _SOURCE_RULES.values(), ids=_SOURCE_RULES)
def test_every_source_rule_names_the_results_when_the_prompt_carries_them(rule):
    """Otherwise the rule sends the answer to the user for what the turn's own
    search returned, the failure #3625 reports."""
    assert "<tool_results>" in rule(NO_TOOLS, True)
    assert "<tool_results>" not in rule(NO_TOOLS)


@pytest.mark.parametrize("stage", list(InvestigationStage))
@pytest.mark.parametrize("mode", ["directed_analysis", "knowledge_query"])
def test_an_investigating_answer_asks_only_after_the_results(monkeypatch, stage, mode):
    monkeypatch.setattr(Case, "current_stage", property(lambda self: stage))
    prompt = _flat(
        get_prompt_for_case(
            _case(), "how many?", processing_mode=mode, gathered_results=("a result",)
        )
    )
    for sends_to_user in (
        "characterization; ask the user for the raw lines",
        "→ ask the user for the raw lines",
        "(b) ask the user for the raw lines",
        "Ask the user for it with specifics",
        "after the fix), ask the user",
        "If it is in <evidence_collected>, use it",
        "If no runbook in <knowledge_context> is relevant",
        "advance only on data in <evidence_collected> or data",
        "advances only on data in <evidence_collected> or data",
        "Answer from your built-in knowledge, and from any runbook",
        # Looking is not a step before asking: what is found is not asked for.
        "<tool_results>, then ask",
    ):
        assert sends_to_user not in prompt
    if mode == "directed_analysis":
        assert "take them from <tool_results> if they are there, else ask" in prompt


@pytest.mark.parametrize("stage", list(InvestigationStage))
@pytest.mark.parametrize("gathered", [(), ("a result",)], ids=["nothing", "result"])
def test_the_answer_is_told_to_record_each_new_file(monkeypatch, stage, gathered):
    """Last before the answering rule, where it was measured. Found nothing is
    an answer after gathering too."""
    monkeypatch.setattr(Case, "current_stage", property(lambda self: stage))
    prompt = _answer_prompt_text(gathered, observation_tokens=16_000)
    assert investigation.SAVE_BEFORE_ANSWERING + "Compose your answer under" in prompt


@pytest.mark.parametrize("splits", [True, False])
async def test_the_turn_sends_the_answer_the_instruction(monkeypatch, splits):
    """The whole path: only the room the generator passes to the turn's prompt
    builder tells the prompt it is the answer's."""
    provider = _Provider(
        _response(("search_file", {"evidence_id": "file_1", "query": "app"})),
        _response(FINISH) if splits else RuntimeError("tools failed"),
        _answer(),
        disables_reasoning=splits,
    )
    registry = MagicMock()
    registry.get_all_tools.return_value = []
    registry.execute_tool = AsyncMock(return_value=ToolResult(success=True, data=FOUND))
    engine = MilestoneEngine(
        llm_provider=provider, repository=MagicMock(), investigation_tools=registry
    )
    monkeypatch.setattr(
        engine.generator, "build_da_tool_schemas", lambda: [_SEARCH_TOOL]
    )
    monkeypatch.setattr(
        engine.generator, "given_tools", lambda: frozenset({"search_file"})
    )
    monkeypatch.setattr(
        engine.generator,
        "build_tool_context",
        AsyncMock(return_value=SimpleNamespace(kb_citations=KbCitations())),
    )
    monkeypatch.setattr(
        turn_generation, "_route_toolless_turn_single_shot", lambda *a, **k: False
    )
    monkeypatch.setattr(turn_generation, "_should_force_tools", lambda *a, **k: False)

    await turn_generation._generate_turn_response(
        registry,
        provider,
        MagicMock(),
        engine.generator,
        case=_case(),
        redaction_ctx=disabled_redaction(),
        intent_data={"query_mode": "directed_analysis"},
        user_id="user_1",
        user_message="here is the pod",
        bare_resolve_decline=False,
    )

    answer = provider.answers[-1]["prompt"]
    assert FOUND in answer
    assert ("SAVE BEFORE YOU ANSWER" in answer) is splits
    for request in provider.gathering:
        assert "SAVE BEFORE YOU ANSWER" not in str(request)


@pytest.mark.parametrize("mode", ["knowledge_query", "agent_meta"])
def test_a_turn_not_about_the_case_is_not_told_to_record(mode):
    prompt = get_prompt_for_case(
        _case(), "what is a pod?", processing_mode=mode, observation_tokens=16_000
    )
    assert "Compose your answer under" in prompt
    assert "SAVE BEFORE YOU ANSWER" not in prompt


@pytest.mark.parametrize("gathered", [(), ("a result",)], ids=["loop", "fallback"])
def test_no_other_prompt_is_told_to_record(gathered):
    """The tool loop's prompt and the non-tool fallback's pass no room."""
    prompt = _answer_prompt_text(gathered)
    assert "SAVE BEFORE YOU ANSWER" not in prompt
    assert "\n\nCompose your answer under" in prompt


def test_an_inquiry_answer_reads_the_results():
    prompt = _flat(
        get_prompt_for_case(
            _case(CaseState.INQUIRY), "how many?", gathered_results=("a result",)
        )
    )
    assert "a knowledge-base result in <tool_results>" in prompt
    assert "Answer from <tool_results> and <file_extract>" in prompt
    assert "the raw files cannot be searched" not in prompt


def test_the_results_have_their_own_room_beside_the_case(monkeypatch):
    """The target rises by what the results need, so neither they nor the
    case is cut for the other, as in the tool loop's messages (#614)."""
    results = tuple(f"RESULT-{i} " + "pool wait 12 ms; " * 460 for i in range(4))
    alone = _answer_prompt_text(())
    count = lambda text: estimate_tokens(text, provider="openai", model="gpt-6-luna")
    # Holds the case with a little to spare, and not the results as well.
    target = count(alone) + 2_000
    monkeypatch.setattr(model_context, "_configured_target", lambda: target)

    shared = _answer_prompt_text(results)
    beside = _answer_prompt_text(results, observation_tokens=16_000)
    capped = _answer_prompt_text(results, observation_tokens=3_000)

    assert not all(r.strip() in shared for r in results)
    assert all(r.strip() in beside for r in results)
    assert "a finding" in beside
    assert count(beside) <= target + 16_000
    assert count(capped) <= target + 3_000


@pytest.mark.parametrize("target", range(16_000, 32_001, 2_000))
def test_the_results_room_does_not_put_off_the_starvation_fallback(monkeypatch, target):
    """The room is the results' alone: counted as the case's, it let a prompt
    whose case had no room through, without the turn's own file."""
    results = tuple(f"RESULT-{i} " + "pool wait 12 ms; " * 460 for i in range(4))
    monkeypatch.setattr(model_context, "_configured_target", lambda: target)

    def fallback_reason(*args, **kw):
        report = PromptReport()
        _answer_prompt_text(*args, prompt_report=report, **kw)
        return report.fallback_reason

    without = fallback_reason(())
    assert fallback_reason(results, observation_tokens=16_000) == without


async def test_the_answer_is_told_a_file_was_reclassified():
    """The change is on the turn's own case, which only the turn's commit
    saves; the answer is written after it and must know."""
    provider = _Provider(
        _response(("reclassify_evidence", {"evidence_id": "ev_1"})),
        _response(FINISH),
        _answer(),
    )
    await _run(
        provider,
        {"evidence_id": "ev_1", "data_type": "logs", "note": "next"},
        tool="reclassify_evidence",
    )
    prompt = provider.answers[0]["prompt"]
    assert '"data_type": "logs"' in prompt and "note" not in prompt


# ---------------------------------------------------------------------------
# Time, and an answer that fails
# ---------------------------------------------------------------------------


async def test_gathering_leaves_the_answer_its_time():
    seen = {}

    def spend(name, response):
        def step():
            seen[name] = turn_budget.spendable_turn_budget()
            return response

        return step

    provider = _Provider(spend("gather", _response(FINISH)), spend("answer", _answer()))
    with turn_budget.bind_turn_deadline(120.0):
        await _run(provider)
    held = seen["answer"] - seen["gather"]
    assert held == pytest.approx(generation.ANSWER_RESERVE_SECONDS, abs=1.0)


async def test_a_dedicated_providers_slow_gathering_leaves_the_answer_its_time(
    monkeypatch,
):
    """Its sends reach it without the router, whose attempts clamp their own
    deadline."""
    sends = []

    async def slow(provider, **kwargs):
        sends.append(turn_budget.spendable_turn_budget())
        await asyncio.sleep(0.45)
        return _response(SEARCH)

    monkeypatch.setattr(generation, "send_to_model", slow)
    monkeypatch.setattr(generation, "record_provider_call", MagicMock())
    monkeypatch.setattr(turn_budget, "TURN_BUDGET_RESERVE_SECONDS", 0.0)
    monkeypatch.setattr(turn_budget, "TURN_COMMIT_RESERVE_SECONDS", 0.0)
    monkeypatch.setattr(generation, "ANSWER_RESERVE_SECONDS", 0.4)
    chat = _Provider(_answer())

    with turn_budget.bind_turn_deadline(1.2):
        result, _ = await _run(chat, FOUND, FOUND, FOUND, FOUND, da=_Provider(None))
        left = turn_budget.spendable_turn_budget()

    assert result.agent_response == "Allow the frontend."
    assert all(s > 0 for s in sends)
    assert left > 0.2
    assert FOUND in chat.answers[0]["prompt"]


async def test_the_answer_takes_the_shape_of_the_model_that_writes_it(monkeypatch):
    """A chat provider that answers through a forced tool does not make the
    answering model take one, which would switch its reasoning off again."""

    async def finish(provider, **kwargs):
        return _response(FINISH)

    monkeypatch.setattr(generation, "send_to_model", finish)
    monkeypatch.setattr(generation, "record_provider_call", MagicMock())
    chat = _Provider(_answer())
    chat.get_structured_output_strategy = lambda schema, model=None: (
        StructuredOutputStrategy(
            capability=StructuredOutputCapability.FUNCTION_CALLING,
            mode=StructuredOutputMode.FUNCTION_CALLING,
            include_schema_in_prompt=False,
            response_format=None,
        )
    )

    await _run(chat, da=_Provider(None))

    (answer,) = chat.requests
    assert not answer.get("tools")
    assert answer["response_format"] == {"type": "json_schema"}


def test_a_short_turn_holds_back_half_and_an_unbound_one_nothing():
    with turn_budget.bind_turn_deadline(30.0):
        before = turn_budget.spendable_turn_budget()
        with turn_budget.hold_back_turn_budget(40.0):
            assert turn_budget.spendable_turn_budget() == pytest.approx(
                before / 2, abs=0.1
            )
        assert turn_budget.spendable_turn_budget() == pytest.approx(before, abs=0.1)
    with turn_budget.hold_back_turn_budget(40.0):
        assert turn_budget.spendable_turn_budget() is None


async def test_a_failed_answer_is_asked_again():
    provider = _Provider(
        _response(FINISH), LLMException("busy", status_code=503), _answer()
    )
    result, _ = await _run(provider)
    assert result.agent_response == "Allow the frontend."
    assert len(provider.answers) == 2


@pytest.mark.parametrize("status", [429, 500, 503, 504])
async def test_an_answer_that_keeps_failing_is_a_5xx_with_a_code(status):
    """Never a reply, and never a 429: the caller's own rate is not the cause."""
    provider = _Provider(
        _response(FINISH), LLMException("provider", status_code=status)
    )
    with pytest.raises(MilestoneEngineError) as failed:
        await _run(provider)

    wrapped = ServiceException("turn failed")
    wrapped.__cause__ = failed.value
    http = llm_service_error_http_exception(wrapped)
    assert http.status_code == 503
    assert http.headers["x-error-code"] == "LLM_PROVIDER_UNAVAILABLE"
    assert http.headers["Retry-After"]


# ---------------------------------------------------------------------------
# Whether it reasoned
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "thinking, outcome",
    [(312, "reasoned"), (0, "unreasoned"), (None, "unreported")],
)
async def test_each_answer_is_counted_by_whether_it_reasoned(
    thinking, outcome, monkeypatch
):
    counter = MagicMock()
    monkeypatch.setattr(generation, "answer_after_gathering_total", counter)
    await _run(_Provider(_response(FINISH), _answer(thinking=thinking)))
    counter.labels.assert_called_once_with(outcome=outcome)


# ---------------------------------------------------------------------------
# The message
# ---------------------------------------------------------------------------


def test_the_gathering_message_asks_for_no_answer():
    tools = ["search_file", "deep_analysis", "kb_qa", "web_search"]
    text = _build_da_system_instruction(tools, FINISH_GATHERING_TOOL, gathering=True)
    assert text.startswith("THIS STEP ONLY GATHERS")
    assert "MUST search the evidence" in text and "PII tokens" in text
    for answering in ("structured response", "RESPONSE FORMAT", "evidence_to_add"):
        assert answering not in text
