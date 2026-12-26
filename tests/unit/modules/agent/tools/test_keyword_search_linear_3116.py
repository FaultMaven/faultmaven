"""``search_file``'s keyword search, linear under a declared query limit (#3116 B6).

Keyword search runs in the API process. On ``main`` it built every matching
line's window before the cap, rebuilt a window's excerpt each time it grew, and
ran its fallback once per keyword: ``ERROR WARN zzznomatch`` held the event loop
21.5 s over a 12 MB log. Now each mode is one pass over the file that keeps the
first ``cap`` windows (``keyword_excerpts``, ``keyword_lines``), and a query
over ``KEYWORD_QUERY_MAX_CHARS`` is refused before any scan, since a term's
substring test grows with its length.

The answers within the limit are ``main``'s, captured at ``9e50bf1b0`` by
running its code (``keyword_search_oracle_9e50bf1b0.json``), never typed: its
uncapped lists, so the first ``cap`` of each and its length. Regex output,
whose window rule the keyword search now shares, is captured there too.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.modules.agent.tools import search_file_worker
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.search_file_tool import (
    KEYWORD_QUERY_MAX_CHARS,
    SearchFileTool,
)
from faultmaven.modules.agent.tools.search_file_worker import (
    keyword_excerpts,
    keyword_lines,
    regex_excerpts,
    regex_lines,
)
from faultmaven.modules.case.contracts import UploadedFile
from tests.model_content import disabled_redaction
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

_ORACLE = json.loads(
    (Path(__file__).parent / "keyword_search_oracle_9e50bf1b0.json").read_text()
)


def _items(results: list[dict]) -> list[list]:
    """Each result's fields in order: the model reads them serialized."""
    return [list(r.items()) for r in results]


def _numbered(lines: list[dict]) -> list[dict]:
    """The oracle's lines as the module gives them since #3128: numbered."""
    return [{**m, "content": f"{m['line']}: {m['content']}"} for m in lines]


def _context() -> ToolContext:
    ev = MagicMock()
    ev.evidence_id = "ev_abc"
    ev.source_file_id = "file_0123456789ab"
    upload = UploadedFile(
        file_id="file_0123456789ab",
        filename="app.log",
        size_bytes=1,
        uploaded_at_turn=1,
        storage_ref="evidence/case_123/app.log",
        upload_source="file_upload",
    )
    case = MagicMock()
    case.case_id = "case_123"
    case.evidence = [ev]
    case.uploaded_files = [upload]
    case.find_uploaded_file.side_effect = lambda fid: (
        upload if fid == upload.file_id else None
    )
    return ToolContext(
        session_id="sess_1",
        case_id="case_123",
        enterprise_id="org_1",
        user_id="user_1",
        in_memory_case=case,
        redaction_ctx=disabled_redaction(),
    )


def _tool(content: str) -> SearchFileTool:
    storage = AsyncMock()
    storage.retrieve_file = AsyncMock(return_value=content.encode())
    return SearchFileTool(storage_service=storage)


# --- Within the limit: main's answers ---------------------------------------


@pytest.mark.parametrize("case", _ORACLE["keyword"], ids=lambda c: repr(c["query"]))
def test_a_keyword_search_answers_as_main_did(case):
    content = _ORACLE["contents"][case["content"]]
    for mode, expected in (
        ("excerpts", case["excerpts"]),
        ("lines", _numbered(case["lines"])),
    ):
        for cap in sorted({1, 2, 3, 5, 200, len(expected), len(expected) + 1} - {0}):
            if mode == "excerpts":
                kept, total = keyword_excerpts(
                    content, case["query"], case["context_lines"], cap
                )
            else:
                kept, total = keyword_lines(content, case["query"], cap)
            assert (_items(kept), total) == (_items(expected[:cap]), len(expected))


@pytest.mark.parametrize("case", _ORACLE["regex"], ids=lambda c: repr(c["pattern"]))
def test_a_regex_search_answers_as_before(case):
    content = _ORACLE["contents"][case["content"]]
    excerpts = regex_excerpts(
        content, case["pattern"], case["context_lines"], case["cap"]
    )
    lines = regex_lines(content, case["pattern"], case["cap"])
    assert (_items(excerpts[0]), excerpts[1]) == (
        _items(case["excerpts"][0]),
        case["excerpts"][1],
    )
    assert (_items(lines[0]), lines[1]) == (
        _items(_numbered(case["lines"][0])),
        case["lines"][1],
    )


@pytest.mark.parametrize(
    "case", _ORACLE["execute"], ids=lambda c: json.dumps(c["params"], sort_keys=True)
)
async def test_the_tool_answers_as_main_did(case):
    result = await _tool(_ORACLE["execute_content"]).execute_with_context(
        params={"evidence_id": "ev_abc", **case["params"]}, context=_context()
    )
    assert {
        "success": result.success,
        "data": result.data,
        "error": result.error,
        "timed_out": result.timed_out,
    } == case["expected"]


def test_the_oracle_covers_the_shapes_it_pins():
    cases = _ORACLE["keyword"]
    partial = [
        c for c in cases if c["excerpts"] and "partial_match" in c["excerpts"][0]
    ]
    assert _ORACLE["captured_at"].startswith("9e50bf1b00")
    # Duplicate keywords, in both passes' output.
    assert any(
        len(set(r["matched_keywords"])) < len(r["matched_keywords"])
        for c in cases
        for r in c["excerpts"]
    )
    assert any(r["relevance"] == 1 / 3 for c in partial for r in c["excerpts"])
    # A line-1 window marked with a keyword its first line does not hold.
    assert any(
        w["line_start"] == 1
        and w["matched_keywords"][0] not in w["excerpt"].split("\n")[0].lower()
        for c in partial
        for w in c["excerpts"][:1]
    )
    # Adjacent windows stay apart; a window clamped at the end of the file.
    assert any(
        a["line_end"] + 1 == b["line_start"]
        for c in cases
        for a, b in zip(c["excerpts"], c["excerpts"][1:])
    )
    assert any(
        w["line_end"] == _ORACLE["contents"][c["content"]].count("\n") + 1
        and w["line_start"] > max(1, w["line_end"] - 2 * c["context_lines"])
        for c in cases
        for w in c["excerpts"][-1:]
    )
    assert any("\r" in content for content in _ORACLE["contents"])
    assert any(not c["excerpts"] and c["query"].strip() for c in cases)
    assert any(
        len(c["params"]["query"]) == KEYWORD_QUERY_MAX_CHARS for c in _ORACLE["execute"]
    )


# --- The limit ---------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["excerpts", "count"])
async def test_a_query_over_the_limit_is_refused_before_any_scan(
    output_format, monkeypatch
):
    refuse = MagicMock(side_effect=AssertionError("scanned"))
    monkeypatch.setattr(search_file_worker, "keyword_excerpts", refuse)
    monkeypatch.setattr(search_file_worker, "keyword_lines", refuse)
    tool = _tool("ERROR " * 100)
    query = "ERROR " * 21 + "abc"  # 129 characters
    assert len(query) == KEYWORD_QUERY_MAX_CHARS + 1

    result = await tool.execute_with_context(
        params={
            "evidence_id": "ev_abc",
            "query": query,
            "output_format": output_format,
        },
        context=_context(),
    )

    assert result.success is False and result.timed_out is False
    assert result.error == (
        "A keyword query takes at most 128 characters; this one has 129. Use "
        "fewer or shorter terms, or a regex search."
    )
    refuse.assert_not_called()
    tool.storage_service.retrieve_file.assert_not_awaited()


async def test_a_query_at_the_limit_is_searched():
    query = "ERROR " * 21 + "ab"
    assert len(query) == KEYWORD_QUERY_MAX_CHARS
    result = await _tool("x\nERROR here\ny").execute_with_context(
        params={"evidence_id": "ev_abc", "query": query}, context=_context()
    )
    assert result.success is True
    assert result.data["results"][0]["matched_keywords"] == ["error"] * 21


async def test_a_regex_pattern_has_no_keyword_limit():
    tool = _tool("x")
    tool._regex_in_worker = AsyncMock(return_value=([], 0))
    result = await tool.execute_with_context(
        params={"evidence_id": "ev_abc", "query": "a" * 300, "search_type": "regex"},
        context=_context(),
    )
    assert result.success is True
    tool._regex_in_worker.assert_awaited_once()


def test_the_query_parameter_states_the_limit():
    text = SearchFileTool().parameters_schema["properties"]["query"]["description"]
    assert f"at most {KEYWORD_QUERY_MAX_CHARS} characters" in text


# --- Growth: linear in the file, whatever the match count --------------------

#: The hostile shape: lines of one letter, and terms of that letter with one
#: other where CPython's substring search pays most for it (probed per term
#: length: near the end, not the middle); each term distinct, since a duplicate
#: is tested once. Each query is within the limit, and no line holds any term,
#: so a query of two or more runs the fallback.
_LONG_LINE = "a" * 2400


def _terms(count: int, length: int, at: int) -> str:
    return " ".join(
        "a" * at + odd + "a" * (length - at - 1)
        for odd in "bcdefghijklmnopqrstuvwxyz0123456789"[:count]
    )


_HOSTILE = {
    "one term of 128": _terms(1, 128, at=125),
    "two terms of 63": _terms(2, 63, at=59),
    "seven terms of 17": _terms(7, 17, at=14),
    "thirty-two terms of 3": _terms(32, 3, at=2),
}

#: The dense shape: a keyword on every line, so every line's window joins one.
#: ``ERROR WARN zzznomatch`` is the query that took 21.5 s on ``main``.
_DENSE_QUERIES = ["ERROR", "ERROR WARN zzznomatch"]


def _dense_log(n: int) -> str:
    return "\n".join(
        f"2024-01-15 10:{i % 60:02d}:00 ERROR worker-{i % 97} request failed: "
        f"upstream {'WARN slow' if i % 5 == 0 else 'reset'} after 30s"
        for i in range(n)
    )


def _search(query: str, output_format: str):
    if output_format == "count":
        return lambda content: keyword_lines(content, query, 200)
    return lambda content: keyword_excerpts(content, query, 3, 20)


def test_the_hostile_queries_are_within_the_limit():
    for query in _HOSTILE.values():
        assert len(query) <= KEYWORD_QUERY_MAX_CHARS
        assert keyword_excerpts("\n".join([_LONG_LINE] * 3), query, 3, 20) == ([], 0)


@pytest.mark.performance
@pytest.mark.parametrize("output_format", ["excerpts", "count"])
@pytest.mark.parametrize("shape", _HOSTILE)
def test_a_hostile_query_is_linear_in_the_file(shape, output_format):
    assert_linear_growth(
        _search(_HOSTILE[shape], output_format),
        lambda n: "\n".join([_LONG_LINE] * n),
        small=24,
        label=f"keyword search ({output_format}), {shape}, over 2,400-character lines",
    )


@pytest.mark.performance
@pytest.mark.parametrize("output_format", ["excerpts", "count"])
@pytest.mark.parametrize("query", _DENSE_QUERIES)
def test_a_keyword_on_every_line_is_linear_in_the_file(query, output_format):
    """The excerpts format was super-linear on ``main``: each line's window grew
    the one before it and rebuilt its excerpt. The count format was linear
    there: a guard."""
    assert_linear_growth(
        _search(query, output_format),
        _dense_log,
        small=400,
        label=f"keyword search ({output_format}) for {query!r}, a match on every line",
    )
