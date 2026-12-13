"""#3355 step B2: the open list reader (``_OPEN_LIST`` in
``secret_patterns.py``) reads a mark as no bracket of the list, in a value, at
its end and in an element. Main's strict reader stops its walk at a mark, and a
later `-p` goes unread. Any other bracket outside a quoted element is the
list's own, so a match of the open list reader ends where the strict reader's
would. Each row at JSON depths 0-2, in both pattern sets.
"""

from __future__ import annotations

import json
import re

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    _BRACKET_MARK,
    ARGUMENT_LIST_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import fuzz
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


#: Each row and the words that must lie inside a span; empty: nothing read.
_ROWS = {
    **{
        f"[mysql, {element}, -pS3cret]": ["S3cret"]
        for element in (
            "-u[REDACTED]",
            "--password=[REDACTED]",
            "[REDACTED]",
            "-p[REDACTED]",
            "db[REDACTED:ip]",
            "-p$(cat /x)[REDACTED]",
        )
    },
    "[mysql, -pab[REDACTED]cd]": ["ab[REDACTED]cd"],
    "[mysql, -p[REDACTED]S3cret]": ["[REDACTED]S3cret"],
    # Controls: marks alone.
    "[mysql, -p[REDACTED]]": [],
    "[mysql, -p[REDACTED:password], -uroot]": [],
    # Named limits, as on main: a `-p` element the reader does not read ends
    # the walk, whether its judge exempts it or it opens with a quote nothing
    # pairs (a reader that walked past it left a first pass's output a second
    # pass reads further, #3412's sixth ruling); a brace ends an element.
    **{
        f"[mysql, {element}, -pS3cret]": []
        for element in (
            "-p$(cat /x)",
            "-p$(x, y)",
            "-p$(cat '/run/secrets/pw')",
            "-p3306",
            "-ptrue",
            "'-pfoo",
            "-p${PW}",
            "-p{{ .Values.pw }}",
        )
    },
    '["mysql", "-p3306", "-pS3cret"]': [],
    "['mysql', '-p$(cat /x)', '-pS3cret']": [],
    "[mysql, -p$(cat /x), -p3306, -uroot, -pS3cret, -pOther]": [],
    '[mysql, "-pfoo], -pretty much': [],
    # A bracket that is not a mark's ends the walk, as on main, and a second
    # list on the line is a list of its own.
    "[mysql, [a], -pS3cret]": [],
    "[mysql, [a, b], -pS3cret]": [],
    "[mysql, -e, select a[1,2], -pS3cret]": [],
    "[mysql, -e, select a[1] from t, -pS3cret]": [],
    "[mysql, a[b[c]], -pS3cret]": [],
    "[mysql, -ptrue] [x, -pS3cret]": [],
    "[mysql, -e, x] and [y, -pS3cret]": [],
    # So an unclosed `[` takes neither the list's `]` nor another string's text,
    # and no reference or bracket carries a walk past it (#3412's reviews).
    '{"a": "[mysql, x[", "b": "], -pS3cret"}': [],
    "{'a': '[mysql, x[', 'b': '], -pS3cret'}": [],
    "[mysql, a[1, b] then later, -proxy on": [],
    "args=[mysql, x[0, y]  # see note, -prefix stuff": [],
    "I ran [mysql, x[0, y], and it failed, -pretty much": [],
    "f([mysql, x[0, y], check=True, -preserve)": [],
    "cmd=[mysql, x[0, y], user=bob, -pid=42": [],
    "[mysql, x[0] then later, -proxy on": [],
    "[mysql, a[1 b] then later, -proxy on": [],
    "`[mysql, x[0` and `y], -pS3cret`": [],
    "{'a':'[mysql, -p$(x','b':'y), -pS3cret'}": [],
    '{"x":"[mysql, -p{{a\\",\\"b}}, -pS3cret"}': [],
    "[mysql, -p{{x]}}, -pS3cret]": [],
    "[mysql, -p$(X]), -pS3cret]": [],
    "[mysql, -p$(X],y), -pS3cret": [],
    "[mysql, -p${{X,y}}, -pS3cret]": [],
    '["mysql", "-p{{x"]}}", "-pS3cret"]': [],
    "[mysql, -p[::1]:3306, -pS3cret]": [],
    "[mysql, -poptional[str], -pS3cret]": [],
}
_CASES = [(row, n, d) for row in _ROWS for n in _SETS for d in range(3)]


@pytest.mark.parametrize("row,name,depth", _CASES)
def test_the_open_list_reader_reads_past_what_the_strict_one_stops_at(row, name, depth):
    text, patterns = _escaped(row, depth), _SETS[name]
    read = [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]
    want = [_escaped(word, depth) for word in _ROWS[row]]
    assert all(any(word in span for span in read) for word in want), read
    assert want or read == []
    assert failing_shapes(text, patterns, redact_spans) == []


@pytest.mark.parametrize(
    "text,read",
    [
        ("[mysql, -p3306 x, -pS3cret]", ["3306 x", "S3cret"]),
        ("[mysql, -p3306, mysql, -pS3cret]", ["S3cret"]),
        ("[mysql, --password=hunter2, -pS3cret]", ["hunter2,", "S3cret"]),
        # Raw only: escaped, `\"-pfoo` opens no unpaired quote, on main too.
        ('[mysql, "-pfoo, -pS3cret]', []),
    ],
)
def test_what_the_strict_reader_reads_stays(text, read):
    spans = find_redaction_spans(text, SECRET_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == read


def test_a_nested_list_is_its_own_list():
    """Named limit: the inner list reads its own `-p`, and the outer walk
    stops at the inner list's bracket."""
    text = "[mysql, [mysql, -uroot, -pA], -pB]"
    spans = find_redaction_spans(text, SECRET_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == ["A"]


@pytest.mark.parametrize(
    "text,twin",
    [
        # And an element holding a mark as one without, an escaped quote after it too.
        (
            r"{\"a\": \"[mysql, -u[REDACTED]\", \"b\": \"z, -pS3cret\"}",
            r"{\"a\": \"[mysql, -uroot\", \"b\": \"z, -pS3cret\"}",
        ),
    ],
)
def test_a_mark_reads_as_an_element_without_one(text, twin):
    for patterns in _SETS.values():
        read = [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]
        main = [twin[s.start : s.end] for s in find_redaction_spans(twin, patterns)]
        assert read == main != []


@pytest.mark.parametrize(
    "text",
    [
        "['mysql' , \"-pfoo , -pX, -p[REDACTED]]] S3cretPass",
        'mysql , "-pfoo , -pX, -p[REDACTED]]] S3cretPass',
    ],
)
@pytest.mark.parametrize("depth", range(3))
def test_a_mark_ends_no_value_its_placeholder_does_not(text, depth):
    """Step B's oracle class (#3412's fourth review): main covered `]]
    S3cretPass` only by cutting the mark at its bracket; the open reader
    covers at least what the text with the mark respelled as its placeholder
    is covered at (escaped, a round still reads the tail, as on main)."""
    text = _escaped(text, depth)
    twin = text.replace("[REDACTED]", "<REDACTED>")
    for patterns in _SETS.values():
        spans = find_redaction_spans(text, patterns)
        assert covered(spans) >= covered(find_redaction_spans(twin, patterns))
        if depth == 0:
            assert [text[s.start : s.end] for s in spans] == ["foo", "X, -p[REDACTED]"]


@pytest.mark.parametrize("depth", range(3))
def test_a_value_after_an_unread_element_is_read_as_on_main(depth):
    """#3412's sixth ruling: a reader that walked past `"-p3306"` read
    `S3cret""` inside main's span, the join was not settled again, and a
    second pass read the mark and ` x` after it."""
    text = _escaped('mysql ,-pfoo", "-p3306",\t-pS3cret""] x', depth)
    for patterns in _SETS.values():
        read = [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]
        assert depth or read == ['foo"', 'S3cret""]']
        assert failing_shapes(text, patterns, redact_spans) == []


def test_a_mark_reads_as_its_placeholder_in_the_list_rule():
    """The list rule alone covers a text holding a mark where it covers the
    same text with each mark respelled as a placeholder of its length."""
    mark = re.compile(_BRACKET_MARK)

    def respelled(text: str) -> str:
        return mark.sub(lambda m: f"<{m.group(0)[1:-1].replace(':', '_')}>", text)

    texts = [t for t in fuzz(1, 1200)["marked"] if mark.search(t)]
    differ = [
        t
        for t in texts
        if covered(find_redaction_spans(t, ARGUMENT_LIST_PATTERNS))
        != covered(find_redaction_spans(respelled(t), ARGUMENT_LIST_PATTERNS))
    ]
    assert len(texts) > 500 and differ == [], differ[:3]
