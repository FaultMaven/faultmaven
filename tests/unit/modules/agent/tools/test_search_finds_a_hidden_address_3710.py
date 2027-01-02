"""#3710: a tool finds the address that a placeholder in its argument stands for.

With redaction on the model holds only placeholders, and the stored files hold the
values. ``search_file`` and ``deep_analysis`` match lines in a copy of the file that
marks the address, and take every text from the file itself; ``find_entity`` looks the
address up. No address, and no marker, is in anything they write.
The context, the sanitizer and the tools are the real ones; the storage, the analyzer
and the model are stubs.
"""

from __future__ import annotations

import json
import logging
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.core.preprocessing.tier2.local_service import LocalTier2Service
from faultmaven.infrastructure import worker_process
from faultmaven.infrastructure.llm.providers import LLMResponse
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secrets.marks import TYPES
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.deep_analysis_tool import DeepAnalysisTool
from faultmaven.modules.agent.tools.find_entity_tool import FindEntityTool
from faultmaven.modules.agent.tools.kb_tool_adapter import (
    CaseEvidenceQAAdapter,
    KBToolAdapter,
)
from faultmaven.modules.agent.tools.search_file_tool import SearchFileTool
from faultmaven.modules.agent.tools.vectorize_file_tool import VectorizeFileTool
from faultmaven.modules.agent.tools.web_search import WebSearchTool
from faultmaven.modules.case.contracts import UploadedFile
from faultmaven.modules.case.domain.models.evidence import CaseEntity, EntityType
from tests.case_builders import investigating_case
from tests.utils import admit_every_parent

pytestmark = [pytest.mark.unit, pytest.mark.security]

FILE = "file_aaaaaaaaaaaa"
IP, MAC, MAIL = "10.0.0.5", "00:1A:2B:3C:4D:5E", "ann.lee@shop.example"
#: A placeholder that no case registered.
UNKNOWN = "<IP_ADDRESS_0123456789abcdef>"
#: A stored secret: joined, so that no scanner reads one here.
HIDDEN = "zk8v" + "-qw3rlm"
MODES = [(s, f) for s in ("keyword", "regex") for f in ("count", "excerpts")]
each_mode = pytest.mark.parametrize("search_type, fmt", MODES)


class _Analyzer:
    """The analyzer's answer for mail addresses, found by their form."""

    def post(self, _url, json, timeout):
        spans = [
            {"start": m.start(), "end": m.end(), "entity_type": "EMAIL_ADDRESS"}
            for m in re.finditer(r"\b[\w.=+-]+@[\w.]+\w", json["text"])
        ]
        return SimpleNamespace(status_code=200, json=lambda: spans)


def _redaction(**secret: str) -> CaseRedactionContext:
    """A context; ``secret``: a type whose registry holds ``HIDDEN``."""
    sanitizer = DataSanitizer()
    sanitizer.analyzer_available = True
    sanitizer.session = _Analyzer()
    redaction = CaseRedactionContext("case_3710", sanitizer)
    redaction._absorb({(t, HIDDEN): p for t, p in secret.items()})
    return redaction


def _context(redaction: CaseRedactionContext, **fields) -> ToolContext:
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
        **fields,
    )


def _storage(text: str) -> AsyncMock:
    return AsyncMock(retrieve_file=AsyncMock(return_value=text.encode()))


async def _search(redaction, text, query, search_type="keyword", fmt="count"):
    tool = SearchFileTool(storage_service=_storage(text), context_lines=0)
    params = {"evidence_id": FILE, "query": query, "output_format": fmt}
    return await tool.execute_with_context(
        {**params, "search_type": search_type}, _context(redaction)
    )


async def _analyze(redaction, text, question) -> tuple[dict, str]:
    """``deep_analysis``'s data, and the prompt its model was sent."""
    answer = LLMResponse("ok", 0.9, "test", "m", 1, 1)
    model = AsyncMock(route=AsyncMock(return_value=answer))
    service = LocalTier2Service(model, _storage(text), context_lines=0)
    result = await DeepAnalysisTool(service).execute_with_context(
        {"evidence_id": FILE, "query": question}, _context(redaction)
    )
    sent = model.route.await_args.kwargs["messages"][0]["content"]
    return result.data, str.__str__(sent)


async def _relayed(result, tool: str, redaction) -> str:
    """The result as the model reads it: formatted and redacted by the tool loop."""
    loop = StructuredOutputGenerator
    text = loop._format_tool_result(result, tool)
    return str.__str__((await loop._redact_tool_result(text, redaction))[0])


def _found(data: dict) -> list[str]:
    """The lines a result shows, as the file holds them."""
    shown = data.get("matched_lines") or [r["excerpt"] for r in data.get("results", [])]
    return [re.sub(r"^\d+: ", "", x) for text in shown for x in text.split("\n")]


@each_mode
@pytest.mark.parametrize("value", [IP, MAC, MAIL])
async def test_search_file_finds_the_hidden_address(value, search_type, fmt):
    redaction = _redaction()
    placeholder = await redaction.asanitize(value)
    assert value not in placeholder, "premise: the model is shown a placeholder"
    lines = [f"refused from {value} port 22", "idle", f'retry "{value}":443']

    result = await _search(redaction, "\n".join(lines), placeholder, search_type, fmt)

    assert _found(result.data) == [lines[0], lines[2]]
    assert result.data["query"] == placeholder
    assert "hidden_value_note" not in result.data
    relayed = await _relayed(result, "search_file", redaction)
    assert value.lower() not in relayed.lower()
    assert f"refused from {placeholder} port 22" in relayed


@each_mode
@pytest.mark.parametrize(
    "value, others",
    [
        (IP, ["10.0.0.50", "110.0.0.5", "210.0.0.5", "10.0.0.5.1", "1.10.0.0.5"]),
        (MAC, [f"FF:{MAC}", "00:1A:2B:3C:4D:5F"]),
        (
            MAIL,
            [f"jo{MAIL}", f"jo.{MAIL}", f"jo+{MAIL}", f"{MAIL}.org", f"{MAIL}-x.org"],
        ),
    ],
)
async def test_a_neighbour_of_the_address_never_matches(
    value, others, search_type, fmt
):
    redaction = _redaction()
    placeholder = await redaction.asanitize(value)
    text = "\n".join([*others, f"hit {value}."])
    result = await _search(redaction, text, placeholder, search_type, fmt)
    assert _found(result.data) == [f"hit {value}."]


async def test_every_spelling_is_found_and_the_result_says_so():
    """A packet log's ``MAC=`` joins two addresses and a type."""
    redaction = _redaction()
    run = f"MAC=00:11:22:33:44:55:{MAC.lower()}:08:00"
    for value, others in {
        MAC: [MAC.lower(), MAC.replace(":", "-"), run],
        MAIL: ["Ann.Lee@SHOP.example"],
    }.items():
        placeholder = await redaction.asanitize(value)
        text = "\n".join([value, *others])
        result = await _search(redaction, text, placeholder)
        assert _found(result.data) == [value, *others]
        assert (
            f"also writes {placeholder} another way" in result.data["hidden_value_note"]
        )


@each_mode
@pytest.mark.parametrize("before", "+-.%")
async def test_a_mail_address_is_found_where_a_line_starts_with_a_sign(
    before, search_type, fmt
):
    """A diff line: the redactor reads the address after its sign."""
    redaction = _redaction()
    placeholder = await redaction.asanitize(MAIL)
    line = f"{before}{MAIL} added"
    assert await redaction.asanitize(line) == f"{before}{placeholder} added"
    result = await _search(redaction, line, placeholder, search_type, fmt)
    assert _found(result.data) == [line]


@pytest.mark.parametrize("joined", ["{}", '"{}",', "({})?"])
async def test_two_spellings_of_one_address_are_one_address(joined):
    redaction = _redaction()
    for value, other in (
        (MAC, MAC.replace(":", "-").lower()),
        (MAIL, "Ann.Lee@SHOP.example"),
    ):
        first, second = [await redaction.asanitize(v) for v in (value, other)]
        assert first != second, "premise: the model is shown two placeholders"
        text = f"a {value}\nb {other}\nc {second}\nd"
        for query in (first, second, f"{first} {second}"):
            result = await _search(redaction, text, joined.format(query))
            assert _found(result.data) == text.split("\n")[:3]
        assert "hidden_value_note" not in result.data, "the query names both"
        pattern = await _search(redaction, text, f"^b {first}", "regex")
        assert _found(pattern.data) == [f"b {other}"]


@pytest.mark.parametrize(
    "query, finds",
    [
        ("SRC={}", ["SRC=10.0.0.5 DST=10.0.0.9"]),
        ("(DST={}),", ["SRC=10.0.0.9 DST=10.0.0.5"]),
        ("{}:443", ["to 10.0.0.5:443"]),
        ("{}:443?", ["to 10.0.0.5:443"]),
        ("443 {}", ["443 from 10.0.0.5", "to 10.0.0.5:443"]),
    ],
)
async def test_a_word_keeps_what_it_holds_beside_the_address(query, finds):
    redaction = _redaction()
    query = query.format(await redaction.asanitize(IP))
    lines = ["SRC=10.0.0.9 DST=10.0.0.5", "SRC=10.0.0.5 DST=10.0.0.9"]
    lines += ["443 from 10.0.0.5", "to 10.0.0.5:443"]
    for fmt in ("count", "excerpts"):
        result = await _search(redaction, "\n".join(lines), query, fmt=fmt)
        assert sorted(_found(result.data)) == sorted(finds)
    data, _ = await _analyze(redaction, "\n".join(lines), query.replace("443 ", ""))
    assert all(line in data["excerpts"] for line in finds)


@pytest.mark.parametrize(
    "written",
    [
        "{}?",
        '"{}",',
        "({})",
        "{}, and",
        "{}'s",
        "`{}`'s",
        "“{}”’s",
        "why ({})?",
        r"\{}",
    ],
)
async def test_what_touches_a_placeholder_does_not_hide_it(written):
    redaction = _redaction()
    question = written.format(await redaction.asanitize(IP))
    line = f"and why refused {IP} port 22"
    assert _found((await _search(redaction, line, question)).data) == [line]
    data, _ = await _analyze(redaction, f"{line}\nidle", question.replace("and", ""))
    assert line in data["excerpts"] and "idle" not in data["excerpts"]


async def test_an_address_late_in_a_long_question_is_looked_for():
    redaction = _redaction()
    words = " ".join(f"word{n:02d}" for n in range(40))
    question = f"{words} {await redaction.asanitize(IP)}"
    data, sent = await _analyze(redaction, f"idle\nrefused {IP}", question)
    assert f"refused {IP}" in data["excerpts"]
    assert f"Question: {question}\n" in sent


@pytest.mark.parametrize(
    "pattern, finds",
    [
        (r"from \<{}\> port", True),
        (r"from (?P<peer>{0}) port", True),
        (r"from (?:{0} ?)+port", True),
        (r"^from {0}? port \d+$", True),
        (r"(?:{0} ){{2}}", False),
        (r"^[{0}]$", False),
        (r"\b{0}\b", True),
        (r"\W{0}\W", True),
        (r"\w{0}|{0}\w", False),
        (r"from\b{0}", False),
    ],
)
async def test_a_pattern_acts_on_the_placeholder_not_on_its_digits(pattern, finds):
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    given = placeholder[1:-1] if r"\<" in pattern else placeholder
    text = f"from {IP} port 22\n5\nfrom {IP[:-1]} port 22"
    result = await _search(redaction, text, pattern.format(given), "regex")
    assert _found(result.data) == ([f"from {IP} port 22"] if finds else [])


async def test_a_word_does_not_match_inside_the_placeholder():
    redaction = _redaction()
    query = f"{await redaction.asanitize(IP)} address"
    result = await _search(redaction, f"{IP} up\n{IP} address changed", query)
    assert _found(result.data) == [f"{IP} address changed"]


@each_mode
async def test_a_secret_after_the_address_stays_hidden(search_type, fmt):
    """The placeholder in the address's place would keep it from being read."""
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    text = f"{IP} password: {HIDDEN}"
    assert HIDDEN in await redaction.asanitize(f"{placeholder} password: {HIDDEN}")

    result = await _search(redaction, text, placeholder, search_type, fmt)
    data, sent = await _analyze(redaction, text, placeholder)

    assert _found(result.data) == [text] and text in data["excerpts"]
    assert HIDDEN not in await _relayed(result, "search_file", redaction)
    assert HIDDEN not in sent and placeholder in sent


@pytest.mark.parametrize(
    "pattern",
    ["(?P<a>x)(?P<a>{})", "(?P{}>x)", "[{}-a]", "(?P<a {}>x)", "(?P<a>x)(?P={})"],
)
@pytest.mark.parametrize("fmt", ["count", "excerpts"])
async def test_an_invalid_pattern_is_answered_with_the_placeholder(pattern, fmt):
    redaction = _redaction()
    pattern = pattern.format(await redaction.asanitize(IP))
    result = await _search(redaction, IP, pattern, "regex", fmt)
    shown = json.dumps(result.data, ensure_ascii=False)
    assert "Invalid regex" in shown
    assert "\U00010600" not in shown and "U00010600" not in shown


async def test_matched_keywords_name_the_placeholder():
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    text = f"refused from={IP}{placeholder}"
    for query, keywords in (
        (f"Refused {placeholder}", [placeholder, "refused"]),
        (f"{placeholder} absent", [placeholder]),
        (f"FROM={placeholder}", [f"from={placeholder}"]),
        (f"{placeholder}" * 2, [f"{placeholder}" * 2]),
    ):
        result = await _search(redaction, text, query, fmt="excerpts")
        assert result.data["results"][0]["matched_keywords"] == keywords


@each_mode
@pytest.mark.parametrize("entity_type", ["PASSWORD", "US_SSN"])
async def test_a_placeholder_that_cannot_be_looked_for_is_named(
    entity_type, search_type, fmt
):
    secret = f"<{entity_type}_0123456789abcdef>"
    redaction = _redaction(**{entity_type: secret})
    for query in (secret, UNKNOWN):
        text = f"login {HIDDEN}\nstored {query}"
        result = await _search(redaction, text, query, search_type, fmt)
        assert _found(result.data) == [f"stored {query}"], "the search still runs"
        assert f"Not searched for: {query}." in result.data["hidden_value_note"]
        assert HIDDEN not in json.dumps(result.data["hidden_value_note"])


def test_no_secret_type_is_taken_for_an_address():
    for entity_type in set(TYPES) - {"IP_ADDRESS", "MAC_ADDRESS", "EMAIL_ADDRESS"}:
        secret = f"<{entity_type}_0123456789abcdef>"
        value, note = _redaction(**{entity_type: secret}).address_named(secret)
        assert value == secret and secret in note


#: Pieces of ``{0}``, a placeholder of the case (``{1}`` its digits), and patterns.
PIECES = [
    "<ip_address_{1}>",
    "IP_ADDRESS_{1}",
    "{1}",
    "<IP_ADDRESS_{1:.5}",
    "<ip_address_5cf1ab12cd34ef56>",
    "MAC_ADDRESS_3d58",
    "<IP_ADDRESS_",
    "<IP_ADDRESS.*?>",
    "<IP_ADDRESS_[0-9a-f]+>",
    "<PASSWORD_[0-9a-f]+>",
    "PASSWORD_[0-9a-f]+",
    r"<PASSWORD_\w+>",
    r"<IP_ADDRESS\w+>",
    r"<(?:IP|MAC)_ADDRESS_\w+>",
    r"<\w+_[a-f0-9]{{16}}>",
]
NOT_PIECES = [
    "SMTP_EMAIL_ADDRESS_FROM",
    "HOST_IP_ADDRESS_MISSING",
    "HOST_IP_ADDRESS_.*",
    "<ip_address>",
    "server.ip_address.v4",
    "<body.*?>",
    "ip_address_list",
    "ip_address[0]",
    r"ip_address\s*=\s*(\S+)",
    "IP_ADDRESS_1=",
    "<ITEM_1>",
    "req_[0-9a-f]+ 20270102",
]


@pytest.mark.parametrize("query, noted", [(q, True) for q in PIECES])
async def test_a_piece_of_a_placeholder_is_said_not_to_be_looked_for(query, noted):
    await _assert_noted(query, noted)


@pytest.mark.parametrize("query, noted", [(q, False) for q in NOT_PIECES])
async def test_a_query_without_a_placeholder_gets_no_note(query, noted):
    await _assert_noted(query, noted)


async def _assert_noted(query: str, noted: bool) -> None:
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    if noted:
        digits = placeholder.rpartition("_")[2][:-1]
        query = query.format(placeholder, digits)
    for search_type, fmt in MODES:
        data = (await _search(redaction, "idle", query, search_type, fmt)).data
        said = "not written as it is shown" in data.get("hidden_value_note", "")
        assert said is noted, (search_type, fmt)
    data, _ = await _analyze(redaction, "idle", query)
    assert ("hidden_value_note" in data) is noted
    store = AsyncMock(find_entity=AsyncMock(return_value=[]))
    result = await FindEntityTool(store).execute_with_context(
        {"entity_value": query}, _context(redaction)
    )
    assert result.data["note"].startswith("Not searched" if noted else "Rows ordered")


async def test_what_is_not_searched_for_does_not_displace_the_question():
    """``deep_analysis`` reads 128 characters of words: five placeholders."""
    redaction = _redaction()
    unknown = " ".join(f"<PASSWORD_{n:016x}>" for n in range(6))
    question = f"timeouts {unknown} {await redaction.asanitize(IP)}"
    data, _ = await _analyze(redaction, f"timeouts\nidle\n{IP}", question)
    assert "\ntimeouts\n" in data["excerpts"] and f"\n{IP}\n" in data["excerpts"]


async def test_more_addresses_than_there_are_markers_are_named():
    redaction = _redaction()
    values = [f"10.1.{n // 250}.{n % 250}" for n in range(302)]
    shown = (await redaction.asanitize(" ".join(values))).split()
    _, query, names, note = await redaction.sought_in("", "|".join(shown), False)
    assert len(names) == 300
    assert all(c.isalpha() and c.lower() == c for c in names), "a word character"
    assert note.startswith(f"Not searched for: {shown[300]}, {shown[301]}.")
    assert query.endswith(f"{shown[300]}|{shown[301]}")


async def test_a_line_that_holds_a_mail_address_as_a_password_shows_the_secret_only():
    redaction = _redaction()
    placeholder = await redaction.asanitize(MAIL)
    secret = (await redaction.asanitize(f"password={MAIL}")).partition("=")[2]
    assert secret.startswith("<PASSWORD_"), "premise: the same text, as a secret"
    text = f"password={MAIL}\nstored {secret}"
    result = await _search(redaction, text, placeholder)
    assert _found(result.data) == [f"password={MAIL}"]
    relayed = await _relayed(result, "search_file", redaction)
    assert MAIL not in relayed and f"password={secret}" in relayed
    result = await _search(redaction, text, f"{placeholder}|{secret}", "regex")
    assert f"Not searched for: {secret}." in result.data["hidden_value_note"]


async def test_deep_analysis_carries_the_note():
    data, _ = await _analyze(_redaction(), "idle", f"who is {UNKNOWN}")
    assert UNKNOWN in data["hidden_value_note"]
    data, _ = await _analyze(_redaction(), "idle", "who is there")
    assert "hidden_value_note" not in data


async def test_find_entity_asks_the_store_for_the_address():
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    row = CaseEntity(
        case_id="case_3710",
        entity_type=EntityType.IP,
        entity_value=IP,
        evidence_id="ev_aaaaaaaaaaaa",
        mention_count=2,
        in_error_context=True,
        first_seen_ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    store = AsyncMock(find_entity=AsyncMock(return_value=[row]))

    async def look_up(value):
        return await FindEntityTool(store).execute_with_context(
            {"entity_value": value}, _context(redaction)
        )

    result = await look_up(placeholder)
    assert store.find_entity.await_args.kwargs["entity_value"] == IP
    assert result.data["matches"][0]["entity_value"] == placeholder
    assert IP not in json.dumps(result.data)
    assert result.data["note"].startswith("Rows ordered by")
    for other in (UNKNOWN, f"{placeholder}:22"):
        result = await look_up(other)
        assert store.find_entity.await_args.kwargs["entity_value"] == other
        assert result.data["note"].startswith("Not searched for: <IP_ADDRESS_")


async def test_every_other_tool_gets_the_placeholder():
    """``web_search`` sends its query out of the deployment."""
    redaction = _redaction()
    placeholder = await redaction.asanitize(IP)
    web = AsyncMock(search=AsyncMock(return_value=[]))
    web.is_available = lambda: True
    kb = AsyncMock(hybrid_search=AsyncMock(return_value=[]))
    evidence = AsyncMock(_arun=AsyncMock(return_value="none"))
    context = _context(redaction, kb_scope_filter={"scope": "global"})
    for tool, argument, given in (
        (WebSearchTool(provider=web), "query", web.search),
        (KBToolAdapter(kb, admit=admit_every_parent), "question", kb.hybrid_search),
        (CaseEvidenceQAAdapter(evidence), "question", evidence._arun),
    ):
        await tool.execute_with_context({argument: f"who {placeholder}"}, context)
        assert placeholder in str(given.await_args) and IP not in str(given.await_args)
    missed = await VectorizeFileTool(AsyncMock(), AsyncMock()).execute_with_context(
        {"evidence_id": placeholder}, context
    )
    assert placeholder in missed.error and IP not in missed.error


_ORACLE = json.loads(
    (Path(__file__).parent / "search_file_oracle_bc2beae55.json").read_text()
)


@pytest.mark.parametrize("case", _ORACLE["cases"], ids=lambda c: str(c["params"]))
async def test_without_a_placeholder_the_answer_is_mains(case):
    params, expected = case["params"], case["expected"]
    tool = SearchFileTool(storage_service=_storage(_ORACLE["content"]))
    result = await tool.execute_with_context(
        {**params, "evidence_id": FILE}, _context(_redaction())
    )
    given = {"evidence_id": FILE, "label": "auth.log"}
    assert result.data == {**expected["data"], **given}


@pytest.mark.parametrize(
    "search_type, fmt, shown",
    [
        ("keyword", "count", None),
        ("regex", "count", None),
        ("keyword", "excerpts", {"matched_keywords": [UNKNOWN.lower()]}),
        ("regex", "excerpts", {"match_line": 2}),
    ],
)
async def test_with_redaction_off_the_answer_is_mains(search_type, fmt, shown):
    """Captured by running ``main`` at b8d88b13a on this file and query."""
    redaction = _redaction()
    redaction._absorb({("IP_ADDRESS", IP): UNKNOWN})
    redaction.enabled = False
    line = f"2: shown as {UNKNOWN}"
    data = {"evidence_id": FILE, "label": "auth.log", "search_type": search_type}
    data |= {"query": UNKNOWN, "output_format": fmt, "results_count": 1}
    data |= {"truncated": False}
    if shown is None:
        data |= {"match_count": 1, "matched_lines": [line]}
    else:
        window = {"excerpt": line, "line_start": 2, "line_end": 2, **shown}
        window |= {"relevance": 1.0} if search_type == "keyword" else {}
        data |= {"total_matches": 1, "results": [window]}

    text = f"refused from {IP} port 22\nshown as {UNKNOWN}\nidle"
    result = await _search(redaction, text, UNKNOWN, search_type, fmt)

    assert result.data == data


@each_mode
async def test_no_address_and_no_marker_in_anything_written(
    search_type, fmt, monkeypatch, caplog
):
    """Lines of addresses, their neighbours and secrets, joined at random."""
    caplog.set_level(logging.DEBUG)
    requests, run = [], worker_process.run

    async def spied(module, request, **kwargs):
        requests.append(json.dumps(request, ensure_ascii=False))
        return await run(module, request, **kwargs)

    monkeypatch.setattr(worker_process, "run", spied)
    redaction, rng = _redaction(), random.Random(3710)
    tokens = [IP, MAC, MAC.lower(), MAIL, f"1{IP}", f"{IP}.1", f"user={MAIL}", "İ"]
    tokens += [f"password: {HIDDEN}", "token=", ":", "-", ",", " ", "\t", "x", "\n"]
    for value in (IP, MAC, MAIL) * 3:
        placeholder = await redaction.asanitize(value)
        text = value + "".join(rng.choices([*tokens, placeholder], k=60))
        caplog.clear()
        result = await _search(redaction, text, placeholder, search_type, fmt)
        assert set(_found(result.data)) <= set(text.split("\n"))
        whole = json.dumps(result.data, ensure_ascii=False)
        texts = {"matched_lines", "results"}
        ours = {k: v for k, v in result.data.items() if k not in texts}
        aside = json.dumps([ours, requests, caplog.text]).lower()
        assert value.lower() not in aside
        assert not re.search("[\U00010600-\U0001077f]", whole + caplog.text)


async def test_the_copy_is_never_longer_and_keeps_its_lines():
    """So the regex worker's limits, and the line numbers, hold for it."""
    redaction = _redaction()
    for value in (IP, MAC, MAIL):
        placeholder = await redaction.asanitize(value)
        text = f"İ {value}\n{placeholder} {value}\r\n{value}"
        copy, _, names, _ = await redaction.sought_in(text, placeholder)
        assert list(names.values()) == [placeholder]
        assert value not in copy and placeholder not in copy
        assert len(copy) <= len(text) and copy.count("\n") == text.count("\n")
