"""#3710: a tool finds the address that a placeholder in its argument stands for.

With redaction on the model holds only placeholders, and the stored files hold the
values. ``search_file``, ``deep_analysis`` and ``find_entity`` look for the address
itself, what they return still reaches the model hidden, and no secret is turned back.
The address is only for finding: no tool writes it into a prompt or a result.
The context, the sanitizer and the tools are the real ones; the storage, the analyzer
and the model are stubs.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import faultmaven
from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.core.preprocessing.tier2.local_service import LocalTier2Service
from faultmaven.infrastructure.llm.providers import LLMResponse
from faultmaven.infrastructure.security.case_redaction import (
    RELEASED_TYPES,
    CaseRedactionContext,
)
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secrets.marks import TYPES
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.deep_analysis_tool import DeepAnalysisTool
from faultmaven.modules.agent.tools.find_entity_tool import FindEntityTool
from faultmaven.modules.agent.tools.search_file_tool import (
    KEYWORD_QUERY_MAX_CHARS,
    SearchFileTool,
)
from faultmaven.modules.agent.tools.web_search import WebSearchTool
from faultmaven.modules.case.contracts import UploadedFile
from faultmaven.modules.case.domain.models.evidence import CaseEntity, EntityType
from tests.case_builders import investigating_case

pytestmark = [pytest.mark.unit, pytest.mark.security]

FILE = "file_aaaaaaaaaaaa"
IP, MAC, MAIL = "10.61.3.99", "00:1A:2B:3C:4D:5E", "ann.lee@shop.example"
#: Where a placeholder (``{}``) turned back would not be redacted again.
GLUED = pytest.mark.parametrize("glued", ["{0}.1", "{0}{0}", "1{0}"])
#: A stored secret: joined, so that no scanner reads one here.
HIDDEN = "zk8v" + "-qw3rlm"


class _Analyzer:
    """The analyzer's answer for mail addresses, found by their form."""

    def post(self, _url, json, timeout):
        spans = [
            {"start": m.start(), "end": m.end(), "entity_type": "EMAIL_ADDRESS"}
            for m in re.finditer(r"[\w.]+@[\w.]+\w", json["text"])
        ]
        return SimpleNamespace(status_code=200, json=lambda: spans)


def _redaction() -> CaseRedactionContext:
    sanitizer = DataSanitizer()
    sanitizer.analyzer_available = True
    sanitizer.session = _Analyzer()
    return CaseRedactionContext("case_3710", sanitizer)


def _with_secret(entity_type: str) -> tuple[CaseRedactionContext, str]:
    """A context whose registry holds ``HIDDEN`` as ``entity_type``."""
    redaction, placeholder = _redaction(), f"<{entity_type}_0123456789abcdef>"
    redaction._absorb({(entity_type, HIDDEN): placeholder})
    return redaction, placeholder


def _context(redaction: CaseRedactionContext) -> ToolContext:
    upload = UploadedFile(
        file_id=FILE,
        filename="auth.log",
        size_bytes=100,
        uploaded_at_turn=1,
        upload_source="file_upload",
        storage_ref="evidence/auth",
    )
    case = investigating_case(
        statement="Logins fail", current_turn=2, uploaded_files=[upload]
    )
    return ToolContext(
        session_id="s",
        case_id=case.case_id,
        enterprise_id="e",
        user_id="u",
        in_memory_case=case,
        redaction_ctx=redaction,
    )


def _storage(value: str) -> AsyncMock:
    lines = ["start", f"refused from {value} port 22", "idle", "idle", "idle", "idle"]
    lines += ["idle", "idle", f'retry "{value}":443', "done"]
    return AsyncMock(
        retrieve_file=AsyncMock(return_value="\n".join(lines).encode()),
    )


async def _search(redaction, query, value=IP, search_type="keyword", fmt="excerpts"):
    return await SearchFileTool(storage_service=_storage(value)).execute_with_context(
        {
            "evidence_id": FILE,
            "query": query,
            "search_type": search_type,
            "output_format": fmt,
        },
        _context(redaction),
    )


async def _relayed(result, tool: str, redaction) -> str:
    """The result as the model reads it: formatted and redacted by the tool loop."""
    loop = StructuredOutputGenerator
    text = loop._format_tool_result(result, tool)
    return str.__str__((await loop._redact_tool_result(text, redaction))[0])


@pytest.mark.parametrize("fmt", ["excerpts", "count"])
@pytest.mark.parametrize("search_type", ["keyword", "regex"])
@pytest.mark.parametrize("value", [IP, MAC, MAIL])
async def test_search_file_finds_the_hidden_address(value, search_type, fmt):
    redaction = _redaction()
    placeholder = await redaction.asanitize(value)
    assert value not in placeholder, "premise: the model is shown a placeholder"

    result = await _search(redaction, placeholder, value, search_type, fmt)

    assert result.data["results_count"] == 2
    assert result.data["query"] == placeholder
    assert "hidden_value_note" not in result.data
    relayed = await _relayed(result, "search_file", redaction)
    assert value.lower() not in relayed.lower()
    assert relayed.count(placeholder) > 1, "the query, and the lines found"


async def test_a_regex_matches_the_address_literally_and_echoes_the_pattern_as_sent():
    redaction = _redaction()
    pattern = f"from (?P<peer>{await redaction.asanitize(IP)}) port"
    found = await _search(redaction, pattern, search_type="regex")
    other = await _search(redaction, pattern, IP.replace(".", "x"), "regex")
    assert found.data["results_count"] == 1
    assert found.data["query"] == pattern
    assert other.data["results_count"] == 0


@pytest.mark.parametrize("fmt", ["excerpts", "count"])
async def test_the_error_of_an_invalid_pattern_does_not_show_the_address(fmt):
    """``re`` quotes a bad group name, and the redactor does not read an escaped IP."""
    redaction = _redaction()
    pattern = f"(?P<{await redaction.asanitize(IP)}>x)"
    result = await _search(redaction, pattern, search_type="regex", fmt=fmt)
    relayed = await _relayed(result, "search_file", redaction)
    assert "Invalid regex" in relayed
    assert "61" not in re.sub(r"<[^<>]+>", "", relayed)


async def test_the_keyword_limit_reads_the_query_that_is_searched():
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    query = f"{placeholder} " + "x" * (KEYWORD_QUERY_MAX_CHARS - len(IP) - 1)
    assert len(query) > KEYWORD_QUERY_MAX_CHARS
    assert (await _search(redaction, query)).success
    assert not (await _search(redaction, query + "x")).success


@GLUED
async def test_deep_analysis_finds_the_section_and_sends_its_model_no_address(glued):
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    question = f"Why was {placeholder} turned away, not {glued.format(placeholder)}?"
    answer = LLMResponse("ok", 0.9, "test", "m", 1, 1)
    model = AsyncMock(route=AsyncMock(return_value=answer))
    tool = DeepAnalysisTool(LocalTier2Service(model, _storage(IP)))

    result = await tool.execute_with_context(
        {"evidence_id": FILE, "query": question},
        _context(redaction),
    )

    assert f"refused from {IP}" in result.data["excerpts"]
    sent = model.route.await_args.kwargs["messages"][0]["content"]
    assert f"refused from {placeholder}" in sent and IP not in sent
    assert f"Question: {question}" in sent
    assert IP not in await _relayed(result, "deep_analysis", redaction)


@GLUED
@pytest.mark.parametrize("fmt", ["excerpts", "count"])
@pytest.mark.parametrize("search_type", ["keyword", "regex"])
async def test_search_file_names_what_it_found_as_it_was_sent(glued, search_type, fmt):
    """Only the file's own lines hold the address; all else in the answer is ours."""
    redaction = _redaction()
    sent = glued.format(await redaction.asanitize(IP))
    value = glued.format(IP)
    found = (await _search(redaction, sent, value, search_type, fmt)).data
    missed = (await _search(redaction, sent, MAC, search_type, fmt)).data
    assert (found["results_count"], missed["results_count"]) == (2, 0)
    for window in found.pop("results", []):
        assert value in window.pop("excerpt")
        assert window.get("matched_keywords", [sent]) == [sent]
        assert IP not in str(window)
    assert all(value in line for line in found.pop("matched_lines", []))
    assert IP not in str(found) and IP not in str(missed)


@pytest.mark.parametrize("glued", ["{0}", "{0}.1", "{0}{0}", "1{0}"])
async def test_find_entity_asks_the_store_for_the_address(glued):
    redaction = _redaction()
    placeholder = glued.format(await redaction.asanitize(IP))
    row = CaseEntity(
        case_id="case_3710",
        entity_type=EntityType.IP,
        entity_value=glued.format(IP),
        evidence_id="ev_aaaaaaaaaaaa",
        mention_count=2,
        in_error_context=True,
        first_seen_ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    store = AsyncMock(find_entity=AsyncMock(return_value=[row]))

    result = await FindEntityTool(store).execute_with_context(
        {"entity_value": placeholder}, _context(redaction)
    )

    assert store.find_entity.await_args.kwargs["entity_value"] == glued.format(IP)
    assert result.data["entity_value"] == placeholder
    assert result.data["matches"][0]["entity_value"] == placeholder
    assert IP not in await _relayed(result, "find_entity", redaction)


@pytest.mark.parametrize("entity_type", sorted(set(TYPES) - set(RELEASED_TYPES)))
def test_a_secret_of_any_type_is_not_turned_back(entity_type):
    redaction, placeholder = _with_secret(entity_type)
    text, note = redaction.release(f"login {placeholder}", re.escape)
    assert text == f"login {placeholder}"
    assert placeholder in note


@pytest.mark.parametrize("fmt", ["excerpts", "count"])
async def test_search_file_says_what_it_cannot_search_for(fmt):
    redaction, placeholder = _with_secret("PASSWORD")
    for search_type in ("keyword", "regex"):
        missed = await _search(redaction, placeholder, HIDDEN, search_type, fmt)
        assert missed.data["results_count"] == 0
        relayed = await _relayed(missed, "search_file", redaction)
        assert HIDDEN not in relayed
        assert f"cannot search for the hidden value of {placeholder}." in relayed
    found = await _search(redaction, f"refused|{placeholder}", IP, "regex", fmt)
    assert found.data["results_count"] == 1
    assert placeholder in found.data["hidden_value_note"]


async def test_deep_analysis_and_find_entity_do_not_turn_a_secret_back():
    redaction, placeholder = _with_secret("PASSWORD")
    answer = SimpleNamespace(
        answer="ok", excerpts=[], confidence=0.2, backend_used="local_llm"
    )
    tier2 = AsyncMock(analyze=AsyncMock(return_value=answer))
    store = AsyncMock(find_entity=AsyncMock(return_value=[]))

    analysis = await DeepAnalysisTool(tier2).execute_with_context(
        {"evidence_id": FILE, "query": placeholder}, _context(redaction)
    )
    lookup = await FindEntityTool(store).execute_with_context(
        {"entity_value": placeholder}, _context(redaction)
    )

    assert tier2.analyze.await_args.kwargs["search_text"] == placeholder
    assert store.find_entity.await_args.kwargs["entity_value"] == placeholder
    assert placeholder in analysis.data["hidden_value_note"]
    assert placeholder in lookup.data["note"]


async def test_what_is_no_placeholder_of_this_case_passes_unchanged():
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    for text in ("<IP_ADDRESS_0123456789abcdef>", r"(?P<peer>\d+) <none>", ""):
        assert redaction.release(text, re.escape) == (text, "")
    redaction.enabled = False
    assert redaction.release(placeholder) == (placeholder, "")


async def test_web_search_is_given_the_placeholder():
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    provider = AsyncMock(search=AsyncMock(return_value=[]))
    provider.is_available = lambda: True
    await WebSearchTool(provider=provider).execute_with_context(
        {"query": f"blocked {placeholder}"}, _context(redaction)
    )
    sent = str(provider.search.await_args)
    assert placeholder in sent and IP not in sent


def test_only_these_tools_turn_a_placeholder_back():
    """Each reads this deployment's own stores. A tool that sends its argument to an
    outside service must not be added."""
    root = Path(faultmaven.__file__).parent
    callers = {
        path.name
        for path in root.rglob("*.py")
        if "redaction_ctx.release(" in path.read_text(encoding="utf-8")
    }
    assert callers == {
        "search_file_tool.py",
        "deep_analysis_tool.py",
        "find_entity_tool.py",
    }
