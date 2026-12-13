"""#3355: a MySQL command line has two parses, and both are read.

Main's `-p` readers stay as they are: the strict reading. Where the text
holds a MySQL-family client's name, the set with each strict reader replaced
by its open twin reads it too (``secret_patterns._open_twin``), and that
reading is joined to the strict one (``_joined``), which only appends. So
every character the strict reading covers stays covered, and the values the
open reading finds past an unpaired quote or an exempt `-p` are added.

The rows are the issue's two leaks, ruling 7's three rows and its control,
the skip past an exempt or marked `-p`, the list reader's step over an
unpaired quote, and two rows an earlier in-place cut lost (#3379's review,
findings 1 and 8). Each is read, and reads the same twice, at JSON depths
0-2 in both sets.

The open reading is gated on a client's name in any text the strict
reading read, a masked view's decoding included (``_client_read``), and a
text that may name a client is charged twice in ``read_units`` (#3392's
review)."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import _commands, _continued, _esc
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_UNGATED = tuple(
    dataclasses.replace(p, triggers=(), scope="text", hint=None)
    for p in SANITIZER_PATTERNS
)

#: The issue's two leaks: main reads nothing at depth 0.
_ISSUE = [
    ('mysql -u root "unclosed -pS3cret', ["S3cret"]),
    ("""mysql "-p'no way out' -pOther db""", ["Other"]),
]
#: Ruling 7: a closed value's stray quote; main reads `x` and not the `-p`.
_RULING_7 = [
    ('mysql -e "token: x" " -pS3cret', ["x", "S3cret"]),
    ('mysql "PASSWORD=x" " -phunter2', ["x", "hunter2"]),
    ("mysql -e 'token: x' ' -pS3cret", ["x", "S3cret"]),
    ('mysql -e "x" " -pS3cret', ["S3cret"]),
]
#: A glued `-p` the judge exempts is stepped over, as a mark is on main.
_SKIP = [
    ("mysql -p3306 -pS3cret", ["S3cret"]),
    ("mysql -p[REDACTED] -pS3cret db", ["S3cret"]),
]
#: A list element opening with an unpaired quote is a bare element.
_LIST = [
    ('[mysql, -u, "root, -pS3cret]', ["S3cret"]),
    ("[mysql, -u, 'root, -pS3cret]", ["S3cret"]),
]
#: Main's own reads, which an in-place cut lost: the join keeps them.
_MAINS = [
    ("mysql -pX$(echo 'a)b') -p'Q r'", ["X$(echo", "Q r"]),
    ('mysqldump -u root mysql"<x.sql" -p"Q r" db " -pA', ["Q r", "A"]),
]
_ROWS = _ISSUE + _RULING_7 + _SKIP + _LIST + _MAINS


def _read_in_order(text: str, spans, values: list) -> bool:
    """Whether ``spans`` cover each of ``values``, found in ``text`` in
    order, each after the one before."""
    found, at = covered(spans), 0
    for value in values:
        at = text.index(value, at)
        if not set(range(at, at + len(value))) <= found:
            return False
        at += len(value)
    return True


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, values", _ROWS)
def test_each_rows_password_is_read_the_same_twice(text, values, depth, name):
    escaped, patterns = _esc(text, depth), _SETS[name]
    values = [_esc(v, depth) for v in values]
    assert _read_in_order(escaped, find_redaction_spans(escaped, patterns), values)
    assert failing_shapes(escaped, patterns, redact_spans) == []


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, values", _ROWS)
def test_the_ungated_set_reads_each_row_as_the_gated_one(text, values, depth):
    """A derived set (``dataclasses.replace``) gets its own open twins."""
    escaped = _esc(text, depth)
    assert find_redaction_spans(escaped, _UNGATED) == find_redaction_spans(
        escaped, SANITIZER_PATTERNS
    )


# --- the invariant: the strict reading stays covered ------------------------


def _strict_lost(text: str, patterns, find) -> str:
    """What the strict reading covers and ``find`` leaves in clear."""
    with secret_patterns.decoding_kept():
        strict = covered(secret_patterns._reading(text, patterns))
        return "".join(text[i] for i in sorted(strict - covered(find(text, patterns))))


#: A ``continued`` fuzz text (seed 1-4's): one union of candidates (strict
#: and open readers in one reading) leaves `` \r\n-pno! -p`` in clear at
#: depths 1-2, which the strict reading covers.
_ONE_UNION_LOSES = (
    'mysql -u PASSWORD="q r" "-p "-p \\\nsecret\\": -pno! \\\r\n'
    '-pno! -p"$(cat /x)" <dump.sql'
)
_FAMILIES = {"commands": _commands(1, 250), "continued": _continued(1, 250)}


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("family", sorted(_FAMILIES))
def test_the_result_covers_the_strict_reading(family, name):
    lost = [
        text
        for row in _FAMILIES[family] + [_ONE_UNION_LOSES]
        for text in (row, _esc(row, 1), _esc(row, 2))
        if _strict_lost(text, _SETS[name], find_redaction_spans)
    ]
    assert lost == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [1, 2])
def test_one_union_of_candidates_loses_the_strict_reading(name, depth):
    """The mutation the join exists for: the property row fails it."""

    def one_union(text, patterns):
        return secret_patterns._reading(text, secret_patterns._open_sets(patterns)[1])

    text = _esc(_ONE_UNION_LOSES, depth)
    assert _strict_lost(text, _SETS[name], one_union).endswith("-pno! -p")
    assert _strict_lost(text, _SETS[name], find_redaction_spans) == ""


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, values", _ISSUE)
def test_without_the_join_the_issue_leaks(text, values, name, monkeypatch):
    patterns = _SETS[name]
    assert _read_in_order(text, find_redaction_spans(text, patterns), values)
    monkeypatch.setattr(secret_patterns, "_open_sets", lambda _patterns: None)
    assert find_redaction_spans(text, patterns) == []


# --- the strict readers are main's --------------------------------------------


def _strict_readers(patterns) -> dict:
    """Each strict MySQL reader's sources, digested, by its position."""
    flags = (secret_patterns._MYSQL_NEXT_FLAG, secret_patterns._LIST_NEXT_FLAG)
    return {
        i: hashlib.sha256(
            repr(
                (p.regex.pattern, p.then.pattern, p.triggers, p.scope)
                + (p.entity_type, p.names_a_value)
            ).encode()
        ).hexdigest()[:16]
        for i, p in enumerate(patterns)
        if p.then is not None and p.then.pattern in flags
    }


_COMMAND = "01337a34a57a5895"  # pragma: allowlist secret
_LIST_READER = "d60b8ed38ab99435"  # pragma: allowlist secret
#: Main's strict readers (a46c54fc0): the command reader and the list reader.
_MAINS_READERS = {
    "secret": {39: _COMMAND, 40: _LIST_READER},
    "sanitizer": {39: _COMMAND, 40: _LIST_READER},
    "arguments": {0: _LIST_READER},
}
_ALL_SETS = dict(_SETS, arguments=secret_patterns.ARGUMENT_LIST_PATTERNS)


@pytest.mark.parametrize("name", sorted(_ALL_SETS))
def test_the_strict_readers_are_mains(name):
    """A change to one is a decision: it changes what the join keeps."""
    assert _strict_readers(_ALL_SETS[name]) == _MAINS_READERS[name]


def test_a_strict_reader_edited_by_one_character_is_not_mains():
    patterns = list(SECRET_PATTERNS)
    reader = patterns[40]
    patterns[40] = dataclasses.replace(
        reader, regex=re.compile(reader.regex.pattern.replace(",", ";", 1))
    )
    assert _strict_readers(patterns) != _MAINS_READERS["secret"]


# --- the gate: a client's name in any text the strict reading read ----------

#: A client spelled with a `\u` escape is a client's name only in the
#: decoded literal: here at depth 1, and wrapped once and twice more.
_U_CLIENT = '{"cmd": "\\u006dysql -p3306 -pS3cret \\"q\\""}'
#: A client only a masked view decodes: masking `abc"def` removes the quote
#: that split the line into two literals, and the one literal left holds
#: `mysql`, decoded. No decoding of the raw text holds a client's name.
_MASKED_VIEW_CLIENT = '\\u006dysql -p3306 -pS3cret password=abc"def \\"q\\"'


def _wrapped(text: str, times: int) -> str:
    """``text`` wrapped in a JSON string ``times`` times."""
    for _ in range(times):
        text = json.dumps({"log": text})
    return text


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_u_spelled_client_is_read_at_every_depth(depth, name):
    text = _wrapped(_U_CLIENT, depth - 1)
    assert not re.search("mysql|mariadb", text, re.IGNORECASE)
    assert _read_in_order(text, find_redaction_spans(text, _SETS[name]), ["S3cret"])


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_client_only_a_masked_view_decodes_is_read(name):
    text = _MASKED_VIEW_CLIENT
    assert secret_patterns._decoding(text)[0] == 'def "q"'  # no client's name
    spans = find_redaction_spans(text, _SETS[name])
    assert _read_in_order(text, spans, ["S3cret", 'abc"def'])


#: Client spellings, plain and `\u`-spelled, by templates that hold an
#: escaped quote (so literals are decoded), at depths 0-3.
_SPELLINGS = [
    "mysql",
    "\\u006dysql",
    "my\\u0073ql",
    "\\u006D\\u0079sql",
    "m\\u0061riadb",
    "/usr/bin/\\u006dysql",
    "İ \\u006dysql",
    "\\u006dysql.exe",
    "[\\u006dysql,",
]
_TEMPLATES = [
    '{} -p3306 -pS3cret \\"q\\"',
    '{} -p3306 -pS3cret password=abc"def \\"q\\"',
    '{} -u root "unclosed -pS3cret \\"q\\"',
    '{} -e "token: x" " -pS3cret \\"q\\"',
    '{} -pS3cret token: abcdefghij"klm \\"q\\"',
    '{}, -u, "root, -pS3cret] \\"q\\"',
]
_GATE_SAMPLE = [
    _wrapped(template.format(spelling), depth)
    for spelling, template, depth in itertools.product(_SPELLINGS, _TEMPLATES, range(4))
]


@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_gate_changes_no_result(name, monkeypatch):
    """Each sample text reads as with the gate forced open; on some, the
    open reading adds to the strict one, so the gate is not idle."""
    patterns = _SETS[name]
    gated = {text: find_redaction_spans(text, patterns) for text in _GATE_SAMPLE}
    assert any(secret_patterns._reading(t, patterns) != s for t, s in gated.items())
    monkeypatch.setattr(secret_patterns, "_client_read", lambda _text: True)
    differ = [t for t in _GATE_SAMPLE if find_redaction_spans(t, patterns) != gated[t]]
    assert differ == []


# --- the charge: a text read twice is charged twice ---------------------------


def test_a_text_that_may_name_a_client_is_charged_twice():
    units, per_level = secret_patterns.read_units, secret_patterns._UNITS_PER_LEVEL
    assert units("mysql -pS3cret") == 2 * len("mysql -pS3cret")
    assert units(_U_CLIENT) == 2 * len(_U_CLIENT) * (1 + per_level)
    assert units("password: x") == len("password: x")


def test_every_text_read_twice_is_charged_twice(monkeypatch):
    texts = [row for row, _ in _ROWS] + _GATE_SAMPLE + [_U_CLIENT, "password: x"]
    texts += ['{"a": "x \\"y\\" \\u0041"}', "İ mysql -p3306 -pS"]
    readings: list = []
    real = secret_patterns._reading

    def counted(text, patterns):
        readings.append(text)
        return real(text, patterns)

    monkeypatch.setattr(secret_patterns, "_reading", counted)
    twice = []
    for text in texts:
        readings.clear()
        find_redaction_spans(text, SANITIZER_PATTERNS)
        twice += [text] if len(readings) == 2 else []
    assert _U_CLIENT in twice and _MASKED_VIEW_CLIENT in twice
    assert all(secret_patterns._may_name_a_client(text) for text in twice)
    charged = {text: secret_patterns.read_units(text) for text in twice}
    monkeypatch.setattr(secret_patterns, "_may_name_a_client", lambda _text: False)
    once = {text: 2 * secret_patterns.read_units(text) for text in twice}
    assert charged == once
