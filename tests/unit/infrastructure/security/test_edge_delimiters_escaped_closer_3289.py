"""The grammar bar's edge rule takes an escaped closing quote (#3289).

``grammar_corpus.edge_delimiters`` decides which characters a head may leave
in clear as delimiters, not value. An escaped closer (``\\"``, a JSON ``\\n``
after it) was outside it, so leaving it counted as a lost value character.

Two rules before this one mirrored the opener onto the span's LAST quote and
each review found a value's own quote read as the closer (#3294 F1-F4,
comment 7433123735; #3375's two reviews). This rule takes the FIRST double
quote after the opener, so a value that holds a double quote is never
mirrored. The rows pin each earlier finding; the generated test reads every
span start, including a key's and the separator's, at depths 0-3, asserts
the rule's exact effect, and shows each clause's removal fails it at each
depth."""

import collections
import itertools
import json

import pytest

from faultmaven.infrastructure.security.secret_patterns import RedactionSpan
from tests.unit.infrastructure.security import grammar_corpus
from tests.unit.infrastructure.security.grammar_corpus import edge_delimiters

pytestmark = pytest.mark.unit

_OPENER, _CLOSER = grammar_corpus._opener, grammar_corpus._closer_start
_ESCAPES = grammar_corpus._escapes_before


def _main(text: str, spans) -> set[int]:
    """Main's edge set: the rule without its escaped closers."""
    saved = grammar_corpus._opener
    grammar_corpus._opener = lambda text, span: None
    try:
        return edge_delimiters(text, spans)
    finally:
        grammar_corpus._opener = saved


def _encode(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


def _span(start: int, end: int) -> RedactionSpan:
    return RedactionSpan(start, end, "PASSWORD")


def _chars(text: str, span: RedactionSpan, edges: set[int]) -> str:
    return "".join(text[i] for i in sorted(edges) if span.start <= i < span.end)


def _gained(text: str, span: RedactionSpan) -> set[int]:
    return edge_delimiters(text, [span]) - _main(text, [span])


def _escape_of(text: str, at: int) -> set[int]:
    """The quote at ``at`` and the backslashes directly before it."""
    return set(range(at - _ESCAPES(text, at), at + 1))


# Rows. Each names the clause that must fail it (the mutants below).


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_configmap_values_escaped_closer_and_newline_are_edges(depth):
    text = _encode('password: "hunter2"\n}', depth)
    span = _span(len("password: "), len(text))
    quote = _encode('"', depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == (
        quote + quote + _encode("\n", depth) + "}"
    )


@pytest.mark.parametrize("depth", [2, 3])
def test_an_empty_values_closer_is_mirrored(depth):
    text = _encode('password: ""', depth)
    span = _span(len("password: "), len(text))
    quote = _encode('"', depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == quote + quote


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize(
    "doc, cut",
    [
        # #3375 review 2: a value with two own quotes after a quoted key
        ('"password": a"b"', None),
        ('"password": a"b"\n}', None),
        ('"password": a"b",', None),
        # the same, single-quoted, cut after the second own quote
        ('"password": \'x"y"z\'', 'y"'),
    ],
)
def test_a_span_from_a_quoted_key_excuses_only_the_keys_quote(depth, doc, cut):
    """L1 (M1, the last quote): from a key, the key's quote is the opener and
    its closing quote the closer, so only the key's quotes are gained."""
    text = _encode(doc, depth)
    end = text.index(_encode(cut, depth)) + len(_encode(cut, depth)) if cut else None
    span = _span(0, end or len(text))
    key = text.index(_encode('": ', depth)) + len(_encode('"', depth))
    assert _gained(text, span) <= set(range(0, key))


@pytest.mark.parametrize(
    "doc, depths, cut",
    [
        # #3375 review 2: a doubled quote after the value's own backslash
        ('password,"ab\\""xy"', (1, 2, 3), "xy"),
        # a doubled quote, cut between the pair
        ('password,"ab""xy"', (1, 2), '"xy'),
        # #3294 F1: a value's own ``).`` and control, cut before the closer
        ('password: "ab).\n" x', (1, 2, 3), '" x'),
        # the value's own escaped quote, cut after it
        ('password: "a\\"b"', (1, 2, 3), 'b"'),
        # L6: several quoted strings in one span
        ('password: ["a", "b"]', (1, 2), None),
    ],
)
def test_a_values_own_quote_is_never_its_closer(doc, depths, cut):
    """L6 (M1, M2, M3, "no closer needed"): a value that holds a double
    quote, however written, gains only its opener's escape."""
    for depth in depths:
        text = _encode(doc, depth)
        opener = text.index(_encode('"', depth))
        end = text.index(_encode(cut, depth)) if cut else len(text)
        if cut == '"xy':
            end += len(_encode('"', depth))
        span = _span(opener, end)
        quote = opener + len(_encode('"', depth)) - 1
        assert _gained(text, span) <= _escape_of(text, quote), (depth, text)


def test_a_span_from_the_separator_reads_as_main():
    """L1 (M4, the quote before the span opens it): a span starting at the
    separator after a quoted key does not read the key's closing quote as
    its opener, so the value's control is not excused."""
    text = '\\"password\\": \\"\\n\\"'
    span = _span(text.index(":"), len(text) - 2)
    assert edge_delimiters(text, [span]) == _main(text, [span])


@pytest.mark.parametrize("depth", [1, 2])
def test_a_span_starting_after_its_opener_reads_as_main(depth):
    """L1 (M4): the quote before a span is never its opener."""
    text = _encode('password: "abc"', depth)
    span = _span(len(_encode('password: "', depth)), len(text))
    assert edge_delimiters(text, [span]) == _main(text, [span])


@pytest.mark.parametrize("depth", [1, 2])
def test_a_span_from_a_quoted_key_to_a_closed_value(depth):
    """L1: from the key, a quoted value's closer is not mirrored."""
    text = _encode('"password": "abc"}\n', depth)
    span = _span(0, len(text))
    key = text.index(_encode('": ', depth)) + len(_encode('"', depth))
    assert _gained(text, span) <= set(range(0, key))


@pytest.mark.parametrize("text", ['key=\\\\"hunter2\\\\"', 'key=[\\\\"hunter2\\\\"]'])
def test_an_escape_count_that_is_no_depth_reads_as_main(text):
    """L7 (M6): an E of 2 (``\\\\"``) is no JSON depth; the value's own
    backslashes may stand there."""
    span = _span(len("key="), len(text))
    assert edge_delimiters(text, [span]) == _main(text, [span])


def test_no_edge_lies_outside_its_span():
    """M8: a span starting at the opener's quote character takes none of the
    backslashes before it."""
    text = 'password: \\"ab\\"'
    span = _span(text.index('"'), len(text))
    assert edge_delimiters(text, [span]) <= set(range(span.start, span.end))


@pytest.mark.parametrize(
    "doc, depth",
    [("password: \\'hunter2\\'", 0), ("password: \\\\\\'hunter2\\\\\\']", 0)]
    + [("password: 'hunter2',\n", depth) for depth in (0, 1, 2)]
    + [('password: "hunter2"\\n}', 0)],
)
def test_an_opener_that_proves_no_depth_reads_as_main(doc, depth):
    """L5 (M5, "a single quote opens"): a single quote proves no depth (JSON
    never escapes it), nor does an unescaped double quote; their values,
    and the opener escape of a single quote at three backslashes, read as
    main reads them."""
    text = _encode(doc, depth)
    span = _span(len("password: "), len(text))
    assert edge_delimiters(text, [span]) == _main(text, [span])


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_values_trailing_backslash_is_not_an_edge(depth):
    """#3294 F2: only the closer's E+1 characters, not the value's own
    backslash before them."""
    text = _encode('password: "ab\\\\"', depth)
    span = _span(len("password: "), len(text))
    quote = _encode('"', depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == quote + quote


@pytest.mark.parametrize("depth", [1, 2])
def test_an_opener_after_a_bracket_is_found(depth):
    """#3294 F4 in its own direction: an opener after ``[`` mirrors."""
    text = _encode('password: ["hunter2"]', depth)
    span = _span(len("password: "), len(text))
    quote = _encode('"', depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == (
        "[" + quote + quote + "]"
    )


@pytest.mark.parametrize(
    "text, part",
    [
        ("password: '\\\"a\\\"'", "'\\\"a\\\"'"),  # L2
        ('password: ab\\"', 'ab\\"'),  # L3
    ],
)
def test_the_other_quote_and_an_unquoted_value_read_as_main(text, part):
    span = _span(text.index(part), text.index(part) + len(part))
    assert edge_delimiters(text, [span]) == _main(text, [span])


def test_a_nested_documents_closing_run_is_no_tail():
    """L4: the docker-log row gains only its opener's escape."""
    text = '{"log":"password=\\\\\\"correct horse\\\\\\"\\"}\\n"}'
    part = '\\\\\\"correct horse\\\\\\"\\"}\\n"}'
    span = _span(text.index(part), len(text))
    assert _gained(text, span) == set(range(span.start, span.start + 4))


@pytest.mark.parametrize(
    "text, part, edges",
    [
        ('password: \\"a\\"b\\"', '\\"b\\"', '\\"\\"'),
        ('password: \\"a\\"b\\"c\\"', 'b\\"c', ""),
        ("password: \\\"don't 'x'\\n", "t 'x'\\n", ""),
        ('\\"password\\": \\"\\n', '\\"password\\": \\"\\n', '\\"'),
    ],
)
def test_a_span_starting_inside_its_value_is_outside_the_rule(text, part, edges):
    """The rule reads a span's first quote as its opener; on a span that
    starts inside its value these rows pin what it then does."""
    start = text.index(part)
    span = _span(start, start + len(part))
    assert _chars(text, span, edge_delimiters(text, [span])) == edges


# The generated test.

_VALUE = ["a", "\\", '"', "'", "\n", ",", ":"]
_TAILS = ["", ",", "\n", "\n}", ",x", "\t", "\r\n"]
_KEYS = [
    "password: ",
    '"password": ',
    '{"password": ',
    '"password":',
    "'password': ",
    '"password"=',
]
#: How a value writes its own quote: backslash-escaped, doubled (YAML, SQL,
#: CSV), raw (a double-quoted value holding none, its backslashes as typed),
#: plain (a single-quoted value holding none), bare (unquoted).
_STYLES = {'"': ("bs", "dbl", "raw"), "'": ("plain", "bs", "dbl"), "": ("bare",)}


def _own(raw: str, quote: str, style: str) -> str | None:
    if style == "bs":
        return raw.replace("\\", "\\\\").replace(quote, "\\" + quote)
    if style == "dbl":
        return raw.replace(quote, quote + quote)
    if style in ("plain", "raw"):
        return None if quote in raw else raw
    return None if not raw or raw[0] in "\"'\\[{(" else raw


def _cases():
    """``(depth, start name, text, span, value, expect, closer)``: ``value``
    is the value's character positions, ``closer`` where the closer's escape
    starts, ``expect`` whether the closer through the span's end is taken
    (the rule's exact effect)."""
    values = ["".join(c) for n in range(3) for c in itertools.product(_VALUE, repeat=n)]
    for depth, quote, key in itertools.product(range(4), ['"', "'", ""], _KEYS):
        escapes = 2**depth - 1
        for style, raw in itertools.product(_STYLES[quote], values):
            own = _own(raw, quote, style)
            if own is None:
                continue
            for outer, tail in itertools.product(("", "[") if quote else ("",), _TAILS):
                parts = [key, outer, quote, own, quote, ("]" if outer else "") + tail]
                enc = [_encode(p, depth) for p in parts]
                at = list(itertools.accumulate(map(len, enc), initial=0))
                text, value = "".join(enc), set(range(at[3], at[4]))
                starts = {"opener": at[2] if quote else at[3]}
                if outer:
                    starts["bracket"] = at[1]
                if quote == '"' and escapes:
                    starts["quotechar"] = at[2] + escapes
                if key[0] in "\"'{":
                    starts["key"] = 0
                    starts["sep"] = text.index(":" if ":" in key else "=")
                else:
                    starts["barekey"] = 0
                trailing = len(raw) - len(raw.rstrip("\\"))
                closed = (
                    quote == '"'
                    and escapes
                    and '"' not in raw
                    and (style == "bs" or trailing % 2 == 0)
                )
                for name, start in starts.items():
                    ends = [at[6]] if tail else range(max(start + 1, at[3]), at[6] + 1)
                    for end in ends:
                        whole = end >= at[5] and "x" not in text[at[5] : end]
                        expect = (
                            closed
                            and whole
                            and name in ("opener", "bracket", "quotechar")
                        )
                        span = _span(start, end)
                        yield depth, name, text, span, value, expect, at[4]


@pytest.fixture(scope="module")
def cases():
    return list(_cases())


def _rule(first=True, modulus=True, beside=True, before=False, unescaped=False, clip=True):  # fmt: skip
    """The rule as clauses, each removable: ``_rule()`` is
    ``edge_delimiters`` (``test_the_clauses_are_the_rule``)."""

    def closer(text, span, at, escapes):
        quote = text[at]
        find = text.find if first else text.rfind
        close = find(quote, at + 1, span.end)
        if close < 0:
            return None
        run = _ESCAPES(text, close)
        if run < escapes or modulus and (run - escapes) % (2 * (escapes + 1)):
            return None
        after = close + 1
        while after < len(text) and text[after] == "\\":
            after += 1
        if beside and text[after : after + 1] == quote:
            return None
        end = close + 1
        while end < span.end:
            run = end
            while run < span.end and text[run] == "\\":
                run += 1
            if text[end] in ",;)]}":
                end += 1
            elif end < run < span.end and text[run] in "nrt":
                end = run + 1
            else:
                return None
        return close - escapes

    def opener(text, span):
        if before and span.start and text[span.start - 1] in "\"'":
            return span.start - 1, _ESCAPES(text, span.start - 1)
        if unescaped:  # either quote kind, as before #3375's rule
            at = span.start
            while at < span.end and text[at] in "[{(\\":
                at += 1
            if at < span.end and text[at] in "\"'":
                return at, _ESCAPES(text, at)
            return None
        return _OPENER(text, span)

    def rule(text, spans):
        edges = _main(text, spans)
        for span in spans:
            found = opener(text, span)
            if found is None:
                continue
            at, escapes = found
            if not escapes and not unescaped:
                continue
            if escapes & (escapes + 1):
                continue
            edges.update(
                range(max(at - escapes, span.start) if clip else at - escapes, at + 1)
            )
            close = closer(text, span, at, escapes)
            if close is not None:
                edges.update(range(close, span.end))
        return edges

    return rule


def _read(cases, rule):
    """Per depth: spans with a value character beyond main's set or an edge
    outside the span, and spans whose closer the rule gained."""
    unsafe, gained = collections.Counter(), collections.Counter()
    for depth, _name, text, span, value, expect, _closer in cases:
        new, old = rule(text, [span]), _main(text, [span])
        if (new - old) & value or new - set(range(span.start, span.end)):
            unsafe[depth] += 1
        elif expect and span.end - 1 in new - old:
            gained[depth] += 1
    return unsafe, gained


def test_no_value_character_is_excused_and_the_effect_is_exact(cases):
    """Every start (the opener, its quote character, a bracket, a key, the
    separator): no value character beyond main's set, no edge outside the
    span; and the rule adds to main's set exactly the opener's escape and,
    where ``expect`` holds, the closer through the span's end."""
    wrong = collections.Counter()
    for depth, name, text, span, value, expect, closer in cases:
        new, old = edge_delimiters(text, [span]), _main(text, [span])
        found = _OPENER(text, span)
        escape = set()
        if found and found[1] and not found[1] & (found[1] + 1):
            escape = set(range(max(found[0] - found[1], span.start), found[0] + 1))
        want = old | escape | (set(range(closer, span.end)) if expect else set())
        if (new - old) & value or new - set(range(span.start, span.end)) or new != want:
            wrong[(depth, name)] += 1
    assert not wrong, dict(wrong)
    assert {depth for depth, *_ in cases} == {0, 1, 2, 3}
    assert sum(case[5] for case in cases) > 0


def test_the_clauses_are_the_rule(cases):
    """``_rule()`` is ``edge_delimiters`` on every case, so its mutants are
    the module's."""
    rule = _rule()
    assert all(
        rule(text, [span]) == edge_delimiters(text, [span])
        for _depth, _name, text, span, _value, _expect, _closer in cases[::4]
    )


@pytest.mark.parametrize(
    "flags",
    [
        {"first": False},  # M1: the last quote, not the first
        {"modulus": False},  # M2: any run of E or more
        {"beside": False},  # M3: a quote may follow the closer
        {"before": True},  # M4: the quote before the span opens it
        {"unescaped": True},  # M5: an unescaped opener, of either kind, mirrors
        {"clip": False},  # M8: the opener's escape is not clipped
    ],
)
def test_each_clause_removed_fails_the_generated_test_at_every_depth(cases, flags):
    """The generated test can fail (#3294 F3): each clause removed excuses a
    value character, or an edge outside a span, at each of depths 1-3."""
    sample = cases if "unescaped" in flags else cases[::8]  # M5 is rare
    unsafe, _ = _read(sample, _rule(**flags))
    assert all(unsafe[depth] > 0 for depth in (1, 2, 3)), dict(unsafe)


def test_an_opener_only_at_the_first_character_gains_fewer_closers(cases):
    """#3294 F4's direction: an opener found only at the span's first
    character gains fewer closers at each depth."""
    _, base = _read(cases[::8], _rule())

    saved = _OPENER

    def first_only(text, span):
        found = saved(text, span)
        if found and span.start in (found[0], found[0] - found[1]):
            return found
        return None

    globals()["_OPENER"] = first_only
    try:
        _, narrow = _read(cases[::8], _rule())
    finally:
        globals()["_OPENER"] = saved
    assert all(narrow[depth] < base[depth] for depth in (1, 2, 3)), (base, narrow)
