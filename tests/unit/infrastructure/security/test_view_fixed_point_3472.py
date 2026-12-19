"""#3472, #3474: a view reading's definition (``_viewed``,
``case-scoped-pii-redaction.md`` §"The key as a sibling field's value"). The
text reads as its views read it, each view span mapped back whole, to a fixed
point over the joined result: read on the text, then on the text the joined
result masks, while that adds, at most ``_VIEW_READINGS`` times. A span that
runs past a view's read by one closing quote and closing punctuation only
ends with it (``_released``), so a bare run through a value's closing quote
does not carry the view's read on.

Idempotence and gated = ungated hold at depths 0 to 2. Equality with the
direct spelling holds at depth 0, and at depth 1 for the JSON rows; the other
escaped depths read differently from their direct spelling, a #3471 limit
(views at decoded levels), pinned here as it stands."""

from __future__ import annotations

import dataclasses
import re
from typing import List, NamedTuple, Set

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import _esc
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

SETS = pytest.mark.parametrize(
    "patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS], ids=["secret", "sanitizer"]
)
DEPTHS = pytest.mark.parametrize("depth", [0, 1, 2])
_UNGATED = {
    id(patterns): tuple(
        dataclasses.replace(p, triggers=(), scope="text", hint=None) for p in patterns
    )
    for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS)
}


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: A real-shaped JWT: three base64url parts.
_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)

#: The rows with a direct spelling: each pair rewritten ``<K>: <V>`` by the
#: substitutions given, the reads compared through the same substitutions.
DIRECT = {
    # #3472: main's bare run through the closing quote, joined with the
    # view's read of the value, read `"user=a password=x9"}, {"name":`.
    "over-read": (
        '[{"name": "DB_PASSWORD", "value": "user=a password=x9"},'
        ' {"name": "LOG_LEVEL", "value": "debug"}]',
        [('"name": "DB_PASSWORD", "value": ', '"DB_PASSWORD": ')],
    ),
    # #3472: one masked read by main's spans alone; a second pass read on.
    "glued": (
        '[{"name": "PASSWORD_LENGTH", "value": "postgres://u:pw@h/d mysql -pS3cret"},'
        'E(name="LOG_LEVEL", value="postgres://u:pw@h/d x"),{"name": "web", "value": null}]',
        [
            ('"name": "PASSWORD_LENGTH", "value": ', '"PASSWORD_LENGTH": '),
            ('name="LOG_LEVEL", value=', "LOG_LEVEL="),
        ],
    ),
    # Out of scope: main's bare run past the closing quote into a non-closer.
    "xml": (
        '<p name="DB_PASSWORD" value="user=a password=x9"/><q name="LOG_LEVEL" value="debug"/>',
        [('name="DB_PASSWORD" value=', "DB_PASSWORD=")],
    ),
    # Named extent (critique point 5): main covered ` hunter2)` past the
    # inner quote only because its masked read used main's spans alone.
    "inner-quote": (
        "{'name': 'API_KEY', 'value': 'mysql -pq'z' hunter2)'}",
        [("'name': 'API_KEY', 'value': ", "'API_KEY': ")],
    ),
}
#: Where the read equals the direct spelling's; elsewhere it is #3471's.
EQUAL_TO_DIRECT = {
    0: {"over-read", "glued", "xml", "inner-quote"},
    1: {"over-read", "glued", "inner-quote"},
    2: {"inner-quote"},
}


def _direct(text: str, subs: list, depth: int) -> str:
    for old, new in subs:
        text = text.replace(_esc(old, depth), _esc(new, depth))
    return text


@SETS
@DEPTHS
@pytest.mark.parametrize("row", sorted(DIRECT))
def test_a_row_reads_as_its_direct_spelling_where_its_depth_allows(
    row, depth, patterns
):
    text, subs = DIRECT[row]
    escaped = _esc(text, depth)
    read = [_direct(span, subs, depth) for span in _read(escaped, patterns)]
    direct = _read(_direct(escaped, subs, depth), patterns)
    assert (read == direct) == (row in EQUAL_TO_DIRECT[depth])


@SETS
def test_the_issue_rows_read_their_values(patterns):
    """Each captured on this change. On main a3de280ee the over-read row read
    `"user=a password=x9"}, {"name":`, the glued row was not idempotent, and
    the inner-quote row read `'mysql -pq'z' hunter2)`: its ` hunter2)` is
    now in clear, as its direct spelling leaves it (a named extent)."""
    assert _read(DIRECT["over-read"][0], patterns) == ["user=a password=x9"]
    assert _read(DIRECT["glued"][0], patterns) == [
        '"postgres://u:pw@h/d mysql -pS3cret"},E(name="LOG_LEVEL", value="'
        "postgres://u:pw@h/d"
    ]
    assert _read(DIRECT["inner-quote"][0], patterns) == ["'mysql -pq'z'"]


@SETS
def test_the_xml_row_is_mains_bare_run(patterns, monkeypatch):
    """Out of scope: the bare run past the value's closing quote into `/><q`
    is main's extent, which the views leave as it is (main a3de280ee read on
    to `<q name="LOG_LEVEL"`)."""
    text = DIRECT["xml"][0]
    assert _read(text, patterns) == ['"user=a password=x9"/><q']
    monkeypatch.setattr(secret_patterns, "_pair_regions", lambda *_: [])
    assert _read(text, patterns)[-1].endswith('x9"/><q')


_DEEP_JSON = (
    '- name: {k}\n  value: |\n    {{"name": "API_KEY", "value": |\n'
    "      secret-deep-1\n      secret-deep-2\n"
)
_ESCAPED = (
    '- name: {k}\n  value: |\n    log: "{{\\"env\\": [{{\\"name\\": \\"API_KEY\\",'
    ' \\"value\\": \\"10.0.0.5,\\"}}]}}"'
)
#: #3474: the same reading under either enclosing name, and ungated. On main
#: a3de280ee the deep row read nothing under `LOG_LEVEL`.
ENCLOSED = [_DEEP_JSON, _ESCAPED]

#: The evidence row of #3472 (comment 7854166977), `<J>` a JWT.
EVIDENCE = (
    '- name: DB_PASSWORD\n  value: mysql"<x.sql [mysql, "-p<J>"]")" command:'
    " 'mysql -p3306 '-p$(cat /x)S3', <J>mysqldump -p3306 -u root '-px'\")"
).replace("<J>", _JWT)

#: A YAML single-quoted value's `''` is one quote, not its end (the review of
#: f94e83eb4): the view reads the value whole. On f94e83eb4 the env and repr
#: rows left ` cret` and ` cd` in clear, which main a3de280ee covered; main
#: read the first four as `'user=a password=ab'')'},` and the like.
DOUBLED_QUOTES = [
    (
        "{name: DB_PASSWORD, value: 'user=a password=ab'')'}, {name: X, value: 1}",
        "user=a password=ab'')",
    ),
    (
        "{name: DB_PASSWORD, value: 'user=a password=ab'''}, {name: X, value: 1}",
        "user=a password=ab''",
    ),
    (
        "{name: DB_PASSWORD, value: 'user=a password=ab'']'}, {name: X, value: 1}",
        "user=a password=ab'']",
    ),
    (
        "{name: DB_PASSWORD, value: 'postgres://u:pw@h/d?password=ab'')'}",
        "postgres://u:pw@h/d?password=ab'')",
    ),
    (
        "env:\n- name: DB_PASSWORD\n  value: 'mysql -u root -p''S3 cret'' db'\n",
        "mysql -u root -p''S3 cret'' db",
    ),
    ("[{'name': 'API_KEY', 'value': 'token=''ab cd'''}]", "token=''ab cd''"),
    ("- name: DB_PASSWORD\n  value: 'it''s a secret-sq'\n", "it''s a secret-sq"),
    ("'--password ''p w'''", "''p"),  # no pair: as main reads it
]

#: A pair-and-list line that takes all three readings.
THREE_READINGS = (
    "({name: API_KEY, value: 'password=k.e.y. user=a password=(x)'},"
    '{"MYSQL_PWD": "mysql -pq\'z\' user=a password=z}}"},'
    'f(name="DB_PASSWORD" value="Bearer hunter2)")"})'
)

EVERY = (
    [text for text, _ in DIRECT.values()]
    + [
        template.format(k=k)
        for template in ENCLOSED
        for k in ("LOG_LEVEL", "TOKEN_TTL")
    ]
    + [EVIDENCE, THREE_READINGS]
    + [text for text, _ in DOUBLED_QUOTES]
)


@SETS
@DEPTHS
@pytest.mark.parametrize("text", EVERY)
def test_each_row_is_redacted_once_and_read_gated_as_ungated(
    text, depth, patterns, monkeypatch
):
    escaped = _esc(text, depth)
    assert failing_shapes(escaped, patterns, redact_spans) == []
    gated = find_redaction_spans(escaped, patterns)
    monkeypatch.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
    assert find_redaction_spans(escaped, _UNGATED[id(patterns)]) == gated


@SETS
@DEPTHS
@pytest.mark.parametrize("template", ENCLOSED)
def test_an_enclosing_name_changes_no_read_3474(template, depth, patterns):
    reads = {
        k: _read(_esc(template.format(k=k), depth), patterns)
        for k in ("LOG_LEVEL", "TOKEN_TTL")
    }
    assert reads["LOG_LEVEL"] == reads["TOKEN_TTL"]


@SETS
def test_the_deep_row_reads_both_lines_under_either_name_3474(patterns):
    for k in ("LOG_LEVEL", "TOKEN_TTL"):
        assert _read(_DEEP_JSON.format(k=k), patterns) == [
            "secret-deep-1\n      secret-deep-2"
        ]


@SETS
@pytest.mark.parametrize("text, read", DOUBLED_QUOTES)
def test_a_doubled_quote_is_one_quote_in_the_value(text, read, patterns):
    assert _read(text, patterns) == [read]


#: A neighbour's over-read (#3472): main a3de280ee covered
#: `"user=a password=x9" /><p name="LOG_LEVEL"`, the `LOG_LEVEL` pair's own
#: text, no secret; the views now leave it clear.
NEIGHBOUR = (
    '<p name="DB_PASSWORD" value="user=a password=x9" />'
    '<p name="LOG_LEVEL" value="info" />'
)


@SETS
def test_a_neighbours_over_read_is_left_clear(patterns):
    assert _read(NEIGHBOUR, patterns) == ["user=a password=x9"]


class Viewed(NamedTuple):
    given: Set[int]  # what the reading the views join covers
    result: Set[int]
    ends: Set[int]  # where a view read ends


def viewed(text: str, patterns) -> Viewed:
    """``text`` read, with the spans ``_viewed`` is given for it and every
    view read's end ``_released`` sees."""
    given: list = []
    ends: Set[int] = set()
    views, releases = secret_patterns._viewed, secret_patterns._released

    def giving(at, patterns, spans, twice):
        given.extend(spans if at == text else ())
        return views(at, patterns, spans, twice)

    def releasing(at, spans, reads):
        ends.update(read.end for read in reads if at == text)
        return releases(at, spans, reads)

    secret_patterns._viewed, secret_patterns._released = giving, releasing
    try:
        result = find_redaction_spans(text, patterns)
    finally:
        secret_patterns._viewed, secret_patterns._released = views, releases
    return Viewed(covered(given), covered(result), ends)


#: A release (#3472): one closing quote and closing punctuation, spelled
#: here apart from ``_RELEASED`` so a wider release fails.
_RELEASE = re.compile(r"""["']?[,;.)\]}]*""")


def unreleased(text: str, lost: Set[int], ends: Set[int]) -> List[int]:
    """Each position of ``lost`` in no closer run (``_RELEASE``) that starts
    at a view read's end: what no release explains."""
    return sorted(
        i
        for i in lost
        if not any(e <= i and _RELEASE.fullmatch(text, e, i + 1) for e in ends)
    )


@SETS
@DEPTHS
@pytest.mark.parametrize("text", EVERY + [NEIGHBOUR])
def test_the_views_lose_only_a_release(text, depth, patterns):
    """Against the reading the views join, each position left clear lies in
    a closer run from a view read's end (#3472)."""
    escaped = _esc(text, depth)
    read = viewed(escaped, patterns)
    assert unreleased(escaped, read.given - read.result, read.ends) == []


@SETS
@DEPTHS
def test_the_strict_reading_stays_covered_but_a_release(depth, patterns, monkeypatch):
    """The evidence row: the views read over the joined result, so nothing
    the strict reading alone covers is lost but a release's closers."""
    escaped = _esc(EVIDENCE, depth)
    read = viewed(escaped, patterns)
    monkeypatch.setattr(secret_patterns, "_open_sets", lambda _patterns: None)
    strict = covered(find_redaction_spans(escaped, patterns))
    assert strict and unreleased(escaped, strict - read.result, read.ends) == []


# --- the fixed point and its cap ----------------------------------------------


def test_the_three_readings_line_takes_three_readings(monkeypatch):
    rounds, real = [], secret_patterns._pair_reads

    def counted(*args, **kwargs):
        rounds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(secret_patterns, "_pair_reads", counted)
    find_redaction_spans(THREE_READINGS, SECRET_PATTERNS)
    assert len(rounds) == secret_patterns._VIEW_READINGS == 3


@SETS
@pytest.mark.parametrize("cap", [1, 2])
@pytest.mark.parametrize("lines", [1, 3])
def test_a_capped_reading_settles_whole_lines(cap, lines, patterns, monkeypatch):
    """Past the cap the lines still growing are redacted whole: idempotent,
    and never less than the uncapped reading. No fuzzed text has been seen to
    need more than three readings; the cap is pinned by lowering it."""
    text = "\n".join([THREE_READINGS] * lines)
    uncapped = covered(find_redaction_spans(text, patterns))
    monkeypatch.setattr(secret_patterns, "_VIEW_READINGS", cap)
    capped = covered(find_redaction_spans(text, patterns))
    assert capped > uncapped
    assert failing_shapes(text, patterns, redact_spans) == []


# --- the release ----------------------------------------------------------------


def _released(text: str, span: tuple, read: tuple) -> tuple:
    (got,) = secret_patterns._released(
        text, [RedactionSpan(*span, "T")], [RedactionSpan(*read, "T")]
    )
    return got.start, got.end


@pytest.mark.parametrize(
    "tail, released",
    [
        ('"},', True),  # one closing quote, then closers
        ("'),", True),
        ("},", True),
        ("''", False),  # a doubled quote: a value's own escape
        ("')'", False),  # a second quote past the closers
        ('"/><q', False),  # past the closers: main's bare run
        ('"}, {"name":', False),
    ],
)
def test_a_span_past_a_read_by_closers_only_ends_with_it(tail, released):
    text = "a password=x9" + tail
    span, read = (2, len(text)), (0, 13)  # the span starts inside the read
    assert _released(text, span, read) == ((2, 13) if released else span)


def test_a_span_starting_at_a_read_is_not_released():
    text = 'password=x9"},'
    assert _released(text, (0, len(text)), (0, 11)) == (0, len(text))
