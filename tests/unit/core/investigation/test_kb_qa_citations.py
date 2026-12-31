"""The runbook sections a reply drew on are cited in the turn's ``sources``.

The bar: a section the model read with ``kb_qa`` and says its reply used
reaches ``sources`` with its document id (``trigger`` ``kb_qa``), only when the
reply the turn returns had it in front of it, and each section once whichever
channels carried it. A section found and not used is not cited (#3650). The
end-to-end tests run the real ``KBToolAdapter`` inside the real tool loop, and
assert the search ran, so "cited nothing" cannot pass because nothing was
searched.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.kb_push import TURN_METADATA_KB_PROMPTED
from faultmaven.core.investigation.kb_question import (
    KB_ENTRY_ALSO_PUSHED,
    KB_QA_TRIGGER,
    KB_QUESTION_EXCERPT_CHARS,
    KB_QUESTION_TRIGGER,
    take_over_pushed,
)
from faultmaven.core.investigation.kb_tool_citations import (
    add_kb_qa_entries,
    kb_qa_entry,
    settle_reply_sources,
)
from faultmaven.core.investigation.milestone_engine import turn_generation
from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.core.investigation.schemas import InquiryResponse, TerminalResponse
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputMode,
    StructuredOutputStrategy,
)
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.domain.services.investigation_service.turn_bookkeeping import (
    _kb_sources,
    _record_turn_kb_sources,
)
from faultmaven.modules.agent.tools.base import KbCitations, ToolContext
from faultmaven.modules.agent.tools.kb_tool_adapter import KBToolAdapter
from faultmaven.modules.case.contracts import MESSAGE_METADATA_KB_SOURCES, CaseState
from tests.case_builders import investigating_case
from tests.kb_store import kb_store
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_terminal_qa_tools_1964 import (
    SCHEMA_TOOL,
    FakeRegistry,
    ScriptedProvider,
    calls,
    run_terminal_qa,
    terminal_case,
    terminal_engine,
)
from tests.unit.modules.agent.tools.test_document_qa_synthesis import (
    _llm_response,
)
from tests.utils import admit_every_parent

pytestmark = pytest.mark.unit


def _chunk(parent: str, score: float = 0.7, text: str = "Scale the consumers."):
    return {
        "content": text,
        "score": score,
        "metadata": {"title": f"Runbook {parent}", "parent_document_id": parent},
    }


def _entry(parent: str, trigger: str, text: str = "Scale the consumers."):
    return {
        "title": f"Runbook {parent}",
        "parent_document_id": parent,
        "summary": text,
        "score": 0.6,
        "trigger": trigger,
    }


# ---------------------------------------------------------------------------
# The entries and the merge
# ---------------------------------------------------------------------------


class TestTheEntry:
    def test_a_cited_chunk_becomes_a_kb_qa_entry(self):
        assert kb_qa_entry(_chunk("rb_kafka", 0.71)) == {
            "title": "Runbook rb_kafka",
            "parent_document_id": "rb_kafka",
            "summary": "Scale the consumers.",
            "score": 0.71,
            "trigger": KB_QA_TRIGGER,
        }

    def test_the_excerpt_is_bounded(self):
        entry = kb_qa_entry(_chunk("rb_kafka", text="x" * 5000))
        assert entry["summary"].startswith("x" * KB_QUESTION_EXCERPT_CHARS)
        assert len(entry["summary"]) < 5000


class TestTheMerge:
    def test_a_fetched_section_is_added(self):
        rendered: list = []
        add_kb_qa_entries(rendered, [_entry("rb_kafka", KB_QA_TRIGGER)])
        assert [(e["parent_document_id"], e["trigger"]) for e in rendered] == [
            ("rb_kafka", KB_QA_TRIGGER)
        ]

    def test_a_pushed_section_the_model_fetched_is_cited_once_as_kb_qa(self):
        rendered = [_entry("rb_kafka", "symptom"), _entry("rb_other", "symptom")]
        add_kb_qa_entries(rendered, [_entry("rb_kafka", KB_QA_TRIGGER)])
        assert [(e["parent_document_id"], e["trigger"]) for e in rendered] == [
            ("rb_other", "symptom"),
            ("rb_kafka", KB_QA_TRIGGER),
        ]

    def test_a_section_the_question_lookup_found_stays_the_lookups(self):
        rendered = [_entry("rb_kafka", KB_QUESTION_TRIGGER)]
        add_kb_qa_entries(rendered, [_entry("rb_kafka", KB_QA_TRIGGER)])
        assert [(e["parent_document_id"], e["trigger"]) for e in rendered] == [
            ("rb_kafka", KB_QUESTION_TRIGGER)
        ]

    def test_a_section_two_calls_fetched_is_cited_once(self):
        rendered: list = []
        add_kb_qa_entries(
            rendered,
            [_entry("rb_kafka", KB_QA_TRIGGER), _entry("rb_kafka", KB_QA_TRIGGER)],
        )
        assert len(rendered) == 1

    def test_two_sections_of_one_runbook_are_both_cited(self):
        rendered: list = []
        add_kb_qa_entries(
            rendered,
            [
                _entry("rb_kafka", KB_QA_TRIGGER, "Scale the consumers."),
                _entry("rb_kafka", KB_QA_TRIGGER, "Check the partition count."),
            ],
        )
        assert len(rendered) == 2

    def test_a_section_with_no_document_id_is_not_citable(self):
        rendered: list = []
        add_kb_qa_entries(rendered, [_entry("", KB_QA_TRIGGER)])
        assert rendered == []


def _shown(citations: KbCitations, call_id: str, *chunks) -> list[str]:
    """One search's sections, shown and attributed to its call."""
    ids = [section_id for section_id, _ in citations.number(list(chunks))]
    citations.show(ids)
    citations.attribute(call_id)
    return ids


class TestTheCollector:
    def test_a_section_is_in_the_reply_only_once_confirmed(self):
        citations = KbCitations()
        _shown(citations, "call_1", _chunk("rb_kafka"))
        citations.sent(frozenset({"call_1"}))
        assert citations.in_reply == frozenset()
        citations.confirm()
        assert citations.in_reply == {"kb1"}

    def test_a_call_the_last_request_did_not_carry_is_not_confirmed(self):
        """Its exchange was elided to fit the loop's budget: the reply did not
        have it in front of it."""
        citations = KbCitations()
        _shown(citations, "call_1", _chunk("rb_elided"))
        _shown(citations, "call_2", _chunk("rb_kept"))
        citations.sent(frozenset({"call_2"}))
        citations.confirm()
        assert citations.in_reply == {"kb2"}

    def test_a_new_loop_drops_what_an_earlier_attempt_showed(self):
        citations = KbCitations()
        _shown(citations, "call_1", _chunk("rb_discarded"))
        citations.start_loop()
        citations.sent(frozenset({"call_1"}))
        citations.confirm()
        assert citations.in_reply == frozenset()

    def test_a_section_the_cut_removed_is_not_citable(self):
        """Nor is one whose label only appears inside another's text."""
        citations = KbCitations()
        _shown(citations, "call_1", _chunk("rb_a"), _chunk("rb_b", text="Other."))
        citations.keep_shown("call_1", "how\n\n[kb1] A (x)\nsee [kb2] too\n[truncated]")
        citations.sent(frozenset({"call_1"}))
        citations.confirm()
        assert citations.in_reply == {"kb1"}

    def test_every_copy_of_a_context_shares_the_turns_collector(self):
        context = ToolContext(
            session_id="c",
            case_id="c",
            enterprise_id="e",
            user_id="u",
            redaction_ctx=disabled_redaction(),
        )
        assert context.with_execution_id("x").kb_citations is context.kb_citations


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def _context() -> ToolContext:
    return ToolContext(
        session_id="case_1",
        case_id="case_1",
        enterprise_id="ent_1",
        user_id="user_1",
        kb_scope_filter={"scope": "global"},
        redaction_ctx=disabled_redaction(),
    )


class TestTheReply:
    """``settle_reply_sources``: what a finished reply cites."""

    def _settle(self, text="ok", used=None, rendered=None):
        citations = KbCitations()
        _shown(citations, "c", _chunk("rb_kafka"), _chunk("rb_redis", text="Flush."))
        citations.number([_chunk("rb_listed", text="Weak.")])
        citations.sent(frozenset({"c"}))
        citations.confirm()
        response = TerminalResponse(
            agent_response=text, state_updates={}, kb_sections_used=used
        )
        rendered = [] if rendered is None else rendered
        settle_reply_sources(response, rendered, citations)
        return response.agent_response, [e["parent_document_id"] for e in rendered]

    def test_only_the_sections_it_declares_are_cited(self):
        assert self._settle(used=["kb2"])[1] == ["rb_redis"]

    def test_none_declared_cites_none(self):
        assert self._settle()[1] == []

    def test_an_id_it_was_not_shown_is_refused(self):
        """``kb3`` was found and listed by title only; ``kb9`` never existed."""
        assert self._settle(used=["kb3", "kb9", "kb1"])[1] == ["rb_kafka"]

    @pytest.mark.parametrize(
        "line",
        [
            "*Sources: Runbook rb_kafka, Runbook rb_redis*",
            "**Sources:** runbook rb_kafka",
            "Sources: Runbook rb_kafka and Runbook rb_listed",
            "*sources: [Runbook rb_kafka]*  \n",
            "*Source: Runbook rb_kafka*",
            "- Sources: Runbook rb_kafka",
            "**Sources:**\n- Runbook rb_kafka\n- Runbook rb_redis",
            "Sources:\n\n1. Runbook rb_kafka",
            "### Sources\n- Runbook rb_kafka",
            "**Sources**\n- Runbook rb_kafka",
            "Sources: Runbook rb_kafka [kb1, kb2]",
            "*Sources: Runbook rb_kafka (runbook, global)*",
            "*Sources: Runbook rb_kafka (global, verified), Runbook rb_redis*",
            "Sources: [kb1] Runbook rb_kafka (scope: global, match: 0.70)",
        ],
    )
    def test_the_runbooks_in_a_source_line_are_removed(self, line):
        assert self._settle(f"Scale them.\n\n{line}")[0] == "Scale them."

    def test_a_pushed_runbook_is_removed_on_a_turn_without_tools(self):
        response = TerminalResponse(
            agent_response="Scale them.\n\n*Sources: Runbook rb_pushed*",
            state_updates={},
        )
        settle_reply_sources(response, [_entry("rb_pushed", "symptom")], None)
        assert response.agent_response == "Scale them."

    @pytest.mark.parametrize(
        "line, kept",
        [
            (
                "*Sources: Runbook rb_kafka, [docs](https://x.example/a_(b))*",
                "Sources: [docs](https://x.example/a_(b))",
            ),
            (
                "Sources: app.log (lines 40-52), Runbook rb_kafka",
                "Sources: app.log (lines 40-52)",
            ),
            ("*Sources: Runbook rb_kafka, __init__.py*", "Sources: __init__.py"),
            ("*Sources: Runbook rb_kafka, *.log*", "Sources: *.log"),
            (
                "**Sources:** Runbook rb_kafka, **app.log** (lines 3, 9)",
                "Sources: **app.log** (lines 3, 9)",
            ),
            (
                "Sources:\n- app.log, line 4\n- Runbook rb_kafka",
                "Sources:\n- app.log, line 4",
            ),
        ],
    )
    def test_the_other_sources_in_the_line_stay(self, line, kept):
        assert self._settle(f"Scale.\n\n{line}")[0] == f"Scale.\n\n{kept}"

    @pytest.mark.parametrize(
        "text",
        [
            "Disk is full.\n\nSources: app.log (lines 40-52), pasted text (turn 3)",
            "Scan.\n\nSources: 10.0.0.4 and 10.0.0.9, both in the VPN. Block them.",
            "Scan.\n\nSources: Runbook rb_kafka says to scale. Do that first.",
            "Scan.\n\nSources: see runbook_rb_kafka.log",
            "Data sources: two are down.",
            "Checks:\n- Runbook rb_kafka",
            "Sources: Runbook rb_kafka\n\nare both down.",
            "*Sources: Runbook rb_kafka*",
        ],
    )
    def test_other_text_is_left_alone(self, text):
        assert self._settle(text)[0] == text

    def test_a_title_holding_a_comma_is_one_title(self):
        citations = KbCitations()
        chunk = _chunk("rb_c")
        chunk["metadata"]["title"] = "Kafka, lag and offsets"
        citations.number([chunk])
        response = TerminalResponse(
            agent_response="Go.\n\nSources: Kafka, lag and offsets, app.log",
            state_updates={},
        )
        settle_reply_sources(response, [], citations)
        assert response.agent_response == "Go.\n\nSources: app.log"

    @pytest.mark.parametrize("filler", [" ", ", ", "(", "*", "- \n"])
    def test_a_long_source_line_is_read_in_linear_time(self, filler):
        """It runs on the event loop, on text the model wrote."""
        text = "Scale.\n\nSources:" + filler * 100_000 + "x"
        started = time.process_time()
        assert self._settle(text)[0] == text
        assert time.process_time() - started < 5

    def test_a_text_the_engine_wrote_cites_nothing(self):
        citations = KbCitations()
        _shown(citations, "c", _chunk("rb_kafka"))
        citations.sent(frozenset({"c"}))
        citations.confirm()
        response = TerminalResponse(
            agent_response="[No response content generated by model]",
            state_updates={},
            kb_sections_used=["kb1"],
        )
        response._agent_response_synthesized = True
        rendered: list = []
        settle_reply_sources(response, rendered, citations)
        assert rendered == []


class TestTheDeclaredIds:
    """``kb_sections_used`` never fails a reply."""

    @pytest.mark.parametrize(
        "given, kept",
        [
            (None, None),
            ([], None),
            (["kb1", "kb1", "kb12"], ["kb1", "kb12"]),
            (["[kb1]", "kb2 (Kafka)"], ["kb1", "kb2"]),
            ("kb1, kb3", ["kb1", "kb3"]),
            (["Kafka Lag", 7, None], None),
            ({"kb1": True}, None),
        ],
    )
    @pytest.mark.parametrize("schema", [InquiryResponse, TerminalResponse])
    def test_only_well_formed_ids_are_kept(self, schema, given, kept):
        reply = schema(agent_response="ok", state_updates={}, kb_sections_used=given)
        assert reply.kb_sections_used == kept


# ---------------------------------------------------------------------------
# The tool loop, end to end
# ---------------------------------------------------------------------------


class _KbRegistry(FakeRegistry):
    """The fake registry, with the REAL kb_qa adapter behind its name."""

    def __init__(self, *names: str, chunks: tuple = ()):
        super().__init__(*names)
        found = chunks or (_chunk("rb_kafka"), _chunk("rb_other", text="Unrelated."))
        self._kb_qa = KBToolAdapter(
            kb_store(*found),
            admit=admit_every_parent,
        )

    async def execute_tool(self, name: str, params: dict, context: Any) -> ToolResult:
        if name != "kb_qa":
            return await super().execute_tool(name, params, context)
        self.executed.append(name)
        return await self._kb_qa.execute_with_context(params, context)


class _FailingAfterTools(ScriptedProvider):
    """A provider that fails once the tools have run, so the loop falls back
    to the non-tool path, which it then answers with strict JSON."""

    async def route(self, **kwargs: Any):
        self.requests.append(kwargs)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def get_structured_output_strategy(self, schema, model=None):
        return StructuredOutputStrategy(
            capability=StructuredOutputCapability.STRICT,
            mode=StructuredOutputMode.JSON_SCHEMA_STRICT,
            include_schema_in_prompt=False,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "S", "strict": True, "schema": schema},
            },
        )


def _json_answer(text: str, *used: str):
    reply = {"agent_response": text, "state_updates": {}, "kb_sections_used": used}
    return _llm_response(json.dumps(reply))


def _answer(text: str, *used: str):
    """The schema-tool call that ends the loop, declaring what it used."""
    reply = {"agent_response": text, "state_updates": {}, "kb_sections_used": used}
    return calls((SCHEMA_TOOL, reply))


def _cited(result) -> list[tuple[str, str]]:
    return [
        (e["parent_document_id"], e["trigger"])
        for e in result["metadata"][TURN_METADATA_KB_PROMPTED]
    ]


class TestTheTerminalTurn:
    @pytest.mark.parametrize(
        "used, cited", [(["kb1"], [("rb_kafka", KB_QA_TRIGGER)]), ([], [])]
    )
    async def test_only_what_the_reply_says_it_used_is_cited(self, used, cited):
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "consumer lag?"})),
            _answer("Scale the consumers, per the runbook.", *used),
        )
        registry = _KbRegistry("kb_qa")
        engine, _ = terminal_engine(provider, registry)

        result = await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))

        assert registry.executed == ["kb_qa"]
        assert _cited(result) == cited
        read = str(provider.requests[1]["messages"])
        assert "[kb1] Runbook rb_kafka" in read and "Scale the consumers." in read

    async def test_a_reply_from_the_no_tools_fallback_cites_nothing_it_fetched(self):
        provider = _FailingAfterTools(
            calls(("kb_qa", {"question": "consumer lag?"})),
            RuntimeError("provider failed mid-loop"),
            _json_answer("Answered without the tools.", "kb1"),
        )
        registry = _KbRegistry("kb_qa")
        engine, _ = terminal_engine(provider, registry)

        result = await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))

        assert registry.executed == ["kb_qa"]  # the search ran
        assert result["agent_response"] == "Answered without the tools."
        assert _cited(result) == []


class TestTheInvestigatingTurn:
    async def test_the_turn_reports_what_the_tool_loop_confirmed(self, monkeypatch):
        """The INVESTIGATING tool route cites the declared sections that were
        confirmed, and only those."""
        rendered: list = [_entry("rb_pushed", "symptom")]

        async def generate(prompt, schema, **kwargs):
            citations = kwargs["tool_context"].kb_citations
            _shown(
                citations, "call_1", _chunk("rb_kafka"), _chunk("rb_unused", text="B")
            )
            citations.sent(frozenset({"call_1"}))
            citations.confirm()
            _shown(citations, "call_2", _chunk("rb_unconfirmed", text="C"))
            return TerminalResponse(
                agent_response="ok", state_updates={}, kb_sections_used=["kb1", "kb3"]
            )

        generator = MagicMock()
        generator.generate_structured_output = AsyncMock(side_effect=generate)
        generator.build_da_tool_schemas = MagicMock(return_value=[{"t": 1}])
        generator.build_tool_context = AsyncMock(return_value=_context())
        generator.given_tools = MagicMock(return_value=frozenset({"kb_qa"}))
        monkeypatch.setattr(
            turn_generation, "get_prompt_for_case", lambda *a, **k: "prompt"
        )
        monkeypatch.setattr(
            turn_generation, "_should_force_tools", lambda *a, **k: False
        )
        monkeypatch.setattr(
            turn_generation,
            "_route_toolless_turn_single_shot",
            lambda *a, **k: False,
        )

        await turn_generation._generate_turn_response(
            MagicMock(),
            MagicMock(),
            MagicMock(),
            generator,
            case=investigating_case(),
            redaction_ctx=disabled_redaction(),
            intent_data={"query_mode": "directed_analysis"},
            user_id="user_1",
            user_message="what does the runbook say?",
            bare_resolve_decline=False,
            kb_rendered=rendered,
        )

        assert [(e["parent_document_id"], e["trigger"]) for e in rendered] == [
            ("rb_pushed", "symptom"),
            ("rb_kafka", KB_QA_TRIGGER),
        ]

    async def test_a_turn_without_tools_has_its_source_line_read_too(self, monkeypatch):
        generator = MagicMock()
        generator.generate_structured_output = AsyncMock(
            return_value=TerminalResponse(
                agent_response="Scale.\n\n*Sources: Runbook rb_pushed*",
                state_updates={},
            )
        )
        generator.given_tools = MagicMock(return_value=frozenset())
        monkeypatch.setattr(
            turn_generation, "get_prompt_for_case", lambda *a, **k: "prompt"
        )
        monkeypatch.setattr(
            turn_generation, "_route_toolless_turn_single_shot", lambda *a, **k: True
        )
        reply = await turn_generation._generate_turn_response(
            MagicMock(),
            MagicMock(),
            MagicMock(),
            generator,
            case=investigating_case(),
            redaction_ctx=disabled_redaction(),
            intent_data=None,
            user_id="user_1",
            user_message="what next?",
            bare_resolve_decline=False,
            kb_rendered=[_entry("rb_pushed", "symptom")],
        )
        given = generator.generate_structured_output.await_args.kwargs
        assert given.get("tool_context") is None  # control: no tool loop
        assert reply.agent_response == "Scale."


# ---------------------------------------------------------------------------
# The turn's sources
# ---------------------------------------------------------------------------


def _row(turn, entries):
    published = [s.model_dump(mode="json") for s in _kb_sources(list(entries))]
    return {
        "role": "assistant",
        "turn_number": turn,
        "metadata": {MESSAGE_METADATA_KB_SOURCES: published},
    }


def _flags(turn_meta):
    return {
        (s["metadata"]["document_id"], s["metadata"]["trigger"]): s["new_this_turn"]
        for s in turn_meta[MESSAGE_METADATA_KB_SOURCES]
    }


class TestTheTurnsSources:
    def test_a_kb_qa_source_is_always_new(self):
        fetched = _entry("rb_kafka", KB_QA_TRIGGER)
        earlier = [_row(2, [fetched])]
        turn_meta = {TURN_METADATA_KB_PROMPTED: [fetched]}
        _record_turn_kb_sources(turn_meta, SimpleNamespace(messages=earlier))
        assert _flags(turn_meta) == {("rb_kafka", KB_QA_TRIGGER): True}

    def test_a_row_with_only_kb_qa_sources_is_skipped_for_the_push(self):
        pushed = _entry("rb_pushed", "symptom")
        earlier = [_row(2, [pushed]), _row(3, [_entry("rb_kafka", KB_QA_TRIGGER)])]
        turn_meta = {TURN_METADATA_KB_PROMPTED: [pushed]}
        _record_turn_kb_sources(turn_meta, SimpleNamespace(messages=earlier))
        assert _flags(turn_meta) == {("rb_pushed", "symptom"): False}

    def test_a_pushed_section_kb_qa_also_fetched_is_shown_on_the_next_turn(self):
        """Turn 3 fetched the standing section with kb_qa; on turn 4 the push
        alone carries it again, and it is not new."""
        earlier = [
            _row(2, [_entry("rb_kafka", "symptom")]),
            _row(3, [_entry("rb_other", "symptom"), _entry("rb_kafka", KB_QA_TRIGGER)]),
        ]
        turn_meta = {TURN_METADATA_KB_PROMPTED: [_entry("rb_kafka", "symptom")]}
        _record_turn_kb_sources(turn_meta, SimpleNamespace(messages=earlier))
        assert _flags(turn_meta) == {("rb_kafka", "symptom"): False}


# ---------------------------------------------------------------------------
# The runtime overflow retry (#662) answers from the minimal prompt
# ---------------------------------------------------------------------------


class TestTheOverflowRetry:
    async def test_it_cites_only_what_the_minimal_prompt_carries(self):
        """The retry's prompt carries the question lookup's verdict and no
        pushed runbook, so the report keeps the lookup's entries only."""
        from faultmaven.core.investigation.milestone_engine.engine import (
            MilestoneEngine,
        )
        from faultmaven.core.investigation.milestone_engine.errors import (
            MilestoneEngineError,
        )
        from faultmaven.exceptions import TOKEN_LIMIT

        engine = MilestoneEngine(
            MagicMock(), MagicMock(), investigation_tools=MagicMock()
        )
        overflow = MilestoneEngineError("too long", error_code=TOKEN_LIMIT)
        inner = AsyncMock(side_effect=[overflow, MagicMock(name="degraded")])
        engine.generator._generate_structured_output_inner = inner
        rendered = [
            _entry("rb_pushed", "symptom"),
            _entry("rb_asked", KB_QUESTION_TRIGGER),
        ]
        # Positive control: the full prompt's report holds a pushed entry.
        assert any(e["trigger"] == "symptom" for e in rendered)

        await engine.generator.generate_structured_output(
            "huge",
            MagicMock(),
            case=investigating_case(),
            user_message="the consumers are still behind",
            redaction_ctx=disabled_redaction(),
            kb_rendered=rendered,
        )

        assert inner.await_count == 2  # the retry ran
        assert [(e["parent_document_id"], e["trigger"]) for e in rendered] == [
            ("rb_asked", KB_QUESTION_TRIGGER)
        ]

    async def test_a_reply_that_fit_keeps_the_full_report(self):
        from faultmaven.core.investigation.milestone_engine.engine import (
            MilestoneEngine,
        )

        engine = MilestoneEngine(
            MagicMock(), MagicMock(), investigation_tools=MagicMock()
        )
        engine.generator._generate_structured_output_inner = AsyncMock(
            return_value=MagicMock(name="answer")
        )
        rendered = [_entry("rb_pushed", "symptom")]

        await engine.generator.generate_structured_output(
            "fits",
            MagicMock(),
            case=investigating_case(),
            user_message="the consumers are still behind",
            redaction_ctx=disabled_redaction(),
            kb_rendered=rendered,
        )

        assert [e["parent_document_id"] for e in rendered] == ["rb_pushed"]


# ---------------------------------------------------------------------------
# Review round (#2799)
# ---------------------------------------------------------------------------


class TestEverySectionUsedIsCited:
    def test_all_of_them_best_scored_first(self):
        """The reply said it used them, so none is held back, however many come
        from one runbook."""
        found = [
            {**_entry("rb_a", KB_QA_TRIGGER, f"a{i}"), "score": 0.6 + i / 100}
            for i in range(7)
        ]
        rendered: list = []
        add_kb_qa_entries(rendered, found)
        assert [e["summary"] for e in rendered] == [f"a{i}" for i in range(6, -1, -1)]


class TestATakeoverIsRecorded:
    """A turn's own search that takes over a pushed section marks it, so the
    next turn still compares its standing context against that row."""

    def test_the_kb_qa_entry_is_marked(self):
        rendered = [_entry("rb_kafka", "symptom")]
        add_kb_qa_entries(rendered, [_entry("rb_kafka", KB_QA_TRIGGER)])
        assert rendered[0][KB_ENTRY_ALSO_PUSHED] is True

    def test_a_section_only_the_search_found_is_not_marked(self):
        rendered = [_entry("rb_other", "symptom")]
        add_kb_qa_entries(rendered, [_entry("rb_kafka", KB_QA_TRIGGER)])
        assert KB_ENTRY_ALSO_PUSHED not in rendered[-1]

    @pytest.mark.parametrize("channel", [KB_QA_TRIGGER, KB_QUESTION_TRIGGER])
    def test_standing_context_a_search_took_over_is_not_new_next_turn(self, channel):
        """Turn N: the push carries A and this turn's search finds A too, so
        A is cited as the search's. Turn N+1: the push alone carries A."""
        rendered = [_entry("rb_a", "symptom")]
        found = [_entry("rb_a", channel)]
        rendered[:] = take_over_pushed(rendered, found) + found
        turn_n = {TURN_METADATA_KB_PROMPTED: rendered}
        _record_turn_kb_sources(turn_n, SimpleNamespace(messages=[]))
        rows = [
            {
                "role": "assistant",
                "metadata": {
                    MESSAGE_METADATA_KB_SOURCES: turn_n[MESSAGE_METADATA_KB_SOURCES]
                },
            }
        ]

        turn_next = {TURN_METADATA_KB_PROMPTED: [_entry("rb_a", "symptom")]}
        _record_turn_kb_sources(turn_next, SimpleNamespace(messages=rows))

        assert _flags(turn_n) == {("rb_a", channel): True}
        assert _flags(turn_next) == {("rb_a", "symptom"): False}


class TestAnElidedExchangeIsNotCited:
    async def test_a_kb_qa_result_elided_before_the_reply_is_not_cited(
        self, monkeypatch
    ):
        """The loop elides the oldest exchange, the kb_qa call, before the
        final request; the reply did not see it."""
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "consumer lag?"})),
            calls(("search_file", {"evidence_id": "ev_196400000001"})),
            _answer("Answered from the log.", "kb1"),
        )
        registry = _KbRegistry("kb_qa", "search_file")
        engine, _ = terminal_engine(provider, registry)
        bound = engine.generator._bound_tool_loop_messages

        def eliding(messages, *args, **kwargs):
            out = bound(messages, *args, **kwargs)
            if not any(m.get("name") == "search_file" for m in out):
                return out
            return [
                m
                for m in out
                if m.get("tool_call_id") != "call_0_kb_qa"
                and not any(
                    tc.get("id") == "call_0_kb_qa" for tc in (m.get("tool_calls") or [])
                )
            ]

        monkeypatch.setattr(engine.generator, "_bound_tool_loop_messages", eliding)

        result = await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))

        assert registry.executed == ["kb_qa", "search_file"]  # the search ran
        assert _cited(result) == []


class TestOnlyWhatWasReadIsCited:
    """The real tool in the real loop: what makes a found section citable."""

    async def _run(self, provider, registry):
        engine, _ = terminal_engine(provider, registry)
        return await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))

    def _listed(self):
        """``kb2`` scores under the floor, so it is listed by title only."""
        return _KbRegistry(
            "kb_qa", chunks=(_chunk("rb_kafka"), _chunk("rb_weak", 0.4, "Weak."))
        )

    async def test_a_section_listed_by_title_only_is_not_cited(self):
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "lag?"})), _answer("ok", "kb1", "kb2")
        )
        result = await self._run(provider, self._listed())
        assert _cited(result) == [("rb_kafka", KB_QA_TRIGGER)]

    async def test_a_listed_section_read_by_its_id_is_cited(self):
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "lag?"})),
            calls(("kb_qa", {"section": "kb2"})),
            _answer("ok", "kb2"),
        )
        result = await self._run(provider, self._listed())
        assert _cited(result) == [("rb_weak", KB_QA_TRIGGER)]

    async def test_a_section_the_cap_cut_away_is_not_cited(self, monkeypatch):
        monkeypatch.setattr(StructuredOutputGenerator, "TOOL_RESULT_MAX_CHARS", 700)
        registry = _KbRegistry(
            "kb_qa", chunks=(_chunk("rb_kafka", text="a" * 600), _chunk("rb_cut"))
        )
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "lag?"})), _answer("ok", "kb1", "kb2")
        )
        result = await self._run(provider, registry)
        read = str(provider.requests[1]["messages"])
        assert "[kb1] Runbook rb_kafka" in read and "[kb2]" not in read
        assert _cited(result) == [("rb_kafka", KB_QA_TRIGGER)]

    async def test_a_truncation_retry_that_elides_the_search_does_not_cite_it(
        self, monkeypatch
    ):
        """The retry asks for a longer answer, so its request can carry less."""
        cut = _answer("cut", "kb1")
        cut.stop_reason = StopReason.MAX_TOKENS
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "lag?"})), cut, _answer("whole", "kb1")
        )
        registry = _KbRegistry("kb_qa")
        engine, _ = terminal_engine(provider, registry)
        generator = engine.generator
        bound = generator._bound_tool_loop_messages
        budget = generator._resolve_tool_loop_budget(None, model_name=None)
        monkeypatch.setattr(
            generator,
            "_resolve_tool_loop_budget",
            lambda *a, **k: budget._replace(window=200_000),
        )
        first_window = []

        def eliding(messages, *args, window_tokens=None, **kwargs):
            out = bound(messages, *args, window_tokens=window_tokens, **kwargs)
            first_window.append(window_tokens)
            if window_tokens == first_window[0]:
                return out
            return [m for m in out if m.get("role") not in ("tool", "assistant")]

        monkeypatch.setattr(generator, "_bound_tool_loop_messages", eliding)

        result = await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))

        assert result["agent_response"] == "whole"
        assert len(provider.requests) == 3
        assert _cited(result) == []

    async def test_what_an_earlier_attempt_showed_is_not_the_next_ones(
        self, monkeypatch
    ):
        provider = ScriptedProvider(
            calls(("kb_qa", {"question": "lag?"})), _answer("ok", "kb1", "kb2")
        )
        engine, _ = terminal_engine(provider, _KbRegistry("kb_qa"))
        loop = engine.generator._tool_augmented_generate

        async def after_an_attempt(*args, **kwargs):
            given = [*args, *kwargs.values()]
            context = next(a for a in given if isinstance(a, ToolContext))
            citations = context.kb_citations
            citations.show(
                [i for i, _ in citations.number([_chunk("rb_stale", text="Old.")])]
            )
            return await loop(*args, **kwargs)

        monkeypatch.setattr(
            engine.generator, "_tool_augmented_generate", after_an_attempt
        )
        result = await run_terminal_qa(engine, terminal_case(CaseState.RESOLVED))
        assert _cited(result) == [("rb_kafka", KB_QA_TRIGGER)]


class TestAFailedOverflowRetry:
    async def test_it_leaves_the_report_as_it_was(self):
        from faultmaven.core.investigation.milestone_engine.engine import (
            MilestoneEngine,
        )
        from faultmaven.core.investigation.milestone_engine.errors import (
            MilestoneEngineError,
        )
        from faultmaven.exceptions import TOKEN_LIMIT

        engine = MilestoneEngine(
            MagicMock(), MagicMock(), investigation_tools=MagicMock()
        )
        overflow = MilestoneEngineError("too long", error_code=TOKEN_LIMIT)
        engine.generator._generate_structured_output_inner = AsyncMock(
            side_effect=[overflow, RuntimeError("retry failed too")]
        )
        rendered = [_entry("rb_pushed", "symptom")]

        with pytest.raises(RuntimeError):
            await engine.generator.generate_structured_output(
                "huge",
                MagicMock(),
                case=investigating_case(),
                user_message="the consumers are still behind",
                redaction_ctx=disabled_redaction(),
                kb_rendered=rendered,
            )

        assert [e["parent_document_id"] for e in rendered] == ["rb_pushed"]
