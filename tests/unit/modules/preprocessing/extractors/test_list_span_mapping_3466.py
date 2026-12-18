"""#3466: ``_list_spans`` maps each span the argument-list rule finds in a
list's JSON line back to the items it overlaps. A span that starts in one
item's text and ends by its closing quote keeps its offsets in that item;
any other span covers whole every item it overlaps, quotes included, and
none it does not. No index runs through -1, and no pair is reversed or out
of range."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    ARGUMENT_LIST_PATTERNS,
    RedactionSpan,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
    _Grammar,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

# '["mysql", "-pA1", "-pB2"]': mysql at 2-6, its quote 7; ", " 8-9; element
# 1's quotes at 10 and 15 around -pA1; element 2's at 18 and 23; "]" at 24
ITEMS = ["mysql", "-pA1", "-pB2"]
WHOLE = {0: ((0, 5),), 1: ((0, 4),), 2: ((0, 4),)}
# '["mysql", "", "-pB2"]': the empty element's quotes at 10 and 11
EMPTY = ["mysql", "", "-pB2"]
# '["mysql", "-p\\"q", "x"]': element 1's quotes at 10 and 16; x's at 19, 21
ESCAPED = ["mysql", '-p"q', "x"]
# a number is not written: NUMBERS' line is ITEMS'; LEADING's '["mysql", "-pA1"]'
NUMBERS = ["mysql", 3306, "-pA1", "-pB2"]
LEADING = [3306, "mysql", "-pA1"]

ROWS = [
    ("whole line", ITEMS, (0, 25), WHOLE),
    ("element 1's quote to the bracket", ITEMS, (10, 24), {1: ((0, 4),), 2: ((0, 4),)}),
    ("from element 0's text to the bracket", ITEMS, (4, 24), WHOLE),
    ("element 1's opening quote", ITEMS, (10, 11), {1: ((0, 4),)}),
    ("element 1's opening quote and a char", ITEMS, (10, 12), {1: ((0, 4),)}),
    ("inside element 1", ITEMS, (12, 14), {1: ((1, 3),)}),
    ("to element 1's text end", ITEMS, (13, 15), {1: ((2, 4),)}),
    ("onto element 1's closing quote", ITEMS, (13, 16), {1: ((2, 4),)}),
    ("element 1's closing quote", ITEMS, (15, 16), {1: ((4, 4),)}),
    ("from inside element 1 past its quote", ITEMS, (13, 17), {1: ((0, 4),)}),
    (
        "from element 1's closing quote on",
        ITEMS,
        (15, 24),
        {1: ((0, 4),), 2: ((0, 4),)},
    ),
    ("a separator", ITEMS, (16, 18), {}),
    ("a zero-width separator", ITEMS, (16, 16), {}),
    ("a zero-width space", ITEMS, (17, 17), {}),
    ("the opening bracket", ITEMS, (0, 1), {}),
    ("the closing bracket", ITEMS, (24, 25), {}),
    ("an empty element's quotes", EMPTY, (10, 12), {1: ((0, 0),)}),
    (
        "a whole line with an empty element",
        EMPTY,
        (0, 21),
        {0: ((0, 5),), 1: ((0, 0),), 2: ((0, 4),)},
    ),
    ("inside an escaped element", ESCAPED, (13, 15), {1: ((0, 4),)}),
    ("out of an escaped element", ESCAPED, (13, 20), {1: ((0, 4),), 2: ((0, 1),)}),
    (
        "a whole line with a number",
        NUMBERS,
        (0, 25),
        {0: ((0, 5),), 2: ((0, 4),), 3: ((0, 4),)},
    ),
    (
        "a number, then a quote to the bracket",
        NUMBERS,
        (10, 24),
        {2: ((0, 4),), 3: ((0, 4),)},
    ),
    ("a leading number", LEADING, (10, 16), {2: ((0, 4),)}),
]


def _forced(monkeypatch, items: list, span: tuple) -> dict:
    """``_list_spans`` on a real grammar whose list read returns ``span``;
    every pair it returns is within its item and not reversed."""
    grammar = _Grammar()
    forced = [RedactionSpan(*span, "SECRET")]
    monkeypatch.setattr(grammar, "read", lambda line, patterns: forced)
    found = StructuredConfigExtractor()._list_spans(items, grammar, {})
    for i, pairs in found.items():
        assert all(0 <= start <= end <= len(items[i]) for start, end in pairs)
    return found


@pytest.mark.parametrize(
    ("items", "span", "expected"),
    [row[1:] for row in ROWS],
    ids=[row[0] for row in ROWS],
)
def test_a_forced_span_maps_to_the_items_it_overlaps(
    monkeypatch, items, span, expected
):
    assert _forced(monkeypatch, items, span) == expected


def test_a_whole_line_span_masks_every_password_through_extract(monkeypatch):
    """The issue's fail-closed span through the extractor: neither -p value
    prints (main printed both, its span mapped to item 2 at negative
    offsets)."""
    real = _Grammar.read

    def read(self, text, patterns):
        if patterns is ARGUMENT_LIST_PATTERNS:
            return [RedactionSpan(0, len(text), "SECRET")]
        return real(self, text, patterns)

    monkeypatch.setattr(_Grammar, "read", read)
    out = StructuredConfigExtractor().extract('cmd: ["mysql", "-pA1", "-pB2"]\n')
    assert "A1" not in out.file_extract and "B2" not in out.file_extract


@pytest.mark.parametrize(
    ("content", "printed"),
    [  # main's output: the rule's span ends on an element's closing quote
        (
            'args: ["sh", "mariadb,-pA1secret"]\n',
            "args:\n  - sh\n  - mariadb,-p[REDACTED]",
        ),
        (
            'args: ["x", "mysql, -pS3cret", "-h", "db.internal"]\n',
            "args:\n  - x\n  - mysql, -p[REDACTED]\n  - -h\n  - db.internal",
        ),
        ('args: ["mariadb,-p", "x"]\n', "args:\n  - mariadb,-p[REDACTED]\n  - x"),
    ],
)
def test_a_span_ending_on_a_closing_quote_keeps_its_offsets(content, printed):
    assert StructuredConfigExtractor().extract(content).file_extract == printed
