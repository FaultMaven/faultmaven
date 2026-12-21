"""Structure readers (plan 7 §3 ST): JSON and YAML regions, read as trees.

A region is text a real parser accepts. Regions are found once, over the
stand-in text (``marks.stand_in``: each written mark shown as a run of
``1``), so text a pass redacted parses as it did before, and both passes
find the same regions. Lines are taken in order:

- A YAML-like line (``YAML_LINE``) opens a run, which takes every YAML-like
  or blank line after it. A run holding a key or a list item (``_OPENS``)
  is composed: by libyaml only (D11), behind the whole
  ``refuse_unbounded_yaml`` guard (no anchor or alias, nesting at most
  ``MAX_DEPTH``); a refused run is left whole, but for an anchor or alias,
  which takes rule 3a as an error does (a secret key's value written
  ``&Brk9xQ`` is stood in). A run is read only where a region in it can
  yield (q5, ``_yields``): a run whose stand-in holds no word the line
  reader or the key rule reads, and no escape, is neither composed nor
  searched for JSON, on every pass alike.
- On an error, rule 3a (D17, ``_stood_in``): every reader but these (the
  shapes and the line reader, ``flat``) reads the line holding each of the
  error's marks and the line before it, as a text of its own; each value it
  finds holding a mark (``start <= mark < end``) is stood in as a written
  mark is, and the run composed again, while each failure gives a new value
  (``STAND_IN_ROUNDS`` at most; past that the pass is withheld from the
  run's first line on). Failing that, on the text as stood in (the values
  stood in stay spans), at line k the lines before k are composed once
  more, line k is left, and the lines after k are composed as blocks, each
  once, a block ending before a line no more indented than the run's first
  or less indented than its own first: each line is composed at most three
  times.
- Every other stretch of lines, and every line no YAML region took, is
  searched for JSON: at each ``JSON_START``, one value is parsed with each
  position's result kept, so no position is parsed twice. A mapping with a
  pair, or a list holding a string or a container, is a region; the search
  goes on from its end. A value that fails where it can yield takes rule 3a
  at the character the scanner stopped on (``_json_stood_in``). A line that
  opens with ``{`` or ``[`` (after blanks) and starts no JSON is composed as
  a one-line YAML flow run.
- A region owns its extent (``owned``): the line reader reads no byte of
  it, but the scalars and comments the walker lends it.
- Each attempt records how far it read; the engine withholds from the
  record an attempt starts in when it read into withheld records, so a
  second pass, which sees atoms there, never parses what the first did not.

The tree walker reads each region once:

- a key is read by the key rule (``keys.key_info``) on its source text; a
  key holding a written mark names nothing (rule 1), nor does a test
  runner's verdict (``VERDICT``);
- the value under a key that names a secret is judged by the value rule
  (``values.exempt``) on its source text, and is the scalar node: from its
  first to its last character, enclosing quotes and block headers left
  out, each atom-free run its own span. A value that starts with a written
  mark is that mark (R13). Each element of a list under such a key is a
  value; a mapping is walked;
- a name/value pair (``NAME_KEYS``, ``VALUE_KEYS``: a k8s ``env`` entry)
  reads its value under its name (R9);
- under a k8s ``kind: Secret``, each value of ``data`` and ``stringData`` is
  a secret, but under a key whose last word is public (``PUBLIC_IN_SECRET``:
  ``tls.crt``, ``namespace``);
- a block scalar (``|``, ``>``), a quoted string that may hold a region (a
  ``{``, ``[`` or line break, judged on the stand-in) and one that holds
  escapes are read again as text of their own: its content, decoded
  (``decode``) when it holds escapes, by the whole pass at the next depth,
  with the shapes too when it was decoded; spans are mapped back through
  the decoder's offsets. At most ``DESCENT`` deep;
- every other scalar no key reads, and each comment of a YAML region
  (``#`` at a line start or after a blank, outside every scalar), is lent to
  the line reader (``lines``) as a text of its own, when its stand-in holds
  a word that reader needs.

A string array (an argv) is the argv rule's (B5); a value on a line no
region holds is the line reader's (``lines``).
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

import yaml

from faultmaven.infrastructure.security.secrets import keys, marks, values
from faultmaven.infrastructure.security.secrets import lines as line_reader
from faultmaven.infrastructure.security.secrets.keys import Key, key_info, words
from faultmaven.utils.yaml_scan import (
    UnboundedYaml,
    YamlAliasFound,
    YamlTooDeep,
    guarded_events,
)

#: YAML regions only through libyaml (D11): without it, YAML is left to the
#: line reader.
LIBYAML = hasattr(yaml, "CSafeLoader")
#: Nesting bound for both parsers: the product's YAML bound
#: (``paste_shapes.YAML_MAX_DEPTH``).
MAX_DEPTH = 32
#: How deep a string's content is read as text again.
DESCENT = 4
#: The keys of a name/value pair (R9): a k8s ``env`` entry, an Azure app
#: setting.
#: Matched with ASCII case folded (AWS SSM prints ``Name`` and ``Value``).
NAME_KEYS = ("name",)
VALUE_KEYS = ("value",)
#: A test runner's verdict line (``PASS: test_login``), not a password key;
#: ``PASS=`` on an unparsed line stays the key rule's.
VERDICT = "PASS"
#: Keys (their last dotted part) whose value in a k8s Secret's data is not a
#: secret, from the Secret types' documentation: a certificate (``tls.crt``,
#: ``ca.crt``), a service-account token's ``namespace``, a basic-auth
#: ``username``, a bootstrap token's ``token-id``. Only for a key the key
#: rule names nothing: a public word never overrides it (``secretId``).
PUBLIC_IN_SECRET = frozenset({"crt", "namespace", "username", "token-id"})
#: The data mappings of a k8s Secret.
SECRET_DATA = ("data", "stringData")
#: A key whose last word is one of these names secrets in a list: each plain
#: item spelled as a name (``_NAME``) is a secret's name, not a secret (the
#: compose service-level `secrets: [db_password]`, as `imagePullSecrets`).
#: A quoted item, or any other, is read.
NAME_LISTS = ("secrets", "credentials")
_NAME = re.compile(r"[A-Za-z0-9_.-]+")
#: Under a bare `secrets` key, GitHub Actions' keyword passing a caller's
#: secrets on: not a secret.
INHERIT = "inherit"

#: A line YAML may hold: a key (plain or quoted, at most 120 characters, no
#: `: ` in it), a list item, a comment, an indented line, a flow closer or a
#: document end. A document start line ends a run, so each document of a
#: stream is composed on its own.
_KEY = r"""(?:"[^"\n]{0,120}"|'[^'\n]{0,120}'|[\w.\-/@#\[\]][\w.\-/@ #\[\]]{0,119}+)"""
YAML_LINE = re.compile(
    rf"[ \t]*+(?:-[ \t]++)?(?:{_KEY}[ \t]*+:(?:[ \t]|$)|-(?:[ \t]|$)|#)"
    r"|[ \t]++\S|[}\]]|\.\.\.(?:[ \t]|$)"
)
#: A line that opens a YAML collection: a key or a list item. A run with no
#: such line holds no collection and is not composed.
_OPENS = re.compile(rf"[ \t]*+(?:-[ \t]++)?(?:{_KEY}[ \t]*+:(?:[ \t]|$)|-(?:[ \t]|$))")
#: A line that is YAML by its flow collection alone.
FLOW_LINE = re.compile(rf"[ \t]*+(?:-[ \t]++)?(?:{_KEY}[ \t]*+:[ \t]++)?[\[{{]")
#: Where a JSON value may start: an object opening on a key or its end, a
#: list on a value or its end. A `[` glued after a word or a closing bracket
#: is a subscript (`os.environ["K"]`), not a list.
JSON_START = re.compile(
    r'\{(?=[ \t\r\n]*+["}])|(?<![\w\])])\[(?=[ \t\r\n]*+["{\[\]0-9tfn-])'
)
_BRACKET = re.compile(r"[\[{]")
#: An empty YAML value's line going on in `#` glued to a non-blank.
_GLUED_HASH = re.compile(r"[ \t]++#([^ \t\r\n][^\n]*?)[ \t\r]*+(?=\n|$)")
_LEAD = re.compile(r"[ \t]*+")
#: A k8s Secret's kind line: its `data` values are secrets by region.
_SECRET_KIND = re.compile(r"""^[ \t]*+kind:[ \t]*+(["']?)Secret\1[ \t\r]*+$""", re.M)
#: A YAML key at a line's start and its separator: rule 3a's quiet value.
_KEY_VALUE = re.compile(rf"[ \t]*+(?:-[ \t]++)?({_KEY})[ \t]*+:[ \t]++(?=\S)")
#: What a one-line flow run needs to yield a span: a key or a string.
_FLOW_WORTH = re.compile(r"""[:"']""")
_BLANK = re.compile(r"[ \t\r]*+$")

_WS = re.compile(r"[ \t\r\n]*+")
_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"')
#: A string's run before whatever stops it.
_OPEN_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?(?:[eE][+-]?[0-9]++)?")
_LITERAL = re.compile(r"true|false|null")
#: The characters a number or a literal can start with.
_SCALAR_FIRST = frozenset("-0123456789tfn")

#: The charges, derived from the work (plan 7 §3 BD): each unit's measured
#: time over the engine's time per step on texts no region holds (3.0-3.4
#: ns, the 1 MB pg-dump, TOML, OpenAPI and access-log texts with the
#: structure readers off), rounded up. Measured 2026-12-20: a line
#: classified 2.2 us; a libyaml compose 16-21 us, then 3.0 us an event (the
#: guard and the tree: flow, block, sequence, kubectl and Argo YAML all fit
#: it within 10 %; libyaml's own scan is a few ns a character); a JSON
#: start tried 15 us, plus 155-178 ns a scanner unit (a character read)
#: and 2.6 us a value it opens (``CALL_UNITS`` units); a node walked 2.5 us
#: (the key and value rules included); a string's content read again
#: 45-60 us before its own charge (a pass's fixed work: the trigger
#: searches).
LINE_STEPS = 640
COMPOSE_STEPS = 6_144
YAML_STEPS = 8
EVENT_STEPS = 1_024
JSON_ATTEMPT_STEPS = 4_800
JSON_STEPS = 64
CALL_UNITS = 16
NODE_STEPS = 768
DESCENT_STEPS = 16_384
#: A lent scalar's or comment's test for a word the line reader needs (a
#: character), and its read beyond the line reader's own charge.
LEND_TEST_STEPS = 1
LEND_STEPS = 512
#: Rule 3a's compositions of one run with values stood in, at most, and the
#: longest culprit lines it reads (past it, the run is split as at B3).
STAND_IN_ROUNDS = 4
CULPRIT_MAX = 8192
#: The type of a span the pass withholds: never a value rule 3a stands in.
WITHHELD = "WITHHELD"
#: Steps an atom-free character costs the yield test (``Regions._yields``).
YIELD_STEPS = 1


@dataclass(slots=True)
class Scalar:
    """A scalar's content span in the text, its enclosing quotes and block
    header left out, and its style: ``plain`` (a YAML plain scalar or a JSON
    number or literal), ``json`` (a JSON string), ``'`` and ``"`` (YAML
    quoted), ``|`` and ``>`` (YAML block)."""

    start: int
    end: int
    style: str


@dataclass(slots=True)
class Mapping:
    start: int
    end: int
    pairs: list = field(default_factory=list)


@dataclass(slots=True)
class Sequence:
    start: int
    end: int
    items: list = field(default_factory=list)


Node = Union[Scalar, Mapping, Sequence]
#: ``descend(content, shapes, budget) -> (spans, steps)``: the whole pass over
#: a string's content at the next depth.
Descend = Callable[[str, bool, int], "tuple[list[tuple[int, int, str]], int]"]
#: ``flat(content, budget) -> (spans, steps)``: the shapes and the line
#: reader over a text of its own (rule 3a's culprit read).
Flat = Callable[[str, int], "tuple[list[tuple[int, int, str]], int]"]


class _No(Exception):
    """No JSON value at this position."""


class _Deep(Exception):
    """Nesting past ``MAX_DEPTH`` at ``at``."""

    def __init__(self, at: int) -> None:
        self.at = at


class _TooDeep(yaml.YAMLError):
    """A YAML collection nested past ``MAX_DEPTH``, at the event before it."""

    def __init__(self, mark) -> None:
        super().__init__("too deep")
        self.problem_mark = mark


class _Spent(Exception):
    """The budget given to the readers is spent."""


# ------------------------------------------------------------------ decoding
_SIMPLE = {
    "n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "b": "\b",
    "f": "\f", "0": "\0", "a": "\a", "v": "\v", "e": "\x1b", " ": " ",
    "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029", "\t": "\t",
}  # fmt: skip
_HEX = {"x": 2, "u": 4, "U": 8}


def decode(raw: str) -> Optional[tuple[str, list[int]]]:
    """A JSON or YAML double-quoted string's content decoded, with the raw
    offset of each decoded character and of the end; None if an escape is
    not one of theirs."""
    out: list[str] = []
    offs: list[int] = []
    i, n = 0, len(raw)
    while True:
        j = raw.find("\\", i)
        if j < 0:
            j = n
        out.append(raw[i:j])
        offs.extend(range(i, j))
        if j == n:
            break
        c = raw[j + 1 : j + 2]
        if c in _SIMPLE and c:
            out.append(_SIMPLE[c])
            i = j + 2
        elif c in _HEX and c:
            k = _HEX[c]
            digits = raw[j + 2 : j + 2 + k]
            if len(digits) != k or not all(
                d in "0123456789abcdefABCDEF" for d in digits
            ):
                return None
            code = int(digits, 16)
            i = j + 2 + k
            low = raw[i + 2 : i + 6]
            if (
                c == "u"
                and 0xD800 <= code < 0xDC00
                and raw[i : i + 2] == "\\u"
                and len(low) == 4
                and all(d in "0123456789abcdefABCDEF" for d in low)
                and 0xDC00 <= int(low, 16) < 0xE000
            ):
                code = 0x10000 + ((code - 0xD800) << 10) + (int(low, 16) - 0xDC00)
                i += 6
            if code > 0x10FFFF:
                return None
            out.append(chr(code))
        else:
            return None
        offs.append(j)
    offs.append(n)
    return "".join(out), offs


# ------------------------------------------------------------------ JSON
class _Json:
    """One JSON value per start, each position's result kept: a value is
    context-free, so a position that failed (or parsed) once does so from
    any start, and no position is parsed twice."""

    __slots__ = ("s", "hi", "memo", "work", "limit", "reach", "done", "allowed")

    def __init__(self, s: str, hi: int, limit: int) -> None:
        self.s, self.hi, self.limit = s, hi, limit
        self.memo: dict[int, Optional[tuple[Node, int]]] = {}
        self.work = 0
        self.reach = 0  # the furthest character read
        self.done: list[Node] = []  # values parsed, in the order they ended
        self.allowed = 1 << 62  # the attempt's steps past its fixed charge

    def value(self, i: int, depth: int) -> tuple[Node, int]:
        got = self._v(i, depth)
        if got is None:
            raise _No
        return got

    def _v(self, i: int, depth: int) -> Optional[tuple[Node, int]]:
        """``value`` with a failure returned as None, not raised: a failing
        attempt is the common case (a log's `[`), and a raise per level is
        most of its time. The work, reach and memo are ``value``'s."""
        memo = self.memo
        hit = memo.get(i, memo)
        if hit is not memo:
            self.work += 1
            if hit is None:
                return None
            if hit[1] > self.reach:  # type: ignore[index]
                self.reach = hit[1]  # type: ignore[index]
            return hit  # type: ignore[return-value]
        self.work += CALL_UNITS
        if self.work > self.limit:
            raise _Spent
        if depth > MAX_DEPTH:
            raise _Deep(i)
        got = self._value(i, depth)
        memo[i] = got
        if got is not None:
            self.done.append(got[0])
        return got

    def outermost(self, since: int) -> list[Node]:
        """The values parsed since ``done[since]`` that no other one holds,
        in text order: a value ends after the values inside it."""
        out: list[Node] = []
        for node in reversed(self.done[since:]):
            if not out or node.end <= out[-1].start:
                out.append(node)
        return out[::-1]

    def _ws(self, i: int) -> int:
        if i < self.hi and self.s[i] not in " \t\r\n":
            end = i  # no blank: the common case, without the expression
        else:
            end = _WS.match(self.s, i, self.hi).end()  # type: ignore[union-attr]
            self.work += end - i
        if end >= self.reach:
            self.reach = end + 1
        return end

    def _token(self, regex: "re.Pattern[str]", i: int) -> int:
        """Where the token at ``i`` ends, or -1 when none is there."""
        m = regex.match(self.s, i, self.hi)
        if m is None:
            # Read up to the character that failed it: a string's whole
            # opening run (strings from distinct quotes never overlap).
            m = _OPEN_STRING.match(self.s, i, self.hi) if regex is _STRING else None
            end = min((m.end() if m else i) + 1, self.hi)
            self.work += end - i
            if end > self.reach:
                self.reach = end
            return -1
        end = m.end()
        self.work += end - i
        if end > self.reach:
            self.reach = end
        if self.work > self.limit:
            raise _Spent
        return end

    def _value(self, i: int, depth: int) -> Optional[tuple[Node, int]]:
        s, hi, i = self.s, self.hi, self._ws(i)
        c = s[i] if i < hi else ""
        if c == "{":
            node = Mapping(i, i)
            i = self._ws(i + 1)
            if s[i : i + 1] == "}":
                self.work += 1
                node.end = i + 1
                return node, i + 1
            while True:
                i = self._ws(i)
                end = self._token(_STRING, i)
                if end < 0:
                    return None
                key = Scalar(i + 1, end - 1, "json")
                i = self._ws(end)
                if s[i : i + 1] != ":":
                    return None
                got = self._v(i + 1, depth + 1)
                if got is None:
                    return None
                value, i = got
                node.pairs.append((key, value))
                i = self._ws(i)
                c = s[i : i + 1]
                self.work += 1
                if c == "}":
                    node.end = i + 1
                    return node, i + 1
                if c != "," or i >= hi:
                    return None
                i += 1
        if c == "[":
            seq = Sequence(i, i)
            i = self._ws(i + 1)
            if s[i : i + 1] == "]":
                self.work += 1
                seq.end = i + 1
                return seq, i + 1
            while True:
                got = self._v(i, depth + 1)
                if got is None:
                    return None
                item, i = got
                seq.items.append(item)
                i = self._ws(i)
                c = s[i : i + 1]
                self.work += 1
                if c == "]":
                    seq.end = i + 1
                    return seq, i + 1
                if c != "," or i >= hi:
                    return None
                i += 1
        if c == '"':
            end = self._token(_STRING, i)
            if end < 0:
                return None
            return Scalar(i + 1, end - 1, "json"), end
        if c in _SCALAR_FIRST:
            for regex in (_NUMBER, _LITERAL):
                m = regex.match(s, i, hi)
                if m is not None:
                    end = m.end()
                    self.work += end - i
                    if end > self.reach:
                        self.reach = end
                    return Scalar(i, end, "plain"), end
        return None


def _worth(node: Node) -> bool:
    """A JSON region: a mapping with a pair, or a list holding a string or
    a container."""
    if isinstance(node, Mapping):
        return bool(node.pairs)
    if isinstance(node, Sequence):
        return any(
            not isinstance(item, Scalar) or item.style == "json" for item in node.items
        )
    return False


# ------------------------------------------------------------------ YAML
def _yaml_tree(
    chunk: str, base: int, events: Optional[list[int]] = None, limit: int = -1
) -> list[Node]:
    """The documents of ``chunk`` as trees, built from the parse events the
    guard passes (one parse); positions are shifted by ``base``. ``events``
    counts the events read; past ``limit`` of them, ``_Spent``."""
    seen = events if events is not None else [0]
    docs: list[Node] = []
    stack: list[Node] = []
    keyed: list[bool] = []  # whether the open mapping waits for a value

    def add(node: Node) -> None:
        if not stack:
            docs.append(node)
            return
        top = stack[-1]
        if isinstance(top, Sequence):
            top.items.append(node)
        elif keyed[-1]:
            top.pairs[-1] = (top.pairs[-1][0], node)
            keyed[-1] = False
        else:
            top.pairs.append((node, None))
            keyed[-1] = True

    stream = guarded_events(chunk, MAX_DEPTH)
    ev = None
    while True:
        try:
            ev = next(stream, None)
        except YamlTooDeep:
            # Split at the refused collection, as at a parse error.
            raise _TooDeep(ev.end_mark if ev is not None else None) from None
        if ev is None:
            break
        seen[0] += 1
        if seen[0] == limit:
            raise _Spent(base)
        kind = type(ev)
        if kind is yaml.ScalarEvent:
            add(_scalar(chunk, ev, base))
        elif kind is yaml.MappingStartEvent or kind is yaml.SequenceStartEvent:
            a = base + ev.start_mark.index
            node: Node = (
                Mapping(a, a) if kind is yaml.MappingStartEvent else Sequence(a, a)
            )
            add(node)
            stack.append(node)
            keyed.append(False)
        elif kind is yaml.MappingEndEvent or kind is yaml.SequenceEndEvent:
            stack.pop().end = base + ev.end_mark.index
            keyed.pop()
    return docs


def _scalar(chunk: str, ev, base: int) -> Scalar:
    a, b = ev.start_mark.index, ev.end_mark.index
    style = ev.style or "plain"
    tag = _TAG.match(chunk, a, b)  # a node's tag is not its content
    if tag is not None:
        a = tag.end()
    if style in ("'", '"'):
        a, b = a + 1, b - 1
    elif style in ("|", ">"):
        nl = chunk.find("\n", a, b)
        a = b if nl < 0 else nl + 1
        while a < b and chunk[a] in " \t\r\n":
            a += 1
        while b > a and chunk[b - 1] in " \t\r\n":
            b -= 1
    return Scalar(base + a, base + b, style)


#: A YAML tag before a node's content (`!!str hunter2`).
_TAG = re.compile(r"![^\s]*+[ \t]++")


class Regions:
    """The regions of ``text`` (its stand-in ``stand``), in order, each with
    the spans its tree gives and the steps it cost: ``found`` holds
    ``(start, reach, spans, steps)``: where each attempt started and how far
    it read, failed attempts included (no spans).
    ``budget(pos)`` is what the cap leaves at ``pos`` for these readers
    before their own charge; once an attempt cannot be afforded, reading
    stops (``spent``): the pass withholds from there."""

    def __init__(
        self,
        text: str,
        stand: str,
        index: marks.AtomIndex,
        depth: int,
        descend: Descend,
        flat: Flat,
        budget: Callable[[int], int],
    ) -> None:
        self.text, self.index = text, index
        self.stand = _UNREADABLE.sub("_", stand)
        self.atoms = index.atoms
        self.depth, self.descend, self.budget = depth, descend, budget
        self.flat = flat
        self.found: list[tuple[int, int, list[tuple[int, int, str]], int]] = []
        self.total = 0
        self.lines = _lines(stand)
        self.spent = False
        self.spent_at = len(text)
        self.flowed = 0  # lines before it were in a multi-line flow attempt
        #: The extents of the regions that stand: every byte in one is read
        #: by the tree walker, but those it lends to the line reader.
        self.owned: list[tuple[int, int]] = []
        self._base = self.stand  # the stand-in before rule 3a stands any in
        self._kept: Optional[tuple] = None  # rule 3a's state kept for a split
        self._occ: Optional[tuple[list[int], list[int]]] = None  # ``may_read``
        #: Rule 3a's reads of line ranges, kept (``_culprits``): per range,
        #: its spans, their starts and the furthest end so far.
        self.culprit_reads: dict[tuple[int, int], tuple[list, list[int], list[int]]] = (
            {}
        )

    def may_read(self, a: int, b: int) -> bool:
        """``lines.may_read`` of the stand-in's ``[a, b)``, searched in the
        stand-in lower-cased once (the trigger words have no look-around, so
        a bounded search is the slice's)."""
        if self._occ is None:
            # Every trigger word's every place in the stand-in as first
            # built, found once. A value rule 3a stands in is a run of `1`
            # (no trigger letter), so it only removes places: one it meets
            # is not counted while it stands in.
            low = keys.lower(self._base)
            occ = []
            for w in _LEND_WORDS:
                n, at = len(w), low.find(w)
                while at >= 0:
                    occ.append((at, at + n))
                    at = low.find(w, at + 1)
            occ.sort()
            self._occ = [x for x, _ in occ], [y for _, y in occ]
        starts, ends = self._occ
        stood = self.stand is not self._base
        i = bisect.bisect_left(starts, a)
        while i < len(starts) and starts[i] < b:
            if ends[i] <= b and not (stood and self.index.holds(starts[i], ends[i])):
                return True
            i += 1
        return False

    def allow(self, pos: int, extra: int = 0) -> int:
        """Steps left at ``pos`` after ``extra`` more."""
        return self.budget(pos) - self.total - extra

    def _add(self, start: int, reach: int, spans: list, steps: int) -> None:
        """One attempt from ``start`` that read the text to ``reach``."""
        self.found.append((start, reach, spans, steps))
        self.total += steps

    # -- finding
    def read(self, upto: int) -> None:
        """Find and read every region starting before ``upto``."""
        try:
            self._read(upto)
        except _Spent as spent:
            self.spent, self.spent_at = True, spent.args[0]

    def _read(self, upto: int) -> None:
        lines, stand = self.lines, self.stand
        n, i, resume = len(lines), 0, -1
        while i < n and lines[i][0] < upto:
            a, b = lines[i]
            if resume < 0 and YAML_LINE.match(stand, a, b):
                j = i + 1
                while j < n and (
                    YAML_LINE.match(stand, *lines[j]) or _BLANK.match(stand, *lines[j])
                ):
                    j += 1
                while j - 1 > i and _BLANK.match(stand, *lines[j - 1]):
                    j -= 1
                if any(_OPENS.match(stand, *lines[k]) for k in range(i, j)):
                    left = self._yaml(i, j)
                    for lo, hi in _stretches(left):
                        self._json(lines[lo][0], lines[hi - 1][1], lines[hi - 1][1])
                    i = j
                    continue
            else:
                # A stretch of lines no YAML run takes, searched for JSON at
                # once; a region found in it may run on past it.
                j = i + 1
                while (
                    j < n
                    and lines[j][0] < upto
                    and not YAML_LINE.match(stand, *lines[j])
                ):
                    j += 1
            stop = lines[j - 1][1]
            end = self._json(max(a, resume), stop, len(stand), flow=i)
            if end > stop:
                k = _line_of(lines, end, j)
                i, resume = (k, end) if end < lines[k][1] else (k + 1, -1)
            else:
                i, resume = j, -1

    def _json(self, lo: int, stop: int, hi: int, flow: int = -1) -> int:
        """Search ``[lo, stop)`` for JSON value starts; a region may run on
        to ``hi``. With ``flow`` (the index of the line holding ``lo``), a
        line that opens with a flow collection that is not JSON is tried as
        one-line YAML. Returns where the search ended: past ``stop`` when a
        region ran past it."""
        stand, lines, at, k = self.stand, self.lines, lo, flow
        scanner = _Json(stand, hi, 0)
        while True:
            m = _BRACKET.search(stand, at, stop)
            if m is None:
                return max(at, stop)
            start = m.start()
            opens = False
            if flow >= 0:
                while lines[k][1] < start:
                    k += 1
                opens = _LEAD.match(stand, lines[k][0]).end() == start  # type: ignore[union-attr]
            if not JSON_START.match(stand, start) or (
                self.atoms and self._mark_opens(start)
            ):
                at = self._flow(k, start + 1) if opens else start + 1
                continue
            allowed = self.allow(start, JSON_ATTEMPT_STEPS)
            if allowed <= 0:
                raise _Spent(start)
            if self.atoms:
                self._limit(scanner, start, hi, allowed)
            else:  # ``_limit`` with no atom ahead
                scanner.limit = scanner.work + allowed // JSON_STEPS
                scanner.allowed = allowed
            before, scanner.reach = scanner.work, start + 1
            at, parsed = start + 1, len(scanner.done)
            try:
                got = scanner._v(start, 0)
            except _Spent:
                raise _Spent(start) from None
            except _Deep as deep:
                # The values parsed before the deep one are read; the search
                # goes on past it, so no character is in more than one such
                # attempt.
                at = max(at, deep.at)
                read = [n for n in scanner.outermost(parsed) if _worth(n)]
                if read:
                    self._json_region(
                        start,
                        scanner.reach,
                        read,
                        self._json_steps(start, scanner, before),
                    )
                    continue
                self._attempt(start, scanner, before)
                at = self._flow(k, at) if opens else at
                continue
            if got is None:
                # The yield test and the failed attempt are one entry.
                yields, steps = self._yield_test(start, scanner.reach)
                self._attempt(start, scanner, before, steps)
                new = self._stop_culprits(start, scanner.reach - 1) if yields else []
                if new:
                    ended = self._json_stood_in(start, scanner, hi, new)
                    if ended is not None:
                        at = ended
                        if at > stop:
                            return at
                        continue
                at = self._flow(k, at) if opens else at
                continue
            node, end = got
            if not _worth(node):
                self._attempt(start, scanner, before)
                at = self._flow(k, at) if opens else at
                continue
            self._json_region(
                start, scanner.reach, [node], self._json_steps(start, scanner, before)
            )
            at = end
            if at > stop:
                return at

    def _mark_opens(self, start: int) -> bool:
        """S-M4: a written mark first in a `[` (its stand-in a run of `1`, a
        number to the scanner) opens no JSON list: pass 1 and pass 2 must
        not differ on a value a mark wrote."""
        if self.stand[start] != "[" or not self.atoms:
            return False
        j = _WS.match(self.stand, start + 1).end()  # type: ignore[union-attr]
        return j < len(self.stand) and not self.index.free(j, j + 1)

    def _flow(self, k: int, at: int) -> int:
        """Line ``k`` opens with a flow collection that is no JSON region:
        it is composed as one-line YAML when it may hold a key or a string
        (``_FLOW_WORTH``; a list of plain words, a TOML or INI section,
        holds neither); failing that, once more over the lines up to the one
        its brackets close on (a `pprint`ed dict, a JS object, JSON with a
        trailing comma), each line in at most one such attempt. Where the
        search goes on."""
        lines, stand = self.lines, self.stand
        a, b = lines[k]
        # A line that cannot yield alone may still open a collection that
        # can: it is tried over its lines.
        if _FLOW_WORTH.search(stand, a, b) and not self._yaml(k, k + 1, idle=[k]):
            return b
        if k < self.flowed:
            return at
        m = _closing(stand, lines, k)
        self.flowed = m
        if k + 1 < m < len(lines) and _FLOW_WORTH.search(stand, a, lines[m - 1][1]):
            if not self._once(k, m):
                return lines[m - 1][1]
        return at

    def _attempt(self, start: int, scanner: _Json, before: int, extra: int = 0) -> None:
        self._add(
            start, scanner.reach, [], extra + self._json_steps(start, scanner, before)
        )

    def _limit(self, scanner: _Json, start: int, hi: int, allowed: int) -> None:
        """Where an attempt from ``start`` stops: its charge (``_json_steps``)
        counts no atom, so the scanner may read the atoms ahead on top of
        what ``allowed`` buys; the charge itself is held to it after."""
        atoms = (hi - start) - self._free(start, hi) if self.atoms else 0
        scanner.limit = scanner.work + allowed // JSON_STEPS + atoms
        scanner.allowed = allowed

    def _json_steps(self, start: int, scanner: _Json, before: int) -> int:
        """An attempt's charge: the characters the scanner read, less the
        atoms in what it read (an atom is charged nothing, rule 5). Past
        what the attempt was allowed, the pass is spent: a scanner limit
        counting atoms would stop pass 2 before pass 1 (rule 5)."""
        work = scanner.work - before
        if self.atoms:
            work -= scanner.reach - start - self._free(start, scanner.reach)
        work = JSON_STEPS * max(work, 0)
        if work > scanner.allowed:
            raise _Spent(start)
        return JSON_ATTEMPT_STEPS + work

    def _yaml(self, i: int, j: int, idle: Optional[list[int]] = None) -> list[int]:
        """Compose lines ``[i, j)``; on an error at line k, the lines before
        k are composed once more, line k is left, and the lines after it are
        composed as blocks, each once, a block ending before a line no more
        indented than line ``i`` or less indented than its own first: each
        line is composed at most three times.
        Returns the lines no region took; ``idle`` (none) when nothing in
        the lines can yield."""
        if not LIBYAML:
            return list(range(i, j))
        lines, stand = self.lines, self.stand
        a, b = lines[i][0], lines[j - 1][1]
        if not self._yields(a, b):
            # Nothing in the run can yield: neither composed nor searched for
            # JSON, on any pass (rule 5: a pass where a shape stood in the
            # only trigger reads no more than one where it did not).
            return [] if idle is None else idle
        try:
            docs = self._compose(a, b)
        except UnboundedYaml as refused:
            # An anchor or alias is refused (an alias bomb), but one a key the
            # line reader reads holds as its value (`password: &Brk9xQ`) is a
            # value: rule 3a stands it in, as it does a breaking value.
            if not isinstance(refused, YamlAliasFound):
                return list(range(i, j))
            first: yaml.YAMLError = refused
        except yaml.YAMLError as broken:
            first = broken
        else:
            left: list[int] = []
            self._composed(a, b, docs, i, j, left)
            return left
        err = self._stood_in(i, j, first)
        if err is None:
            return []
        if isinstance(err, UnboundedYaml):
            return list(range(i, j))  # refused still: the run is left whole
        stand = self.stand  # the split reads the text as stood in
        mark = getattr(err, "problem_mark", None) or getattr(err, "context_mark", None)
        bad = _line_of(lines, a + mark.index, i) if mark is not None else j - 1
        bad = min(max(bad, i), j - 1)
        left = self._once(i, bad) if bad > i else []
        left.append(bad)
        base = _indent(stand, *lines[i])
        k = bad + 1
        while k < j:
            m, own = k + 1, _indent(stand, *lines[k])
            while m < j and (
                _BLANK.match(stand, *lines[m])
                or base < _indent(stand, *lines[m]) >= own
            ):
                m += 1
            left.extend(self._once(k, m))
            k = m
        return left

    def _quiet(self, i: int, j: int, at: list[int]) -> list[tuple[int, int, str]]:
        """Rule 3a by region (M5): on each line of ``[i, j)`` holding an error
        mark, the value a YAML key the key rule does not read holds, when the
        mark is in it and it holds no word or escape a reader needs (so no
        read of it is lost): stood in, never a span."""
        lines, stand, out = self.lines, self.stand, []
        if _SECRET_KIND.search(stand, lines[i][0], lines[j - 1][1]) is None:
            return out  # only a k8s Secret's data is secret by its region
        for p in at:
            k = _line_of(lines, p, i)
            if not i <= k < j:
                continue
            la, lb = lines[k]
            m = _KEY_VALUE.match(stand, la, lb)
            if m is None or key_info(m.group(1).strip("\"'")) is not None:
                continue  # a key the rule reads: the culprit read judged it
            vs, ve = m.end(), lb
            while ve > vs and stand[ve - 1] in " \t\r\n":
                ve -= 1
            if not vs <= p < ve or self.index.holds(vs, ve):
                continue
            chunk = stand[vs:ve]
            if "\\" in chunk or line_reader.may_read(keys.lower(chunk)):
                continue
            steps = YIELD_STEPS * (ve - vs)
            if self.allow(vs, steps) <= 0:
                raise _Spent(vs)
            self._add(vs, vs, [], steps)
            out.append((vs, ve, ""))
        return sorted(set(out))

    def _culprits(self, lo: int, hi: int, at: list[int]) -> list[tuple[int, int, str]]:
        """Rule 3a's values: every reader's spans (shapes, the line reader)
        over ``text[lo:hi]`` read as a text of its own, those holding a
        position of ``at`` (``start <= p < end``) and no written mark,
        charged as the reading they are."""
        if hi - lo > CULPRIT_MAX:
            return []  # rule 3a reads config-shaped lines, not a megabyte line
        read = self.culprit_reads.get((lo, hi))
        if read is None:  # each line range is read once, however many fail
            allowed = self.allow(lo)
            got, steps = self.flat(self.text[lo:hi], allowed)
            if steps > allowed:
                raise _Spent(lo)  # the read stopped at the budget: fail closed
            self._add(lo, lo, [], steps)
            found = sorted(
                (lo + x, lo + y, kind) for x, y, kind in got if kind != WITHHELD
            )
            reach, far = [], 0
            for _, y, _ in found:
                far = max(far, y)
                reach.append(far)
            read = found, [x for x, _, _ in found], reach
            self.culprit_reads[(lo, hi)] = read
        # The spans holding a position are found by a bisect, not a walk of
        # every span of the range per attempt.
        found, starts, reach = read
        if len(at) == 1:  # a scan's stop: most hold no span
            i = bisect.bisect_right(starts, at[0]) - 1
            if i < 0 or reach[i] <= at[0]:
                return []
        out = set()
        for p in at:
            i = bisect.bisect_right(starts, p) - 1
            while i >= 0 and reach[i] > p:
                x, y, kind = found[i]
                if y > p and not self.index.holds(x, y):
                    out.add((x, y, kind))
                i -= 1
        return sorted(out)

    def _stand(self, new: list[tuple[int, int, str]]) -> None:
        """Stand ``new`` in, as written marks are."""
        stand = self.stand
        for x, y, _ in new:
            stand = stand[:x] + "1" * (y - x) + stand[y:]
        self.stand = stand
        self.atoms = sorted(set(self.atoms) | {(x, y) for x, y, _ in new})
        self.index = marks.AtomIndex(self.atoms)

    def _stood_in(
        self, i: int, j: int, err: yaml.YAMLError
    ) -> Optional[yaml.YAMLError]:
        """Rule 3a (D17): the lines ``[i, j)`` failed to compose. Every
        reader reads the line holding each of the error's marks and the line
        before it (``_culprits``); each value it finds holding a mark is
        stood in, as a written mark is, and the lines composed again;
        repeated while each failure gives a new value. When a composition
        succeeds it is the region, the stood-in values its spans, and None
        is returned. When a failure gives no new value, the values stood in
        so far are spans and stay stood in, and the last error is returned:
        the run is split there, as at B3, on the text as stood in (pass 2
        reads it so). Past ``STAND_IN_ROUNDS`` the pass fails closed as one
        past its budget does: from the run's first line to the text's end
        is withheld. A last error that is a refusal (an anchor or alias no
        value holds) leaves the run whole, so nothing stays stood in.

        S-M5: when no reader's value holds the mark and the run holds a k8s
        Secret's kind, the value of the key on the mark's line is stood in
        without a span (``_quiet``), in no counted round; the walk reads it
        as text. If the run still fails, it is undone and the run split as
        it was before it (``_unquiet``); past the counted rounds the pass fails
        closed as without it."""
        lines, a, b = self.lines, self.lines[i][0], self.lines[j - 1][1]
        saved = original = self.stand, self.index, self.atoms
        held: list[tuple[int, int, str]] = []
        # S-M5: values stood in without a span, the error they answered and
        # the values held then (what the run is split with if they fail).
        quiet: list[tuple[int, int, str]] = []
        unanswered: tuple = ()
        first, rounds = err, 0
        try:
            while True:
                if rounds == STAND_IN_ROUNDS:
                    raise _Spent(a)  # fails closed, a quiet value in or not
                at = [
                    a + m.index
                    for m in (
                        getattr(err, "problem_mark", None),
                        getattr(err, "context_mark", None),
                    )
                    if m is not None and a + m.index < b
                ]
                culprit = sorted(
                    {
                        x
                        for p in at
                        for x in (_line_of(lines, p, i) - 1, _line_of(lines, p, i))
                    }
                    & set(range(i, j))
                )
                new: list[tuple[int, int, str]] = []
                for lo, hi in _stretches(culprit):  # adjacent lines read together
                    new.extend(self._culprits(lines[lo][0], lines[hi - 1][1], at))
                if new:
                    rounds += 1
                    held.extend(new)
                elif quiet:
                    return self._unquiet(a, unanswered, original)
                elif isinstance(err, UnboundedYaml):
                    return self._split_at(a, err, held)  # a refusal: left whole
                else:
                    # No reader's value holds the mark: in a k8s Secret, the
                    # value its key holds is stood in without a span and the
                    # region decides; this round is not counted.
                    new = quiet = self._quiet(i, j, at)
                    if not quiet:
                        return self._split_at(a, err, held)
                    unanswered = (err, list(held))
                self._stand(new)
                try:
                    docs = self._compose(a, b)
                except YamlAliasFound as again:
                    err = again  # another anchor: its own round
                    continue
                except UnboundedYaml:
                    if quiet:
                        return self._unquiet(a, unanswered, original)
                    return first
                except yaml.YAMLError as again:
                    err = again
                    continue
                if not any(not isinstance(n, Scalar) for n in docs):
                    if quiet:
                        return self._unquiet(a, unanswered, original)
                    return first
                self.owned.append((a, b))
                if quiet:
                    # A value stood in quietly is read as text by the walk.
                    gone = {(x, y) for x, y, _ in quiet}
                    self.atoms = [x for x in self.atoms if x not in gone]
                    self.index = marks.AtomIndex(self.atoms)
                self._region(a, b, docs, 0, comments=True, held=held)
                return None
        finally:
            self.stand, self.index, self.atoms = self._kept or saved
            self._kept = None

    def _unquiet(self, a: int, unanswered: tuple, original: tuple):
        """The values stood in quietly did not make the run compose: undone,
        and the run split as it was before them."""
        err, held = unanswered
        self.stand, self.index, self.atoms = original
        if held:
            self._stand(held)
        return self._split_at(a, err, held)

    def _split_at(self, a: int, err, held: list):
        """Rule 3a gives no new value: the values stood in so far are spans
        and stay stood in for the split, and the last error is returned. A
        refusal leaves nothing stood in."""
        if held and not isinstance(err, UnboundedYaml):
            self._add(a, a, list(held), 0)
            self._kept = self.stand, self.index, self.atoms
        return err

    def _json_stood_in(
        self, start: int, scanner: "_Json", hi: int, new: list
    ) -> Optional[int]:
        """Rule 3a for a JSON value that failed where the scanner stopped:
        every reader's values on that line and the line before holding the
        stop (``new``, ``_stop_culprits``) are stood in and the value scanned
        again from ``start``, while each failure gives a new value
        (``STAND_IN_ROUNDS`` at most). Where the region ends, or None."""
        stop = scanner.reach - 1
        saved = self.stand, self.index, self.atoms
        held: list[tuple[int, int, str]] = []
        try:
            for round_ in range(STAND_IN_ROUNDS):
                if round_:
                    new = self._stop_culprits(start, stop)
                    if not new:
                        return None
                held.extend(new)
                self._stand(new)
                allowed = self.allow(start, JSON_ATTEMPT_STEPS)
                if allowed <= 0:
                    raise _Spent(start)
                again = _Json(self.stand, hi, 0)
                self._limit(again, start, hi, allowed)
                again.reach = start + 1
                try:
                    node, end = again.value(start, 0)
                except _No:
                    self._attempt(start, again, 0)
                    stop = again.reach - 1
                    continue
                except (_Deep, _Spent):
                    self._attempt(start, again, 0)
                    return None
                if not _worth(node):
                    self._attempt(start, again, 0)  # the re-scan is read work
                    return None
                self.owned.append((node.start, node.end))
                self._region(
                    start,
                    again.reach,
                    [node],
                    self._json_steps(start, again, 0),
                    held=held,
                )
                return end
            raise _Spent(start)
        finally:
            self.stand, self.index, self.atoms = saved

    def _stop_culprits(self, start: int, stop: int) -> list[tuple[int, int, str]]:
        """Rule 3a's values holding a JSON scan's ``stop``, on its line and
        the line before when the value started there."""
        lines = self.lines
        k = _line_of(lines, stop, 0) if len(lines) > 1 else 0
        a, b = lines[k]
        if b - a > CULPRIT_MAX:
            return []  # as ``_culprits``: a line past its bound is not read
        lo = lines[k - 1][0] if k and lines[k - 1][1] >= start else a
        read = self.culprit_reads.get((lo, b))
        if read is not None:  # read before: most stops are held by no span
            _, starts, reach = read
            i = bisect.bisect_right(starts, stop) - 1
            if i < 0 or reach[i] <= stop:
                return []
        return self._culprits(lo, b, [stop])

    def _compose(self, a: int, b: int) -> list:
        """The documents of ``stand[a:b]``, charged whether or not it parses."""
        steps = COMPOSE_STEPS + YAML_STEPS * self._free(a, b)
        allowed = self.allow(a, steps)
        if allowed <= 0:
            raise _Spent(a)
        events = [0]
        try:
            return _yaml_tree(self.stand[a:b], a, events, allowed // EVENT_STEPS + 1)
        except (ValueError, RecursionError) as err:  # pragma: no cover - guarded
            raise UnboundedYaml from err
        finally:
            self._add(a, b, [], steps + EVENT_STEPS * events[0])

    def _once(self, i: int, j: int) -> list[int]:
        """Compose lines ``[i, j)`` with no further split."""
        a, b = self.lines[i][0], self.lines[j - 1][1]
        if not self._yields(a, b):
            return []
        try:
            docs = self._compose(a, b)
        except yaml.YAMLError:
            return list(range(i, j))
        left: list[int] = []
        self._composed(a, b, docs, i, j, left)
        return left

    def _composed(self, a: int, b: int, docs: list, i: int, j: int, left: list) -> None:
        if any(not isinstance(n, Scalar) for n in docs):
            self.owned.append((a, b))
            self._region(a, b, docs, 0, comments=True)
        else:
            left.extend(range(i, j))

    def _free(self, a: int, b: int) -> int:
        return self.index.free(a, b)

    def _yields(self, a: int, b: int) -> bool:
        yields, steps = self._yield_test(a, b)
        self._add(a, b, [], steps)
        return yields

    def _yield_test(self, a: int, b: int) -> tuple[bool, int]:
        """Whether a region in ``[a, b)`` can yield a span (q5): only under a
        key the key rule reads (a pair's name and a Secret's `kind`
        included), which holds one of its trigger words, or through an
        escape that may decode into one (a backslash). Tested on the
        stand-in, so a written mark holds none; charged as a reading of the
        bytes, which it is."""
        steps = YIELD_STEPS * self._free(a, b)
        if self.allow(a, steps) <= 0:
            raise _Spent(a)
        return self.stand.find("\\", a, b) >= 0 or self.may_read(a, b), steps

    # -- reading
    def _json_region(self, start: int, reach: int, nodes: list, steps: int) -> None:
        """A JSON region is walked only when it can yield (q5); either way it
        is a region."""
        self.owned.extend((n.start, n.end) for n in nodes)
        if self._yields(start, reach):
            self._region(start, reach, nodes, steps)
        else:
            self._add(start, reach, [], steps)

    def _region(
        self,
        start: int,
        reach: int,
        nodes: list,
        steps: int,
        comments: bool = False,
        held: tuple = (),
    ) -> None:
        walker = _Walker(self, start, self.allow(start, steps))
        walker.spans.extend(held)
        for node in nodes:
            walker.walk(node)
        if comments:
            walker.comments(start, reach, nodes)
        self._add(start, reach, walker.spans, steps + walker.steps)


#: Around a plain YAML value, what is not the value: after a double-quoted
#: key, a JSON member's trailing comma (``"Secrets": null,``: a
#: pretty-printed JSON line read as YAML); then an escaped quote pair
#: (``\"<DB_PASS>\"``: text from a string that was not decoded).
_SEPARATOR = re.compile(r",[ \t]*+$")
_ESCAPED_QUOTES = re.compile(r"""\\(["'])(.*)\\\1""", re.S)


def _unwrapped(text: str, node: Scalar, member: bool) -> Scalar:
    """A plain value without the separator and escaped quotes around it."""
    if node.style != "plain":
        return node
    start, end = node.start, node.end
    sep = _SEPARATOR.search(text, start, end) if member else None
    if sep is not None:
        end = sep.start()
    m = _ESCAPED_QUOTES.fullmatch(text, start, end)
    if m is not None:
        start, end = m.start(2), m.end(2)
    return (
        node if (start, end) == (node.start, node.end) else Scalar(start, end, "plain")
    )


#: What the parsers never see as written, each shown as one `_`: a character
#: libyaml's reader refuses (a C0 or C1 control, DEL, a lone surrogate: an
#: ANSI colour code would otherwise refuse its whole run), and a line break
#: other than `\n` (NEL, LS, PS, a lone CR), so a parser's line is a line of
#: ``_lines``. Values are read from the source text, so a span keeps them.
_UNREADABLE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff]"
    r"|\r(?!\n)"
)


_OPENS_ANY = re.compile(rf"(?m)^{_OPENS.pattern}")


def may_hold_region(stand: str) -> bool:
    """Whether ``Regions`` can find a region in ``stand``: a JSON value or a
    flow collection opens on a bracket, and a YAML run is composed only when
    one of its lines opens a key or a list item."""
    return _BRACKET.search(stand) is not None or _OPENS_ANY.search(stand) is not None


#: A flow indicator, with the quoted run (across lines) that follows it:
#: a quote opens a string only where a scalar starts, and the brackets in a
#: string are text. A quote with no close is passed over: each kind fails
#: so at most once, as every earlier one pairs.
_FLOW_TOKEN = re.compile(
    r"""[\[{,:][ \t\r\n]*+(?:"(?:[^"\\]|\\.)*+"|'(?:[^']|'')*+')?|[\]}]"""
)


def _closing(stand: str, lines: list[tuple[int, int]], k: int) -> int:
    """One past the line on which the brackets opened on line ``k`` close;
    ``len(lines)`` when they never do."""
    depth = 0
    for m in _FLOW_TOKEN.finditer(stand, lines[k][0]):
        c = m.group()[0]
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth <= 0:
                return _line_of(lines, m.start(), k) + 1
    return len(lines)


def _lines(text: str) -> list[tuple[int, int]]:
    """Each line as ``(start, end)``, its line break left out."""
    out, at = [], 0
    for line in text.split("\n"):
        out.append((at, at + len(line)))
        at += len(line) + 1
    return out


def _line_of(lines: list[tuple[int, int]], at: int, least: int) -> int:
    """The line at or after ``least`` holding ``at`` (its line break counts
    as its own)."""
    return bisect.bisect_left(
        lines, at, least, max(len(lines) - 1, least), key=_line_end
    )


def _line_end(line: tuple[int, int]) -> int:
    return line[1]


def _indent(text: str, a: int, b: int) -> int:
    """The blanks a line starts with."""
    return len(text[a:b]) - len(text[a:b].lstrip(" \t"))


#: The line reader's trigger words (``Regions.may_read``).
_LEND_WORDS = keys.TRIGGER_WORDS + line_reader.EXTRA_TRIGGERS


#: Where a YAML comment may start: `#` at a line start or after a blank.
_HASH = re.compile(r"(?:^|(?<=[ \t]))#", re.MULTILINE)


def _scalars(nodes: list):
    """Every scalar's extent in ``nodes``, keys included."""
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, Scalar):
            yield node.start, node.end
        elif isinstance(node, Mapping):
            for k, v in node.pairs:
                stack.append(k)
                if v is not None:
                    stack.append(v)
        elif isinstance(node, Sequence):
            stack.extend(node.items)


def _stretches(indices: list[int]) -> list[tuple[int, int]]:
    """Consecutive runs of ``indices`` as ``(first, last + 1)``."""
    out: list[tuple[int, int]] = []
    for k in indices:
        if out and out[-1][1] == k:
            out[-1] = (out[-1][0], k + 1)
        else:
            out.append((k, k + 1))
    return out


class _Walker:
    """One region's tree, read once."""

    def __init__(self, regions: Regions, start: int, limit: int) -> None:
        self.r = regions
        self.spans: list[tuple[int, int, str]] = []
        self.steps = 0
        self.start = start
        self.limit = limit  # past it, the budget is spent mid-walk

    def charge(self, steps: int) -> None:
        self.steps += steps
        if self.steps > self.limit:
            raise _Spent(self.start)

    def source(self, node: Scalar) -> str:
        return self.r.text[node.start : node.end]

    def _holds_atom(self, node: Scalar) -> bool:
        return self.r.index.holds(node.start, node.end)

    def key(self, node: Node) -> Optional[str]:
        """A key's text, decoded; None for a key that is not a scalar or
        holds a written mark (rule 1)."""
        if not isinstance(node, Scalar) or node.start >= node.end:
            return None
        if self._holds_atom(node):
            return None
        src = self.source(node)
        if node.style in ("json", '"') and "\\" in src and "\n" not in src:
            got = decode(src)
            return got[0] if got else src
        return src

    def walk(self, node: Node) -> None:
        self.charge(NODE_STEPS)
        if isinstance(node, Mapping):
            self._mapping(node)
        elif isinstance(node, Sequence):
            for item in node.items:
                self.walk(item)
        else:
            self._string(node)

    def _mapping(self, node: Mapping) -> None:
        named: dict[str, Node] = {}
        for k, v in node.pairs:
            self.charge(NODE_STEPS)  # the pair, charged before it is read
            name = self.key(k)
            if name is not None:
                named.setdefault(name.lower() if name.isascii() else name, v)
        done: set[int] = set()
        kind = named.get("kind")
        secret = isinstance(kind, Scalar) and self.source(kind) == "Secret"
        for nk in NAME_KEYS:
            name_node = named.get(nk)
            if isinstance(name_node, Scalar):
                for vk in VALUE_KEYS:
                    value = named.get(vk)
                    info = key_info(self.key(name_node))
                    if (
                        value is not None
                        and info is not None
                        and not isinstance(value, Mapping)
                    ):
                        self.value(value, info)
                        done.add(id(value))
        for k, v in node.pairs:
            if id(v) in done:
                continue
            name = self.key(k)
            if secret and name in SECRET_DATA and isinstance(v, Mapping):
                self._secret_data(v)
                continue
            info = key_info(name) if name not in (None, VERDICT) else None
            if info is not None and not isinstance(v, Mapping):
                said = words(name)  # type: ignore[arg-type]
                if said == ["secrets"] and self._is(v, INHERIT):
                    continue
                names = bool(said) and said[-1] in NAME_LISTS
                self.value(v, info, isinstance(k, Scalar) and k.style == '"', names)
            else:
                self.walk(v)

    def _secret_data(self, node: Mapping) -> None:
        for k, v in node.pairs:
            self.charge(NODE_STEPS)
            name = self.key(k)
            info = key_info(name) if name is not None else None
            # No public word is a key the rule reads (a test pins it), so a
            # public word never overrides the key rule.
            public = (
                name is not None and name.rsplit(".", 1)[-1].lower() in PUBLIC_IN_SECRET
            )
            if not isinstance(v, Scalar) or public:
                self.walk(v)
                continue
            self.value(v, info or Key("SECRET"))

    def _is(self, node: Node, word: str) -> bool:
        return (
            isinstance(node, Scalar)
            and node.style == "plain"
            and self.source(node) == word
        )

    def value(
        self, node: Node, info: Key, member: bool = False, names: bool = False
    ) -> None:
        """The value under a key naming a secret: a scalar is judged whole;
        each element of a list is a value; a mapping is walked."""
        self.charge(NODE_STEPS)
        if not isinstance(node, Scalar):
            # A list or mapping written as a whole mark-like text (`[FILTERED]`)
            # is judged by its text, as it is unparsed (rule 3).
            src = self.r.text[node.start : node.end].strip()
            self.charge(self.r.index.free(node.start, node.end))
            if values.exempt(src):
                return
            if isinstance(node, Mapping):
                self.walk(node)
                return
            for item in node.items:
                if (
                    names
                    and isinstance(item, Scalar)
                    and item.style == "plain"
                    and _NAME.fullmatch(self.source(item))
                ):
                    self.charge(NODE_STEPS)
                    continue  # a list under `secrets` names secrets
                self.value(item, info)
            return
        node = _unwrapped(self.r.text, node, member)
        if node.start == node.end and node.style == "plain":
            # S-L6b: `key: #x9`: libyaml reads a comment and an empty value;
            # the text glued after the `#` is the value, as the line reader
            # reads it (the `#` is the comment's mark, a delimiter).
            glued = _GLUED_HASH.match(self.r.text, node.start)
            if glued is not None:
                node = Scalar(glued.start(1), glued.end(1), "plain")
        src = self.source(node)
        self.charge(self.r.index.free(node.start, node.end))
        lead = marks.WRITTEN_RE.match(src)
        if lead is not None or values.exempt(src, path_guard=info.path_guard):
            return  # R13: a value that starts with a written mark is that mark
        for a, b in marks.runs(self.r.atoms, node.start, node.end):
            piece = self.r.text[a:b]
            stripped = piece.strip()
            if stripped:
                a += len(piece) - len(piece.lstrip())
                self.spans.append((a, a + len(stripped), info.type))

    def lend(self, a: int, b: int) -> None:
        """The line reader over ``text[a:b]`` as a text of its own (a lent
        scalar's content or a comment), when its stand-in holds a word that
        can make it find a span."""
        self.charge(LEND_TEST_STEPS * self.r.index.free(a, b))
        if not self.r.may_read(a, b):
            return
        content = self.r.text[a:b]
        if content and "<" not in content and "[" not in content:
            skipped = line_reader.cannot_yield(content)
            if skipped:
                self.charge(LEND_STEPS + skipped)
                return
        found, steps = line_reader.read_text(content, marks.atoms(content))
        self.charge(LEND_STEPS + steps)
        self.spans.extend((a + s, a + e, kind) for s, e, kind in found)

    def comments(self, a: int, b: int, nodes: list) -> None:
        """The comments of a YAML region (libyaml drops them): ``#`` at a
        line start or after a blank, outside every scalar, to the line end,
        each lent to the line reader."""
        text = self.r.text
        hit = _HASH.search(text, a, b)
        if hit is None:
            return
        scalars = sorted(_scalars(nodes))
        starts = [s for s, _ in scalars]
        while hit is not None:
            at = hit.end() - 1
            k = bisect.bisect_right(starts, at) - 1
            end = text.find("\n", at, b)
            end = b if end < 0 else end
            if k < 0 or scalars[k][1] <= at:
                self.lend(at, end)
            hit = _HASH.search(text, end, b)

    def _string(self, node: Scalar) -> None:
        """A string's content read again as text, when it may hold a region
        or holds escapes; any other scalar no key reads is lent to the line
        reader."""
        if node.style not in ("json", '"', "'", "|", ">") or self.r.depth >= DESCENT:
            self.lend(node.start, node.end)
            return
        start = node.start
        if node.style in ("|", ">"):
            # A block's content from its first line's start: its lines keep
            # the indentation they share.
            start = self.r.text.rfind("\n", 0, start) + 1
        src = self.r.text[start : node.end]
        offs: Optional[list[int]] = None
        content = src
        if node.style in ("json", '"') and "\\" in src and "\n" not in src:
            got = decode(src)
            if got is not None:
                content, offs = got
        # Judged on the stand-in: a written mark's bracket opens nothing.
        stood = self.r.stand[start : node.end]
        if (
            offs is None
            and node.style not in ("|", ">")
            and not any(c in stood for c in "{[\n")
        ):
            self.lend(node.start, node.end)
            return
        allowed = self.r.allow(self.start, self.steps)
        found, steps = self.r.descend(content, offs is not None, allowed)
        self.charge(steps)
        for a, b, kind in found:
            if offs is not None:
                a, b = offs[a], offs[b]
            self.spans.append((start + a, start + b, kind))
