"""The secret grammar's input domain (#3496 G1a): the one implementation of
``case-scoped-pii-redaction.md`` §"Domain", which states the rule. ``judge``
places each character ``main`` covered that a reading lost: out of domain or
an over-read only on a proof, which it returns for the printout, else a loss.
``in_domain(text, region)`` asks whether no character of ``region`` is
proven out. ``grammar_bar diff`` and the tests read it.

A reading is a list of well-formed tokens and, for a quote reading, the
damaged zones it cannot tokenize. A YAML plain scalar takes malformed text
whole (``cmd: mysql , "x , '-p …``), so such a line is in domain: the safe
direction, and why the fuzz's in-domain group is never an exit code.

The class is the two MySQL readers' own (``_glued_shut``): only a ``-p``
value is ever out, and only when its ``-p`` word opens on the quote that
closes an earlier ``-p`` word's string, read from the line's start and from
every client word. A quote left open to the line's end is what a cut line
holds, so it proves nothing; nor does an apostrophe, text before the client
or text after the value.
"""

from __future__ import annotations

import itertools
import json
import re
from typing import Iterable, List, NamedTuple, Optional, Set, Tuple

import yaml

from faultmaven.infrastructure.security.secret_patterns import _MYSQL_CLIENT

Token = Tuple[int, int]


class Judged(NamedTuple):
    loss: Set[int]
    over_read: Set[int]
    out: Set[int]
    proof: Tuple[str, ...] = ()


class Reading(NamedTuple):
    name: str
    tokens: List[Token]
    damaged: List[Token]  # the zones this reading cannot tokenize


def yaml_scalars(text: str) -> List[Token]:
    """Scalars in a collection the YAML parser completes before its first
    error, quotes included; JSON's tabs between tokens are read as blanks."""
    if _is_json(text):
        text = text.replace("\t", " ")
    out: List[Token] = []
    depth = 0
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                depth += 1
            elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                depth -= 1
            elif isinstance(event, yaml.ScalarEvent) and depth:
                if event.end_mark.index > event.start_mark.index:
                    out.append((event.start_mark.index, event.end_mark.index))
    except yaml.YAMLError:
        pass
    return out


_JSON_TOKEN = re.compile(
    r"""[ \t\r\n]*(?:(?P<s>"(?:[^"\\\n]|\\.)*")|[\[\]{},:]|-?\d[\d.eE+-]*"""
    r"""|true|false|null)"""
)


def json_prefix(line: str) -> List[Token]:
    """The strings a JSON tokenizer completes from each ``{`` or ``[`` of
    ``line`` before it stops (a cut log line, behind a prefix or not)."""
    out: List[Token] = []
    for start, c in enumerate(line):
        if c not in "{[":
            continue
        i = start
        while (m := _JSON_TOKEN.match(line, i)) is not None:
            if m.group("s"):
                out.append(m.span("s"))
            i = m.end()
    return out


_WORDS = re.compile(r"\w\w")
_CONTRACTION = re.compile(r"(?:t|s|re|ve|ll|d|m)(?![\w'])")
_BLANK_OR_END = re.compile(r"[ \t\r\n]|\Z")


def _a_letter(text: str, i: int, apostrophe: str) -> bool:
    """Whether the apostrophe at ``i`` is a letter: ``prose``, between word
    characters; ``contraction``, a contraction's or a plural possessive's."""
    if apostrophe == "prose":
        return 0 < i < len(text) - 1 and bool(_WORDS.match(text[i - 1] + text[i + 1]))
    if apostrophe == "contraction" and i > 0:
        return bool(text[i - 1].isalpha() and _CONTRACTION.match(text, i + 1)) or (
            text[i - 1] in "sSzx"
            and bool(_BLANK_OR_END.match(text, i + 1))
            and i > 1
            and text[i - 2].isalpha()
        )
    return False


def shell_words(
    text: str, apostrophe: str = "strict", source: bool = False
) -> Tuple[List[Token], Optional[int]]:
    """(the words completed, the start of the damaged zone or None): POSIX
    words, a quoted string running over lines; ``source``, a single-quoted
    string takes ``\\`` escapes. The zone starts at the word holding the first
    quote that never closes."""
    words: List[Token] = []
    i, n, start = 0, len(text), None
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            if start is None and text[i + 1] != "\n":
                start = i
            i += 2
            continue
        if c in " \t\r\n":
            if start is not None:
                words.append((start, i))
                start = None
            i += 1
            continue
        if start is None:
            start = i
        if c == "'" and _a_letter(text, i, apostrophe):
            i += 1
            continue
        if c == "'" and not source:
            j = text.find("'", i + 1)
            if j < 0:
                return words, start
            i = j + 1
            continue
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                return words, start
            i = j + 1
            continue
        i += 1
    if start is not None:
        words.append((start, n))
    return words, None


def lines(text: str) -> List[Token]:
    """Logical lines: a backslash-newline continues."""
    out, start, i = [], 0, 0
    while i < len(text):
        if text[i] == "\\" and text[i + 1 : i + 2] == "\n":
            i += 2
            continue
        if text[i] == "\n":
            out.append((start, i))
            start = i + 1
        i += 1
    out.append((start, len(text)))
    return out


#: A bare line value (dotenv, .properties, INI), opening with no quote or [.
_LINE_VALUE = re.compile(
    r"""[ \t]*(?:export[ \t]+|set[ \t]+)?[A-Za-z_][\w.\-]*[ \t]*[=:][ \t]*"""
    r"""(?!["'\[{])(?P<v>\S.*?)[ \t\r]*\Z""",
    re.DOTALL,
)

#: The quote readings: (name, apostrophe, source). The first is strict.
_QUOTE_READINGS = [("shell", "strict", False), ("prose", "prose", False),
                   ("source", "strict", True), ("prose-contraction", "contraction", False),
                   ("prose-contraction-source", "contraction", True)]  # fmt: skip
_SHELLS = tuple(name for name, _, _ in _QUOTE_READINGS)
_LENIENT = ("prose", "source", "line-value", "json-prefix")


def readings(text: str) -> List[Reading]:
    """Every reading of ``text``: the YAML/JSON parse of the whole text and
    of each line, each line's JSON prefix, the quote readings of the whole
    text or, where it does not pair, of each line, and the line values."""
    per_line = lines(text)

    def each(read) -> List[Token]:
        return [(a + x, a + y) for a, b in per_line for x, y in read(text[a:b])]

    out = [Reading("yaml", yaml_scalars(text), [])]
    if len(per_line) > 1:
        out.append(Reading("yaml-line", each(yaml_scalars), []))
    out.append(Reading("json-prefix", each(json_prefix), []))
    for name, apostrophe, source in _QUOTE_READINGS:
        words, bad = shell_words(text, apostrophe, source)
        if bad is None:
            out.append(Reading(name, words, []))
            continue
        per = [(a, b, shell_words(text[a:b], apostrophe, source)) for a, b in per_line]
        toks = [(a + x, a + y) for a, _, (words, _) in per for x, y in words]
        damaged = [(a + bad, b) for a, b, (_, bad) in per if bad is not None]
        out.append(Reading(name + "-line", toks, damaged))
    values = each(lambda line: [m.span("v") for m in [_LINE_VALUE.match(line)] if m])
    out.append(Reading("line-value", values, []))
    return out


def _in(i: int, tokens: Iterable[Token]) -> bool:
    return any(a <= i < b for a, b in tokens)


_CLIENT = re.compile(_MYSQL_CLIENT)
#: A ``-p`` word or element, its own quotes included.
_FLAG = re.compile(r"""(?<![^\s,\[])(?:\\*["'])*-p""")
#: A client's own closing quote, escaped or not, and what follows a client
#: that is a list element (the list reader's trigger).
_OWN_QUOTE = re.compile(r"""(?:\\*["'])?""")
_ELEMENT = re.compile(rf"""{_OWN_QUOTE.pattern}[ \t]*,""")
#: Between a ``-p`` and the value it names: nothing blank, or quotes and blanks.
_GLUED = re.compile(r"""\S*|[\\"' \t]*""")
#: (an apostrophe after a letter or digit, and an inch mark after a digit, is
#: a letter; a single-quoted string takes ``\\`` escapes).
_REGION_READINGS = list(itertools.product((False, True), repeat=2))


def _shut_by(
    text: str, a: int, e: int, flag: int, b: int, opens: Set[int], reading: tuple
) -> Optional[int]:
    """The quote of an earlier ``-p`` word (``opens``) whose string closes on
    a quote of the ``-p`` word at ``[e, flag)``, read from ``a``; None when
    there is none: every quote before the word pairs before it or around it,
    is left open, or opens no ``-p`` word."""
    letters, source = reading
    i = a
    while i < e:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c in "\"'":
            before = text[i - 1] if i > a else " "
            if letters and (before.isalnum() if c == "'" else before.isdigit()):
                i += 1
                continue
            j = i + 1
            while j < b and text[j] != c:
                j += 2 if text[j] == "\\" and (c == '"' or source) else 1
            if e <= j < flag:
                return i if i in opens else None
            i = j if j < b else i
        i += 1
    return None


def _starts(text: str, a: int, e: int) -> List[int]:
    """Where the ``-p`` word at ``e`` is read from on the line from ``a``:
    after each client word before it, or after the ``[`` of the list that
    client is an element of; and, with a client, from the line's start."""
    out = []
    for client in _CLIENT.finditer(text, a, e):
        end = client.end()
        bracket = text.rfind("[", a, client.start())
        if (
            _ELEMENT.match(text, end)
            and bracket >= 0
            and "]" not in text[bracket : client.start()]
        ):
            out.append(bracket + 1)
        else:
            out.append(_OWN_QUOTE.match(text, end).end())
    return out and out + [a]


def _glued_shut(text: str, chars: Iterable[int], spans=()) -> dict:
    """{character: the quote that proves it}: characters of a ``-p`` value
    (``main``'s span holding the character, else its run in ``chars``, starts
    glued to a ``-p`` word) whose ``-p`` word opens on the quote that closes
    an earlier ``-p`` word's string, from every start and under every
    reading."""
    chars, out = set(chars), {}
    for a, b in lines(text):
        flags = [m.span() for m in _FLAG.finditer(text, a, b)]
        for i in sorted(c for c in chars if a <= c < b):
            start = min((s.start for s in spans if s.start <= i < s.end), default=None)
            if start is None:
                start = i
                while start - 1 in chars and start > a:
                    start -= 1
            named = [f for f in flags if f[1] <= start]
            if not named or not _GLUED.fullmatch(text, named[-1][1], start):
                continue
            e, flag = named[-1]
            opens = {k for x, y in flags if y <= e for k in range(x, y - 2)}
            found = [
                _shut_by(text, at, e, flag, b, opens, reading)
                for at in _starts(text, a, e)
                for reading in _REGION_READINGS
            ]
            if found and None not in found:
                out[i] = found[0]
    return out


def _out(text: str, chars: Iterable[int], found: List[Reading], spans=()) -> dict:
    """{character proven out: its quote}: no reading names a token around
    it, every quote reading's damaged zone holds it, and its ``-p`` word is
    glued shut."""
    named = [t for r in found for t in r.tokens]
    zones = [r.damaged for r in found if r.name.startswith(_SHELLS)]
    shut = _glued_shut(text, chars, spans)
    return {
        i: quote
        for i, quote in shut.items()
        if not _in(i, named) and all(_in(i, z) for z in zones)
    }


def out_of_domain(text: str, chars: Iterable[int], spans=()) -> Set[int]:
    """The characters of ``chars`` proven out of domain."""
    return set(_out(text, chars, readings(text), spans))


_P_VALUE = re.compile(r"""[\["']*-p""")
_EXPRESSION = re.compile(r"\$[({]|`|\{\{")


def judge(text: str, spans: list, lost: Iterable[int]) -> Judged:
    """``lost`` (characters ``main``'s ``spans`` covered) by class."""
    lost, found = set(lost), readings(text)
    proven = _out(text, lost, found, spans)
    out = set(proven)
    every = [t for r in found for t in r.tokens]
    over: Set[int] = set()
    proof = []
    for reading in found:
        if reading.name.startswith(_LENIENT):
            continue
        tokens = sorted(reading.tokens)
        for span in spans:
            hits = (t for t in tokens if t[1] > span.start and t[0] < span.end)
            first = next(hits, None)
            if first is None or not _P_VALUE.match(text, first[0]):
                continue
            if _EXPRESSION.search(text, *first):
                continue  # a shell word runs to its expression's end
            anchor, before = max(span.start, first[0]), len(over)
            for i in lost - out:
                if not span.start <= i < span.end or i < first[1]:
                    continue
                if _in(i, reading.damaged) or "\t" in text[first[1] : i + 1]:
                    continue
                if any(a <= anchor < b and a <= i < b for a, b in every):
                    continue  # one token under some reading: a value character
                over.add(i)
            if len(over) > before:
                token = text[first[0] : first[1]]
                proof.append(f"past {token!r} under {reading.name}")
    if out:
        quote = proven[min(out)]
        proof.append(
            "no reading names a token, and the -p word opens on the quote "
            f"that closes {text[quote : min(out)]!r}"
        )
    return Judged(lost - out - over, over, out, tuple(dict.fromkeys(proof)))


def rereading_out_of_domain(text: str, spans: list) -> bool:
    """Where a text ``main`` already fails in a replace shape is placed: a
    second pass re-reads the line, so out when the text is no YAML/JSON
    collection and a line holding a span is damaged under every quote
    reading. Never an excuse for a failure a head adds."""
    found = readings(text)
    if any(r.name == "yaml" and r.tokens for r in found) and _whole(text):
        return False
    shells = [r for r in found if r.name.startswith(_SHELLS)]
    for a, b in lines(text):
        if not any(s.start < b + 1 and s.end > a for s in spans):
            continue
        if all(any(x < b + 1 and y > a for x, y in r.damaged) for r in shells):
            return True
    return False


def _whole(text: str) -> bool:
    """Whether the whole text parses as YAML documents that are collections."""
    try:
        text = text.replace("\t", " ") if _is_json(text) else text
        nodes = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        return False
    return bool(nodes) and all(
        isinstance(n, (yaml.SequenceNode, yaml.MappingNode)) for n in nodes
    )


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def in_domain(text: str, region: Iterable[int], spans=()) -> bool:
    return not (region := set(region)) or not out_of_domain(text, region, spans)
