"""#3486: a client the list reader can start at, inside a value a chain of
the list reader (or its open twin) read, starts its own attempt, and what
that attempt reads past the value is added (``_hidden_links``). The drivers
resumed at a chain's end, so that client never started one, and a later
`-p` password of its list was left in clear. The scan's own matches and
resume points are main's: with the memo off (``_list_memo`` returns None)
the drivers are main's, so main's reading is that one."""

from __future__ import annotations

import dataclasses

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    ARGUMENT_LIST_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import _esc
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

SETS = pytest.mark.parametrize(
    "patterns",
    [SECRET_PATTERNS, SANITIZER_PATTERNS, ARGUMENT_LIST_PATTERNS],
    ids=["secret", "sanitizer", "argument-list"],
)
DEPTHS = pytest.mark.parametrize("depth", [0, 1, 2])


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


def _mains(monkeypatch) -> None:
    """The drivers as on main: no hidden attempt."""
    monkeypatch.setattr(secret_patterns, "_list_memo", lambda _pattern: None)


_UQ = '"-pS3cret\'] "x"'
#: (i) The issue's loss rows: main read the first value only, and left
#: `S3cret` in clear. Each is (text, main's values, the values now).
LOSS = [
    (
        '["mysql", "-u", \'-pab, "mysqldump",\'-pS3cret\']',
        ['ab, "mysqldump",'],
        ['ab, "mysqldump",', "S3cret"],
    ),
    (
        "[mysql, '-u', \"-pA9', mysql, " + _UQ,
        ["A9', mysql, "],
        ["A9', mysql, ", "S3cret'] "],
    ),
]
#: With `-p3306` first the outer attempt reads nothing (the judge exempts the
#: port, #3480), and the client inside the value reads `S3cret`, as on main.
PORT_FIRST = [
    ('["mysql", "-p3306", \'-pab, "mysqldump",\'-pS3cret\']', ["S3cret"]),
    ("[mysql, '-p3306', \"-pA9', mysql, " + _UQ, ["S3cret'] "]),
]
#: (ii) Nothing main reads is lost: main's own value is read whole, inside
#: the hidden client's (each covered on main by the second value).
NO_LOSS = [
    (
        '["mysql", \'-pab, "mysqldump",\'-pIn3, mysql, "-pS3 \' cret9"]',
        ['ab, "mysqldump",', "S3 ' cret9"],
        ['ab, "mysqldump",', "In3, mysql, \"-pS3 ' cret9"],
    ),
    (
        '["mysql", \'-pab, "mysqldump",\'-pIn3, mysql, "-pS3cret9\', x"]',
        ['ab, "mysqldump",', "S3cret9', x"],
        ['ab, "mysqldump",', "In3, mysql, \"-pS3cret9', x"],
    ),
    (
        '["mysql", \'-pab, "mysqldump",\'-pIn3, mysql, "-pS3, mysql, [x \' cret9"]',
        ['ab, "mysqldump",', "S3, mysql, [x ' cret9"],
        ['ab, "mysqldump",', "In3, mysql, \"-pS3, mysql, [x ' cret9"],
    ),
    (
        '["mysql", "-u", \'-pab, "mysqldump",\'-pIn3, mysql, x, mysqldump y\''
        ' z, "-pS3cret"]',
        ['ab, "mysqldump",', "S3cret"],
        ['ab, "mysqldump",', "In3, mysql, x, mysqldump y", "S3cret"],
    ),
    (
        '["mysql", "-u", \'-pab, "mysqldump",\'-pIn3, mysql, x, mysqldump\''
        ' z, "-pS3cret"]',
        ['ab, "mysqldump",', "S3cret"],
        ['ab, "mysqldump",', "In3, mysql, x, mysqldump", "S3cret"],
    ),
]
#: (iii) Every client the reader can start at starts an attempt, not only
#: the last one named; a hidden link is kept when it ends after the value
#: holding its client, wherever it starts.
COMPLETE = [
    ('["mysql", \'-pab, "mysqldump", "x mysql y",\'-pS3cret\']', "S3cret"),
    ('["mysql", \'-pab, "mysqldump", "mysql x",\'-pS3cret\']', "S3cret"),
    ('["mysql", \'-pab, "mysqldump", mysql -u root,\'-pS3cret\']', "S3cret"),
    ("[mysql, '-u', \"-pA9', mysql, mysql x', " + _UQ, "S3cret'] "),
    ('["mysql", \'-pab, "mysqldump", "-pIn mysql, [x",\'-pS3cret\']', "S3cret"),
    ('["mysql", \'-pab, "mysqldump",\' , "a\', -pS3cret, b", "-pTwo"]', "S3cret"),
    (
        '["mysql", \'-pab, "mysqldump", "-pS3\', cret9"]',
        'ab, "mysqldump", "-pS3\', cret9',
    ),
    # Only the open twin reads this list.
    ("[mysql, -u, '-pab, mysqldump, x' z, \"y, -pTwo9]", "Two9"),
]
#: A hidden attempt does not read past its line: no list link holds a line
#: break, so this pins behaviour, not a bound in the code.
NEXT_LINE = '["mysql", "-u", \'-pab, "mysqldump",\'-pS3cret\',\n\'-pTwo9\']'
#: (iv) Read as main reads them (captured on main a3de280ee): a short value;
#: a well-formed value holding a client's name; the unpaired-quote limit, its
#: quote paired by a later element's (``case-scoped-pii-redaction.md``).
CONTROLS = [
    ('["mysql", \'-p, "mysqldump",\'-pS3cret\']', [', "mysqldump",', "S3cret"]),
    ('["mysqladmin", "-pfoo mysql, bar"]', ["foo mysql, bar"]),
    ('["mysqladmin", "-pfoo mysql, bar", "-pS3cret"]', ["foo mysql, bar", "S3cret"]),
    ('["mysql", \'-pab, "x",\'-pS3cret\']', ['ab, "x",']),
]
EVERY = [row[0] for row in LOSS + PORT_FIRST + NO_LOSS + COMPLETE + CONTROLS] + [
    NEXT_LINE
]


@SETS
@pytest.mark.parametrize(
    "text,main,values",
    LOSS + NO_LOSS + [(text, values, values) for text, values in PORT_FIRST + CONTROLS],
)
def test_each_row_reads_its_values_and_main_its_own(
    text, main, values, patterns, monkeypatch
):
    assert _read(text, patterns) == values
    _mains(monkeypatch)
    assert _read(text, patterns) == main


@SETS
@pytest.mark.parametrize("text,value", COMPLETE)
def test_every_hidden_client_starts_its_attempt(text, value, patterns, monkeypatch):
    assert value in _read(text, patterns)
    _mains(monkeypatch)
    assert value not in _read(text, patterns)


@SETS
def test_a_hidden_attempt_does_not_read_past_its_line(patterns):
    assert _read(NEXT_LINE, patterns) == ['ab, "mysqldump",', "S3cret"]


@SETS
@DEPTHS
@pytest.mark.parametrize("text", EVERY)
def test_every_character_main_covers_stays_covered(text, depth, patterns, monkeypatch):
    escaped = _esc(text, depth)
    now = covered(find_redaction_spans(escaped, patterns))
    _mains(monkeypatch)
    assert covered(find_redaction_spans(escaped, patterns)) <= now


@SETS
@DEPTHS
@pytest.mark.parametrize("text", EVERY)
def test_each_row_is_redacted_once(text, depth, patterns):
    assert failing_shapes(_esc(text, depth), patterns, redact_spans) == []


@SETS
@DEPTHS
@pytest.mark.parametrize("text", EVERY)
def test_the_ungated_set_reads_each_row_as_the_gated_one(text, depth, patterns):
    escaped = _esc(text, depth)
    ungated = tuple(
        dataclasses.replace(p, triggers=(), scope="text", hint=None) for p in patterns
    )
    assert find_redaction_spans(escaped, ungated) == find_redaction_spans(
        escaped, patterns
    )
