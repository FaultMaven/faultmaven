"""#3731: the analyzer finds in JSON text what it finds in the text itself.

A tool's result is redacted as JSON, where a tab is a backslash and a letter. The
analyzer is sent a copy with line breaks there; what is registered and returned is
the text. The context, the sanitizer and the tool loop's formatting are the real ones;
the analyzer is its published patterns.
"""

from __future__ import annotations

import json
import random
import re
from types import SimpleNamespace

import pytest

from faultmaven.models.interfaces import ToolResult
from tests.unit.modules.agent.tools.test_search_finds_a_hidden_address_3710 import (
    _redaction,
    _relayed,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_LOCAL = r"!#$%&'*+\-/=?^_`{|}~\w"
#: The analyzer's patterns (``presidio_analyzer`` 2.2), without their checksums.
PATTERNS = {
    "CREDIT_CARD": r"\b(?!1\d{12}(?!\d))((4\d{3})|(5[0-5]\d{2})|(6\d{3})|(1\d{3})"
    r"|(3\d{3}))[- ]?(\d{3,4})[- ]?(\d{3,4})[- ]?(\d{3,5})\b",
    "EMAIL_ADDRESS": rf"\b(([{_LOCAL}])|([{_LOCAL}][{_LOCAL}.]*[{_LOCAL}]))"
    r"@\w+(?:-+\w+)*(?:\.\w+(?:-+\w+)*)+\b",
    "IBAN_CODE": r"(?<![A-Z0-9])([A-Z]{2}[0-9]{2}(?:[ -]?[A-Z0-9]{4}){2,6})"
    r"((?:[ -]?[A-Z0-9]{4})?)((?:[ -]?[A-Z0-9]{1,3})?)(?![A-Z0-9])",
}
#: A published test number, an address of a reserved domain, a published example.
CARD, MAIL, IBAN = "4111111111111111", "ann.lee@shop.example", "DE89370400440532013000"
BEFORE = {"tab": "\t", "line": "\n", "crlf": "\r\n", "arrow": "→", "nbsp": "\u00a0"}


class _Analyzer:
    """Answers by ``PATTERNS``, and keeps each text it was sent."""

    def __init__(self):
        self.sent = []

    def post(self, _url, json, timeout):
        self.sent.append(json["text"])
        spans = [
            {"start": m.start(), "end": m.end(), "entity_type": kind}
            for kind, pattern in PATTERNS.items()
            for m in re.finditer(pattern, json["text"])
        ]
        return SimpleNamespace(status_code=200, json=lambda: spans)


def _context():
    """The case's context, and the analyzer it calls."""
    redaction = _redaction()
    redaction.sanitizer.session = analyzer = _Analyzer()
    return redaction, analyzer


def _sent(text: str) -> str:
    redaction, analyzer = _context()
    redaction.sanitize(text)
    return analyzer.sent[-1]


@pytest.mark.parametrize("tool", ["search_file", "deep_analysis"])
@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize("value", [CARD, MAIL, IBAN])
async def test_a_tools_result_hides_what_the_prompt_hides(value, before, tool):
    redaction, _ = _context()
    line = f"paid{before}{value}{before}ok"
    shown = await redaction.asanitize(line)
    placeholder = shown.removeprefix(f"paid{before}").removesuffix(f"{before}ok")
    assert redaction.reverse(placeholder) == value, "premise: the prompt hides it alone"

    found = {"label": "app.log", "results_count": 1, "results": [{"excerpt": line}]}
    result = ToolResult(success=True, data=found)
    relayed = await _relayed(result, tool, redaction)

    hidden = {**found, "results": [{"excerpt": f"paid{before}{placeholder}{before}ok"}]}
    assert relayed.endswith(json.dumps(hidden))
    assert redaction.reverse(relayed).endswith(json.dumps(found))


async def test_a_json_log_line_in_the_prompt_is_read_as_json():
    redaction, _ = _context()
    log = 'start\n{"msg": "paid\\t%s"}\nend'
    shown = await redaction.asanitize(log % CARD)
    assert shown == log % await redaction.asanitize(CARD)
    assert CARD not in shown and redaction.reverse(shown) == log % CARD


@pytest.mark.parametrize("name", ["rita", "tom", "nina", "bob", "fay", "una"])
async def test_a_path_keeps_no_letter_of_the_name_after_it(name):
    """``\\r`` in ``CORP\\rita`` is no escape, in the text or in its JSON."""
    redaction, _ = _context()
    path = f"CORP\\{name}@shop.example"
    shown = await redaction.asanitize(path)
    assert re.fullmatch(r"CORP\\<EMAIL_ADDRESS_\w+>", shown)
    in_json = await redaction.asanitize(json.dumps({"user": path}))
    assert in_json == json.dumps({"user": shown})


@pytest.mark.parametrize(
    "text",
    [
        r"plain \t4111 \u2192 C:\new",
        '{\n  "a": "x\\ty"\n}',
        '{"a": "x',
        '{"a": "x\\',
        '{"a": "x\\u',
        '{"a": "x\\u21',
        '{"a": "\\"\\\\\\/"}',
    ],
)
def test_a_text_with_no_such_escape_is_sent_as_it_is(text):
    assert _sent(text) == text


def test_json_ends_with_its_line():
    assert _sent('\\t {"a": "x\\ty"}\n\\t') == '\\t {"a": "x\n\ny"}\n\\t'


def test_the_copy_keeps_every_character_at_its_offset():
    """Each character of a string, as JSON writes it: itself, or line breaks."""

    def read(char: str) -> str:
        written = json.dumps(char)[1:-1]
        keeps = char in '"\\' or char.isalnum() or len(written) == 1
        return written if keeps else "\n" * len(written)

    rng = random.Random(3731)
    for _ in range(300):
        text = "".join(rng.choices('\\\\"/tnru04a{ \t\n\r\b\f\0→\u00a0é😀', k=40))
        assert (
            _sent(json.dumps({"c": text})) == f'{{"c": "{"".join(map(read, text))}"}}'
        )
        cut = '{"' + text
        assert len(_sent(cut)) == len(cut)
