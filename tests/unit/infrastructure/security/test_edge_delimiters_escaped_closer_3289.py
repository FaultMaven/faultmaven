"""The grammar bar's edge rule mirrors an escaped closing quote (#3289).

``grammar_corpus.edge_delimiters`` decides which characters a head may leave
in clear as delimiters, not value. An escaped closer (``\\"``, a JSON ``\\n``
after it) was outside it, so leaving it counted as a lost value character.
The rule that mirrors the opener's escape must not excuse a value's own
character; PR #3294's first rule did, four ways (comment 7433123735):

- F1, a value's own ``)``/``.`` and control before the span's end;
- F2, a value's trailing backslashes;
- F3, a depth-2/3 generated test that could not fail;
- F4, the opening escape not found (a closer refused).

Rows here pin each; the generated test reads every depth, and its own
mutation check shows it fails at each depth."""

import collections
import itertools
import json

import pytest

from faultmaven.infrastructure.security.secret_patterns import RedactionSpan
from tests.unit.infrastructure.security import grammar_corpus
from tests.unit.infrastructure.security.grammar_corpus import edge_delimiters

pytestmark = pytest.mark.unit


def _span(text: str, part: str, nth: int = 0) -> RedactionSpan:
    start = -1
    for _ in range(nth + 1):
        start = text.index(part, start + 1)
    return RedactionSpan(start, start + len(part), "PASSWORD")


def _main(text: str, spans) -> set[int]:
    """Main's edge set: the rule without its mirror."""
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


def _chars(text: str, span: RedactionSpan, edges: set[int]) -> str:
    return "".join(text[i] for i in sorted(edges) if span.start <= i < span.end)


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_configmap_values_escaped_closer_and_newline_are_edges(depth):
    """The ConfigMap shape: ``\\"`` and the ``\\n`` after it end the span."""
    text = _encode('password: "hunter2"\n}', depth)
    span = _span(text, text[len("password: ") : text.rindex("}")])
    edges = edge_delimiters([text][0], [span])
    closer = _encode('"\n', depth)
    assert _chars(text, span, edges) == _encode('"', depth) + closer
    assert not set(range(text.index("hunter2"), text.index("hunter2") + 7)) & edges


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_an_unescaped_opener_is_read_as_main_reads_it(depth):
    """L5: a single quote proves no depth (JSON never escapes it), so its
    value is read as main reads it."""
    text = _encode("password: 'hunter2',\n", depth)
    span = _span(text, text[len("password: ") :])
    assert edge_delimiters(text, [span]) == _main(text, [span])


@pytest.mark.parametrize(
    "doc, depth, cut",
    [
        # an unquoted value after a quoted key ends in its own escaped quote
        ('"password": ab"', 1, None),
        ('"password": ab"\n}', 2, None),
        # a single-quoted value's own backslash-escaped quote, cut after it
        ("password = 'ab\\'\\ncd'", 1, "cd"),
        # doubled quotes: YAML and SQL, CSV inside JSON
        ("password: 'ab''\nxy'", 1, "xy"),
        ('password,"ab""xy"', 1, "xy"),
        ('password,"ab""xy"', 2, "xy"),
    ],
)
def test_a_values_own_quote_is_no_mirror(doc, depth, cut):
    """#3375's review: a value's own quote read as the mirror excused the
    value after it. Each is refused: the mirror must pair with the opener,
    stand beside no mirror, and carry a depth's escape."""
    text = _encode(doc, depth)
    start = text.index(_encode('"', depth)) if doc.startswith('"') else 0
    start = text.index(next(q for q in "\"'" if q in doc[9:])) if not start else start
    end = text.index(cut) if cut else len(text)
    span = RedactionSpan(start, end, "PASSWORD")
    gained = edge_delimiters(text, [span]) - _main(text, [span])
    value = text.index("ab")
    assert not {i for i in gained if i >= value}, repr(text[min(gained) :])


def test_the_openers_whole_escape_is_an_edge():
    """F5: at depth 2 the opener's three backslashes are edges, not one."""
    text = _encode('password: "x1"', 2)
    span = _span(text, text[len("password: ") :])
    edges = edge_delimiters(text, [span])
    assert set(range(span.start, span.start + 4)) <= edges
    assert not set(range(span.start, span.start + 3)) <= _main(text, [span])


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_values_own_close_punctuation_and_control_are_not_edges(depth):
    """F1: a span cut inside the value ends in the value's own ``).`` and
    escaped control; no mirror stands there, so none is excused."""
    text = _encode('password: "ab).\n" x', depth)
    span = _span(text, text[len("password: ") : text.rindex(_encode('"', depth))])
    gained = edge_delimiters(text, [span]) - _main(text, [span])
    value = text.index("ab")
    assert gained <= set(range(span.start, value))  # the opener's escape only


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_values_trailing_backslash_is_not_an_edge(depth):
    """F2: before the mirror stand the value's own backslash (``ab\\``);
    only the mirror's E+1 characters are edges."""
    text = _encode('password: "ab\\\\"', depth)
    span = _span(text, text[len("password: ") :])
    closer = _encode('"', depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == closer + closer


def test_a_neighbours_closer_is_no_opener_escape_for_the_next_span():
    """F2 through a neighbour: the second span reads the first's closer as
    its opener, and excuses nothing outside itself: every edge lies within
    its own span."""
    text = 'password: \\"ab\\\\\\\\\\"token=xyz'
    first, second = _span(text, '\\"ab\\\\\\\\\\"'), _span(text, "token=xyz")
    edges = edge_delimiters(text, [first, second])
    assert _chars(text, first, edges) == '\\"\\"'
    assert _chars(text, second, edges) == ""
    # an opener at a depth's count before the span lends its quote and E only
    text = 'password: \\"ab\\"token=xyz'
    second = _span(text, "token=xyz")
    assert edge_delimiters(text, [second]) <= set(range(second.start, second.end))


@pytest.mark.parametrize(
    "text, part",
    [
        ('"C:\\\\"hunter\\\\"', 'hunter\\\\"'),
        ("key=\\\\'hunter2\\\\'", "\\\\'hunter2\\\\'"),
    ],
)
def test_an_escape_count_that_is_no_depth_mirrors_nothing(text, part):
    """An E of 2 (``\\\\"``) is no JSON depth: the value's own backslashes
    may stand there, so the rule reads it as having no opener."""
    span = _span(text, part)
    assert edge_delimiters(text, [span]) == _main(text, [span])


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("value", ['["hunter2"]', "['hunter2']"])
def test_an_opener_after_a_bracket_is_found(depth, value):
    """F4 in its own direction: an opener after ``[``, double or single,
    mirrors its closer (the reverted rule found none and refused it)."""
    text = _encode(f"password: {value}", depth)
    span = _span(text, text[len("password: ") :])
    quote = _encode(value[1], depth)
    assert _chars(text, span, edge_delimiters(text, [span])) == (
        "[" + quote + quote + "]"
    )


@pytest.mark.parametrize(
    "text, part, edges",
    [
        # L1: a span from the key mirrors nothing past main's set
        ('password: \\"a\\"', 'password: \\"a\\"', '"'),
        # L2: the other quote outside; the inner escaped quotes are content
        ("password: '\\\"a\\\"'", "'\\\"a\\\"'", "'\\\"\"'"),
        # L3: an unquoted value's escaped quote may be its own
        ('password: ab\\"', 'ab\\"', '"'),
        # L4: a nested document's closing run is no tail
        (
            '{"log":"password=\\\\\\"correct horse\\\\\\"\\"}\\n"}',
            '\\\\\\"correct horse\\\\\\"\\"}\\n"}',
            '\\\\\\""}',
        ),
    ],
)
def test_the_named_limits(text, part, edges):
    """L1–L4 (``edge_delimiters``' docstring): each leaves the closer for a
    person to read; none excuses a value character. L1–L3 read as main does;
    L4 adds only the opener's escape."""
    span = _span(text, part)
    found = edge_delimiters(text, [span])
    assert _chars(text, span, found) == edges
    gained = found - _main(text, [span])
    assert gained <= set(range(span.start, span.start + part.index('"') + 1))


@pytest.mark.parametrize(
    "text, part, edges",
    [
        # a span starting at the value's own escaped quote
        ('password: \\"a\\"b\\"', '\\"b\\"', '\\"\\"'),
        # a span between two own quotes
        ('password: \\"a\\"b\\"c\\"', 'b\\"c', ""),
        # an apostrophe directly before the span
        ("password: \\\"don't 'x'\\n", "t 'x'\\n", ""),
        # a control-only value after a quoted key
        ('\\"password\\": \\"\\n', '\\"password\\": \\"\\n', '\\"'),
    ],
)
def test_a_span_starting_inside_its_value_is_outside_the_rule(text, part, edges):
    """The rule reads a span's first quote as its opener; a span that starts
    inside its value is outside it, and these rows pin what it then does."""
    span = _span(text, part)
    assert _chars(text, span, edge_delimiters(text, [span])) == edges


# The generated test: every span shape at depths 0-3.

_VALUE = ["a", "n", "t", ".", ")", "\\", '"', "'", "\n", "\t", ","]
_TAILS = ["", ",", "}", "\n", "\n}", "\t", "\r\n", ",x"]
_CLEAN = {"", ",", "}"}  # tails the rule mirrors at depth 0
_KEYS = ["password: ", '"password": ', '{"password": ']
#: How a value writes its own quote: ``bs`` with a backslash, ``dbl`` doubled
#: (YAML, SQL, CSV), ``plain`` not at all (the value holds none).
_STYLES = {'"': ("bs", "dbl"), "'": ("plain", "bs", "dbl"), "": ("bare",)}


def _own(raw: str, quote: str, style: str) -> str | None:
    """``raw`` as a value quoted by ``quote`` in ``style``; None when the
    style cannot write it (a plain value holding its quote, an unquoted one
    starting as a quoted or bracketed one would)."""
    if style == "bs":
        return raw.replace("\\", "\\\\").replace(quote, "\\" + quote)
    if style == "dbl":
        return raw.replace(quote, quote + quote)
    if style == "plain":
        return None if quote in raw else raw
    return None if raw[0] in "\"'\\[{(" else raw


def _label(depth, quote, style, raw, outer, other, shape):
    """The shape a full span takes: a named limit where the rule reads the
    value as main does. L2 inside the other quote; L5 an unescaped opener
    (a single quote, a double quote at depth 0); L6 a doubled own quote
    beside the closer, or an odd run of a doubling grammar's own backslashes
    before it (CSV ``"\\"``), which reads as an escaped quote; L1 a span from a key whose
    quote is not the value's."""
    if outer == other:
        return "L2"
    if quote == "'" or not depth:
        return "L5"
    if style == "dbl" and (
        raw.endswith(quote) or (len(raw) - len(raw.rstrip("\\"))) % 2
    ):
        return "L6"
    if shape == "key" and quote != '"':
        return "L1"
    return "full"


def _cases(lengths=(1, 2)):
    """``(depth, shape, text, span, value, closer)``: the value's and the
    closer's character positions. ``full`` spans start at or before the
    opener and contain the closer; ``L1``-``L6`` are the named limits; a
    ``cut`` span stops inside the value; a ``bare`` value is unquoted."""
    for depth, quote, key in itertools.product(range(4), "\"'", _KEYS):
        for style, n in itertools.product(_STYLES[quote], lengths):
            for chars in itertools.product(_VALUE, repeat=n):
                raw = "".join(chars)
                own = _own(raw, quote, style)
                if own is None:
                    continue
                other = {"'": '"', '"': "'"}.get(quote, "")
                for outer in ("", "[", other) if quote else ("",):
                    if outer and outer == other and other in raw:
                        continue
                    close = {"": "", "[": "]"}.get(outer, outer)
                    for tail in _TAILS:
                        parts = [key + outer, quote, own, quote, close + tail]
                        enc = [_encode(p, depth) for p in parts]
                        at = list(itertools.accumulate(map(len, enc), initial=0))
                        text = "".join(enc)
                        value = set(range(at[2], at[3]))
                        closer = set(range(at[3], at[4]))
                        clean = tail in _CLEAN or depth and tail not in (",x", "\t")
                        if not quote:
                            shapes = {"bare": (at[2], at[5]), "bare-key": (0, at[5])}
                        else:
                            whole = _label(depth, quote, style, raw, outer, other, "")
                            start = at[1] - 1 if outer == "[" else at[1]
                            after = "after" if whole == "full" else "after-" + whole
                            shapes = {whole: (start, at[5]), after: (at[2], at[5])}
                            if key == "password: " and not outer:
                                shapes["L1"] = (0, at[5])
                            if key.endswith('": '):
                                keyed = _label(
                                    depth, quote, style, raw, outer, other, "key"
                                )
                                shapes["key-" + keyed] = (
                                    text.index(_encode('"', depth)),
                                    at[5],
                                )
                            if not tail:  # a cut ends inside the value
                                for cut in range(at[2] + 1, at[3]):
                                    shapes[f"cut{cut}"] = (at[1], cut)
                        for shape, bounds in shapes.items():
                            if (
                                shape.startswith(("cut", "bare"))
                                or clean
                                or tail == "\t"
                            ):
                                span = RedactionSpan(*bounds, "PASSWORD")
                                yield depth, shape, text, span, value, closer


def _read(cases):
    """Per depth: spans with a value character excused beyond main's set or
    an edge outside the span, and covered closers missed where the rule
    should mirror them."""
    excused, missed = collections.Counter(), collections.Counter()
    for depth, shape, text, span, value, closer in cases:
        new, old = edge_delimiters(text, [span]), _main(text, [span])
        if (new - old) & value or new - set(range(span.start, span.end)):
            excused[depth] += 1  # a value character, or one outside the span
        inside = closer and closer <= set(range(span.start, span.end))
        kind = shape.removeprefix("key-").removeprefix("after-")
        if kind in ("full", "after") and inside:
            tab = text.endswith(_encode("\t", depth)) and not depth
            if not closer <= new and not tab and not _limited(text, span, depth):
                missed[depth] += 1
        elif kind.startswith("L") and inside:
            if (closer <= new) != (closer <= old):
                missed[depth] += 1  # a limit is main's reading, exactly
    return excused, missed


def _limited(text, span, depth):
    """An ``after`` span of a value whose opener is a limit's (L5, L6), read
    with the unpatched opener so a mutant cannot pass itself off as one."""
    found = _OPENER(text, span)
    return found is None or not found[1]


@pytest.fixture(scope="module")
def cases():
    return list(_cases())


def test_no_value_character_is_excused_and_every_closer_is_mirrored(cases):
    """Over every depth 0-3: no value character beyond main's set, on spans
    that start at or before their opener; a full span's closer is mirrored,
    and a limit's reading is main's, exactly."""
    excused, missed = _read(cases)
    assert sum(excused.values()) == 0, dict(excused)
    assert sum(missed.values()) == 0, dict(missed)
    assert {depth for depth, *_ in cases} == {0, 1, 2, 3}


_CLOSER, _OPENER = grammar_corpus._closer_start, grammar_corpus._opener
_ESCAPES = grammar_corpus._escapes_before


def _closer_any_even(text, span, at, escapes):  # F2: any even surplus
    end = span.end
    while end > max(at + 1, span.start):
        run = _ESCAPES(text, end - 1)
        if text[end - 1] == text[at] and run >= escapes:
            return end - 1 - escapes if (run - escapes) % 2 == 0 else None
        if text[end - 1] not in ",;)]}":
            return _CLOSER(text, span, at, escapes)
        end -= 1
    return None


def _closer_every_backslash(text, span, at, escapes):  # F2
    close = _CLOSER(text, span, at, escapes)
    return None if close is None else close - _ESCAPES(text, close)


def _closer_past_itself(text, span, at, escapes):  # F1
    close = _CLOSER(text, span, at, escapes)
    while close is not None and close > at + 1 and text[close - 1] in ".)nt\\":
        close -= 1
    return close


def _closer_not_needed(text, span, at, escapes):  # F1
    end = span.end
    while end > max(at + 1, span.start) and text[end - 1] in ",;)]}\"'\\nrt.":
        end -= 1
    return end


def _opener_first_character_double_only(text, span):  # F4
    found = _OPENER(text, span)
    if found is None or text[found[0]] != '"':
        return None
    return found if found[0] in (span.start - 1, span.start) else None


@pytest.mark.parametrize(
    "name, patch, reads",
    [
        ("_closer_start", _closer_any_even, "excused"),
        ("_closer_start", _closer_every_backslash, "excused"),
        ("_closer_start", _closer_past_itself, "excused"),
        ("_closer_start", _closer_not_needed, "excused"),
        ("_opener", _opener_first_character_double_only, "missed"),
    ],
)
def test_the_generated_test_fails_at_every_depth_under_each_mutant(
    cases, monkeypatch, name, patch, reads
):
    """F3: each rule #3294's review found (F1, F2, F4) makes the generated
    test fail at each of depths 1-3, not only in total."""
    monkeypatch.setattr(grammar_corpus, name, patch)
    excused, missed = _read(cases[::4])  # every fourth case: thousands per depth
    counts = excused if reads == "excused" else missed
    assert all(counts[depth] > 0 for depth in (1, 2, 3)), dict(counts)
