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

import base64
import bisect
import json
import re
from dataclasses import dataclass, field
from itertools import accumulate
from typing import Callable, Collection, Optional, Union

import yaml

from faultmaven.infrastructure.security.secrets import (
    clock,
    code,
    commands,
    forms,
    keys,
    marks,
    values,
)
from faultmaven.infrastructure.security.secrets import lines as line_reader
from faultmaven.infrastructure.security.secrets.keys import Key, key_info, words
from faultmaven.infrastructure.security.secrets.network import NETWORK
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
#: The connection's own words, as the last word of such a key (`DB_HOST`).
PUBLIC_WORDS = frozenset("host port database dbname user region endpoint".split())
#: The data mappings of a k8s Secret.
SECRET_DATA = ("data", "stringData")
#: An ExternalSecret's entry: the key its value goes under, beside where the
#: value is.
STORE_KEYS = ("secretKey",)
STORE_REF = "remoteref"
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
#: A list item that is one plain or quoted scalar, valid in any list.
_PLAIN_ITEM = re.compile(
    r""" *+-[ ]++(?:"[^"\\\n]*+"|'[^'\n]*+'|(?:\w|[./$+=~]|-(?=[\w-]))(?:[^\n:#]|:(?=\S))*+)[ \r]*+$""",
    re.MULTILINE,
)
#: A line that is YAML by its flow collection alone.
FLOW_LINE = re.compile(rf"[ \t]*+(?:-[ \t]++)?(?:{_KEY}[ \t]*+:[ \t]++)?[\[{{]")
#: Where a JSON value may start: an object opening on a key or its end, a
#: list on a value or its end. A `[` glued after a word or a closing bracket
#: is a subscript (`os.environ["K"]`), not a list.
JSON_START = re.compile(
    r'\{(?=[ \t\r\n]*+["}])|(?<![\w\])])\[(?=[ \t\r\n]*+["{\[\]0-9tfn-])'
)
_BRACKET = re.compile(r"[\[{]")
#: The same, less a `[` that opens neither JSON nor a line's flow collection.
#: One with only blanks after it may: a search ends with its lines, and what the
#: bracket holds may be on the next.
_MAY_START = re.compile(
    r"(?m:^[ \t]*+\[)|\{" r'|(?<![\w\])])\[(?=[ \t\r\n]*+(?:["{\[\]0-9tfn-]|\Z))'
)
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
#: A run of blank lines, each with its line break.
_BLANK_LINES = re.compile(r"(?:[ \t\r]*+\n)++")

_WS = re.compile(r"[ \t\r\n]*+")
#: A one-line list holding no collection, string or pair.
_BARE_LIST = re.compile(r"""\[[^\[\]{}"':\n]*+\]""")
#: Opening brackets with only blanks between them, more than any start may
#: nest: the depth bound, the start itself and one more.
_OPENERS = re.compile(rf"(?:[\[{{][ \t\r\n]*+){{{MAX_DEPTH + 2},}}+")
_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"')
#: A string's run before whatever stops it.
_OPEN_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?(?:[eE][+-]?[0-9]++)?")
#: A list of numbers alone (``Numbers``).
_NUMBERS = re.compile(
    rf"\[[ \t\r\n]*+{_NUMBER.pattern}"
    rf"(?:[ \t\r\n]*+,[ \t\r\n]*+{_NUMBER.pattern})*+[ \t\r\n]*+\]"
)
_LITERAL = re.compile(r"true|false|null")
#: The scalars a list opens on, each with its comma: a list that fails right
#: after them (a log's `[1, x`) is refused without a frame an item.
_LIST_LEAD = re.compile(
    rf"(?:(?:{_STRING.pattern}|{_NUMBER.pattern}|true|false|null)"
    r"[ \t\r\n]*+,[ \t\r\n]*+)*+"
)
_VALUE_FIRST = frozenset('"[{-0123456789tfn')
#: A list that fails right after its lead, and where: what a scan of it says.
_DEAD_LIST = re.compile(
    rf"(?<![\w\])])\[[ \t\r\n]*+{_LIST_LEAD.pattern}" + r'(?=[^"\[{\-0-9tfn\]])'
)
#: The characters a number or a literal can start with.
_SCALAR_FIRST = frozenset("-0123456789tfn")

#: Rule 3a's compositions of one run (scans of one JSON value) with the
#: values its errors name stood in; past them every value the flat read
#: finds in it is.
STAND_IN_ROUNDS = 4
#: The least text a JSON value is scanned again over once a value in it is
#: stood in; widened fourfold until the value ends in it.
JSON_WINDOW = 4096
#: The type of a span the pass withholds: never a value rule 3a stands in.
WITHHELD = "WITHHELD"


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


class Numbers(Sequence):
    """A JSON list of numbers alone, ``s[i:j]`` (``base``: the text's place of
    ``s[0]``). It yields nothing but under a key: its items are made then."""

    __slots__ = ("_s", "_base")

    def __init__(self, s: str, base: int, i: int, j: int) -> None:
        self._s, self._base = s, base
        self.start, self.end = base + i, base + j

    @property
    def items(self) -> list:  # type: ignore[override]
        base = self._base
        found = _NUMBER.finditer(self._s, self.start - base, self.end - base)
        return [Scalar(base + m.start(), base + m.end(), "plain") for m in found]


Node = Union[Scalar, Mapping, Sequence]
#: ``descend(content, shapes) -> spans``: the whole pass over a string's
#: content at the next depth.
Spans = list[tuple[int, int, str]]
Descend = Callable[[str, bool], Spans]
#: ``flat(content) -> spans``: the shapes and the line reader over a text of
#: its own (rule 3a's culprit read).
Flat = Callable[[str], Spans]


class _Deep(Exception):
    """Nesting past ``MAX_DEPTH`` at ``at``."""

    def __init__(self, at: int) -> None:
        self.at = at
        self.scanner: Optional["_Json"] = None  # when not the caller's


class _TooDeep(yaml.YAMLError):
    """A YAML collection nested past ``MAX_DEPTH``, at the event before it."""

    def __init__(self, mark) -> None:
        super().__init__("too deep")
        self.problem_mark = mark


# ------------------------------------------------------------------ decoding
_SIMPLE = {
    "n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "b": "\b",
    "f": "\f", "0": "\0", "a": "\a", "v": "\v", "e": "\x1b", " ": " ",
    "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029", "\t": "\t",
}  # fmt: skip
_HEX = {"x": 2, "u": 4, "U": 8}
_SLASHES = re.compile(r"\\++")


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
        if c == "\\":  # a run of them: a pair each, at once
            pairs = (_SLASHES.match(raw, j).end() - j) // 2  # type: ignore[union-attr]
            i = j + 2 * pairs
            out.append("\\" * pairs)
            offs.extend(range(j, i, 2))
            continue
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


def _undoubled(raw: str) -> tuple[str, list[int]]:
    """A YAML single-quoted string's content, each `''` the quote it stands
    for, with the raw offset of each character and of the end."""
    offs = [i for i in range(len(raw)) if raw[i] != "'"]
    i = raw.find("'")
    while i >= 0:
        offs.append(i)
        i = raw.find("'", i + 2)
    offs.sort()
    return "".join([raw[i] for i in offs]), offs + [len(raw)]


# ------------------------------------------------------------------ JSON
class _Json:
    """JSON values in ``s``, the text's characters from ``base`` on, each
    position's result kept: a value is context-free, so a position that
    failed (or parsed) once does so from any start, and no position is
    parsed twice. Positions here are ``s``'s; the nodes' are the text's."""

    __slots__ = ("s", "base", "hi", "stop", "memo", "reach", "done")

    def __init__(self, s: str, base: int, hi: int, stop: int) -> None:
        self.s, self.base, self.hi = s, base, hi
        self.stop = stop  # where the text a value may run on to ends
        self.memo: dict[int, Optional[tuple[Node, int]]] = {}
        self.reach = 0  # the furthest character read
        self.done: list[Node] = []  # values parsed, in the order they ended

    def value(self, i: int, depth: int) -> Optional[tuple[Node, int]]:
        """The value at ``i`` and where it ends, or None."""
        memo = self.memo
        hit = memo.get(i, memo)
        if hit is not memo:
            if hit is not None and hit[1] > self.reach:  # type: ignore[index]
                self.reach = hit[1]  # type: ignore[index]
            return hit  # type: ignore[return-value]
        if depth > MAX_DEPTH:
            raise _Deep(i)
        clock.check()
        got = self._value(i, depth)
        memo[i] = got
        if got is not None:
            self.done.append(got[0])
        return got

    def cut(self) -> bool:
        """Whether a read ran to the end of a window short of the text's:
        what it found is the window's, not the text's."""
        return self.reach >= self.hi and self.base + self.hi < self.stop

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
            if end > self.reach:
                self.reach = end
            return -1
        end = m.end()
        if end > self.reach:
            self.reach = end
        return end

    def _value(self, i: int, depth: int) -> Optional[tuple[Node, int]]:
        s, hi, base, i = self.s, self.hi, self.base, self._ws(i)
        c = s[i] if i < hi else ""
        if c == "{":
            node = Mapping(base + i, 0)
            i = self._ws(i + 1)
            if s[i : i + 1] == "}":
                node.end = base + i + 1
                return node, i + 1
            while True:
                i = self._ws(i)
                end = self._token(_STRING, i)
                if end < 0:
                    return None
                key = Scalar(base + i + 1, base + end - 1, "json")
                i = self._ws(end)
                if s[i : i + 1] != ":":
                    return None
                got = self.value(i + 1, depth + 1)
                if got is None:
                    return None
                value, i = got
                node.pairs.append((key, value))
                i = self._ws(i)
                c = s[i : i + 1]
                if c == "}":
                    node.end = base + i + 1
                    return node, i + 1
                if c != "," or i >= hi:
                    return None
                i += 1
        if c == "[":
            m = _NUMBERS.match(s, i, hi) if depth < MAX_DEPTH else None
            if m is not None:
                self.reach = max(self.reach, m.end())
                return Numbers(s, base, i, m.end()), m.end()
            seq = Sequence(base + i, 0)
            i = self._ws(i + 1)
            if s[i : i + 1] == "]":
                seq.end = base + i + 1
                return seq, i + 1
            lead = _LIST_LEAD.match(s, i, hi).end()  # type: ignore[union-attr]
            if lead >= hi or s[lead] not in _VALUE_FIRST:
                self.reach = max(self.reach, lead + 1)
                return None
            while True:
                got = self.value(i, depth + 1)
                if got is None:
                    return None
                item, i = got
                seq.items.append(item)
                i = self._ws(i)
                c = s[i : i + 1]
                if c == "]":
                    seq.end = base + i + 1
                    return seq, i + 1
                if c != "," or i >= hi:
                    return None
                i += 1
        if c == '"':
            end = self._token(_STRING, i)
            if end < 0:
                return None
            return Scalar(base + i + 1, base + end - 1, "json"), end
        if c in _SCALAR_FIRST:
            for regex in (_NUMBER, _LITERAL):
                m = regex.match(s, i, hi)
                if m is not None:
                    end = m.end()
                    if end > self.reach:
                        self.reach = end
                    return Scalar(base + i, base + end, "plain"), end
        return None


def _refused(name: str) -> None:
    raise ValueError(name)  # `NaN` and `Infinity` are not JSON


#: The C decoder, its numbers not converted (``bool``: any cheap callable).
_DECODER = json.JSONDecoder(parse_int=bool, parse_float=bool, parse_constant=_refused)


def _past_the_depth(s: str, start: int, end: int, opens: bool) -> int:
    """Where the search goes on in ``s[start:end]``, opening brackets with
    only blanks between them, once no start has more than the depth bound
    after it: each start before that fails, whatever follows the run, and
    yields nothing. One reaching a `{` that opens on a bracket fails there,
    and so does each start up to it; one that does not fails past the bound,
    where the search goes on (``_Deep``). The run's last line may hold more
    than brackets, and the first line the run opens is a flow collection's
    own (``_flow``) unless one was looked for at ``start`` (``opens``): a
    start on either is the search's."""
    openers = [m.start() for m in _BRACKET.finditer(s, start, end)]
    at, last = 0, len(openers) - 1
    edge = (s.rfind if opens else s.find)("\n", start, openers[-1])
    braces = iter([i for i, x in enumerate(openers[:-1]) if s[x] == "{"])
    brace = next(braces, None)
    while last - at > MAX_DEPTH:
        while brace is not None and brace < at:
            brace = next(braces, None)
        if brace is not None and brace - at <= MAX_DEPTH:
            at = brace + 1
        else:
            at += MAX_DEPTH + 1
        if edge >= 0 and openers[at] > edge:
            break
    return openers[at]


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
def _yaml_tree(chunk: str, base: int) -> list[Node]:
    """The documents of ``chunk`` as trees, built from the parse events the
    guard passes (one parse); positions are shifted by ``base``."""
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
        clock.check()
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
        # Its opening quote may be on the line under its tag's, which may
        # hold a quote itself (`!it's`).
        a = _PROPERTIES.match(chunk, a, b).end()  # type: ignore[union-attr]
        a, b = chunk.index(style, a, b) + 1, b - 1
    elif style in ("|", ">"):
        nl = chunk.find("\n", a, b)
        a = b if nl < 0 else nl + 1
        while a < b and chunk[a] in " \t\r\n":
            a += 1
        while b > a and chunk[b - 1] in " \t\r\n":
            b -= 1
    return Scalar(base + a, base + b, style)


#: What a YAML collection is written with, one of these at least.
_COLLECTION = re.compile(r"[\[{]|:(?=\s|$)|(?<!\S)[-?](?=\s|$)")
_TAB_LED = re.compile(r"[ \t]*+(?:(?<=\t)\S|\r?\n)")
_TABS = re.compile(r"(?:\t[ \t]*+)?")
#: A YAML tag before a node's content (`!!str hunter2`).
_TAG = re.compile(r"![^\s]*+[ \t]++(?!\n)")
#: Every tag, anchor and comment before a node's content.
_PROPERTIES = re.compile(r"(?:(?:[!&]\S*+|#[^\n]*+)\s++)*+")


class Regions:
    """The regions of ``text`` (its stand-in ``stand``), in order:
    ``found`` holds the spans their trees give and the values rule 3a stood
    in, ``owned`` the extents of the regions that stand."""

    def __init__(
        self,
        text: str,
        stand: str,
        index: marks.AtomIndex,
        depth: int,
        descend: Descend,
        flat: Flat,
        shaped: Callable[[str], bool],
        here: Optional[Collection[str]] = None,
    ) -> None:
        self.text, self.index = text, index
        #: The engine's trigger words in the text (None: not looked for).
        self.here = here
        if not stand.replace("\n", "").replace("\t", "").isprintable():
            stand = _UNREADABLE.sub("_", stand)  # it finds none that prints
        self.stand = stand
        self.depth, self.descend, self.flat = depth, descend, flat
        self.shaped = shaped
        self.found: Spans = []
        self.lines = _lines(stand)
        self.flowed = 0  # lines before it were in a multi-line flow attempt
        #: The extents of the regions that stand: every byte in one is read
        #: by the tree walker, but those it lends to the line reader.
        self.owned: list[tuple[int, int]] = []
        #: The values rule 3a stood in, sorted and disjoint: each a span, and
        #: from then on what a written mark is to every reader here
        #: (``shown``, ``holds``, ``runs``), as the next pass sees it.
        self.stood: list[tuple[int, int]] = []
        self.commands: Optional[bool] = None  # ``commanded``'s answer
        self._occ: Optional[tuple[list[int], list[int]]] = None  # ``may_read``
        self._nothing = (0, -1)  # ``_yields``' last stretch that yields nothing
        #: Rule 3a's reads of line ranges, kept (``_values``): per range, its
        #: spans, their starts and the furthest end so far.
        self._reads: dict[tuple[int, int], tuple[Spans, list[int], list[int]]] = {}
        #: Whether a shape's trigger stands in a range (``_values_at``).
        self._shapes: dict[tuple[int, int], bool] = {}
        #: A lent scalar's spans by its content, which is all they depend on
        #: (``_Walker.lend``): a document repeats few values.
        self.lent: dict[str, Spans] = {}

    # -- the text as the parsers see it
    def _stood_from(self, a: int) -> int:
        """The index of the first stood-in value ending after ``a``."""
        i = bisect.bisect_right(self.stood, (a, a))
        return i - 1 if i and self.stood[i - 1][1] > a else i

    def shown(self, a: int, b: int, also: tuple = ()) -> str:
        """The stand-in's ``[a, b)``, each stood-in value (and each of
        ``also``) a run of ``1``."""
        out = self.stand[a:b]
        i = self._stood_from(a) if self.stood else 0
        ranges = list(also)
        while i < len(self.stood) and self.stood[i][0] < b:
            ranges.append(self.stood[i])
            i += 1
        if not ranges:
            return out
        parts, at = [], a
        for x, y in sorted(ranges):
            x, y = max(x, at), min(y, b)
            if x < y:
                parts += [self.stand[at:x], "1" * (y - x)]
                at = y
        parts.append(self.stand[at:b])
        return "".join(parts)

    def holds(self, a: int, b: int) -> bool:
        """Whether a written mark or a stood-in value meets ``[a, b)``."""
        if self.index.holds(a, b):
            return True
        if not self.stood:
            return False
        i = self._stood_from(a)
        return i < len(self.stood) and self.stood[i][0] < b

    def runs(self, a: int, b: int) -> list[tuple[int, int]]:
        """The runs of ``[a, b)`` no mark or stood-in value meets."""
        if not self.holds(a, b):
            return [(a, b)] if a < b else []
        out = marks.runs(self.index.atoms, a, b)
        if self.stood:
            out = [r for x, y in out for r in marks.runs(self.stood, x, y)]
        return out

    def commanded(self) -> bool:
        """Whether the text names a client, or a flag that names a secret."""
        if self.commands is None:
            text = self.text
            low = keys.lower(text)
            names = commands.names_in(low, self.here)
            self.commands = commands.commanded(text, low, [(0, len(text))], names)
        return self.commands

    def may_read(self, a: int, b: int) -> bool:
        """``lines.may_read`` of the stand-in's ``[a, b)``: every trigger
        word's every place in it is found once; one a stood-in value meets is
        not counted (its run of ``1`` holds none)."""
        starts, ends = self._places()
        i = bisect.bisect_left(starts, a)
        while i < len(starts) and starts[i] < b:
            if ends[i] <= b and not (self.stood and self.holds(starts[i], ends[i])):
                return True
            i += 1
        return False

    def _places(self) -> tuple[list[int], list[int]]:
        """Where each trigger word of the line reader's starts and ends in
        the stand-in, in order: found once."""
        if self._occ is None:
            low = keys.lower(self.stand)
            occ = []
            words = _LEND_WORDS if self.here is None else self.here
            for w in _LEND_SET.intersection(words):
                n, at = len(w), low.find(w)
                while at >= 0:
                    occ.append((at, at + n))
                    at = low.find(w, at + 1)
            occ.sort()
            self._occ = [x for x, _ in occ], [y for _, y in occ]
        return self._occ

    def _yields(self, a: int, b: int) -> bool:
        """Whether a region in ``[a, b)`` can yield a span (q5): only under a
        key the key rule reads (a pair's name and a Secret's `kind`
        included), which holds one of its trigger words, or through an
        escape that may decode into one (a backslash)."""
        lo, hi = self._nothing
        if lo <= a and b <= hi:
            return False
        if self.stand.find("\\", a, b) >= 0 or self.may_read(a, b):
            return True
        # On to the next backslash or trigger word: nothing before it yields.
        starts, _ = self._occ  # type: ignore[misc]
        i = bisect.bisect_left(starts, a)
        hi = starts[i] if i < len(starts) else len(self.stand)
        slash = self.stand.find("\\", a, hi)
        self._nothing = a, max(b, hi if slash < 0 else slash)
        return False

    # -- finding
    def read(self, upto: int) -> None:
        """Find and read every region starting before ``upto``."""
        lines, stand = self.lines, self.stand
        n, i, resume = len(lines), 0, -1
        while i < n and lines[i][0] < upto:
            clock.check()
            a, b = lines[i]
            if resume < 0 and (blank := _BLANK_LINES.match(stand, a)) is not None:
                # Blank lines before a stretch start nothing: passed at once.
                i = _line_of(lines, blank.end(), i)
                continue
            if resume < 0 and YAML_LINE.match(stand, a, b):
                j = i + 1
                k = j
                while k < n:
                    if YAML_LINE.match(stand, *lines[k]):
                        j = k = k + 1
                        continue
                    blank = _BLANK_LINES.match(stand, lines[k][0])
                    if blank is None:
                        break
                    k = _line_of(lines, blank.end(), k)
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
        lines, at, k = self.lines, lo, flow
        whole = scanner = _Json(self.stand, 0, hi, hi)
        while True:
            clock.check()
            base = scanner.base
            until = min(stop, base + scanner.hi)
            m = _BRACKET.search(scanner.s, at - base, until - base)
            if m is None:
                if until >= stop:
                    return max(at, stop)
                at, scanner = until, self._scanner(until, whole)
                continue
            i = m.start()
            start = base + i
            opens = False
            if flow >= 0:
                while lines[k][1] < start:
                    k += 1
                opens = _LEAD.match(self.stand, lines[k][0]).end() == start  # type: ignore[union-attr]
            bare = _BARE_LIST.match(scanner.s, i, scanner.hi)
            if bare is not None and not self._yields(start, base + bare.end()):
                # A list of plain words or numbers that can yield nothing is
                # no region (``_worth``), on one line or, as a flow, over more.
                if opens and k >= self.flowed:
                    self.flowed = k + 1
                at = base + bare.end()
                continue
            if opens and scanner is whole:
                end = self._idle_document(start, min(lines[k][1], stop))
                if end:
                    self.owned.append((start, end))
                    at = end
                    continue
            starts = JSON_START.match(scanner.s, i) is not None
            if not starts and not opens and scanner.s[i] == "[":
                # It opens neither JSON nor a flow line; on to the next that
                # may, past those that do not either.
                m = _MAY_START.search(scanner.s, i + 1, until - base)
                at = until if m is None else base + m.end() - 1
                continue
            dead = None if opens else _DEAD_LIST.match(scanner.s, i, scanner.hi - 1)
            if dead is not None:
                stop_at = base + dead.end()
                if not (
                    self._yields(start, stop_at + 1)
                    and self._stop_values(start, stop_at)
                ):
                    at = start + 1  # no value to stand in: it is no list
                    continue
            run = _OPENERS.match(scanner.s, i, scanner.hi)
            if run is not None and (
                scanner.s[i] == "{" or (starts and not self._mark_opens(start))
            ):
                at = base + _past_the_depth(scanner.s, i, run.end(), opens)
                if opens:
                    at = self._flow(k, at)
                continue
            got, failed = None, 0
            if starts and not self._mark_opens(start):
                scanner.reach, parsed = i + 1, len(scanner.done)
                try:
                    got = scanner.value(i, 0)
                    if scanner is not whole and scanner.cut():
                        got, scanner = self._scan(start, hi, 4 * scanner.hi)
                    if got is None:
                        got, scanner = self._json_stood_in(start, scanner, whole)
                        failed = scanner.base + scanner.reach - 1
                except _Deep as deep:
                    # The values parsed before the deep one are read; the
                    # search goes on past it, so no character is in more than
                    # one such attempt.
                    if deep.scanner is not None:
                        scanner, parsed = deep.scanner, 0
                    at = max(start + 1, scanner.base + deep.at)
                    read = [n for n in scanner.outermost(parsed) if _worth(n)]
                    if read:
                        self._json_region(start, scanner.base + scanner.reach, read)
                    elif opens:
                        at = self._flow(k, at)
                    continue
            if got is None or not _worth(got[0]):
                at = self._flow(k, start + 1, failed) if opens else start + 1
                if at >= scanner.base + scanner.hi:
                    scanner = self._scanner(at, whole)
                continue
            self._json_region(start, scanner.base + scanner.reach, [got[0]])
            at = scanner.base + got[1]
            if at > stop:
                return at
            if scanner is not whole:
                scanner = self._scanner(at, whole)

    def _idle_document(self, start: int, end: int) -> int:
        """Where the JSON document at ``start`` ends, when it ends on its
        line (``[start, end)``) and the line can yield nothing (``_yields``):
        its extent is all there is to know, and the C decoder gives it. 0
        when that is not so, or it is not a region (``_worth``)."""
        if self._yields(start, end) or self._mark_opens(start):
            return 0
        line = self.stand[start:end]
        try:
            value, size = _DECODER.raw_decode(line)
        except (ValueError, RecursionError):
            return 0
        if line.count("[", 0, size) + line.count("{", 0, size) > MAX_DEPTH:
            return 0  # it may nest past the bound
        if isinstance(value, dict):
            return start + size if value else 0
        held = isinstance(value, list) and any(
            isinstance(item, (str, list, dict)) for item in value
        )
        return start + size if held else 0

    def _scanner(self, at: int, whole: _Json) -> _Json:
        """The scanner a search goes on with from ``at``: ``whole``, over the
        stand-in as built, once no stood-in value is ahead."""
        ahead = self.stood[-1][1] - at if self.stood else 0
        if ahead <= 0:
            return whole
        end = min(at + ahead + JSON_WINDOW, whole.stop)
        return _Json(self.shown(at, end), at, end - at, whole.stop)

    def _scan(self, start: int, hi: int, size: int):
        """The JSON value at ``start`` in the text as stood in, read in a
        window of ``size`` characters, widened until the value ends in it."""
        while True:
            end = min(start + size, hi)
            scanner = _Json(self.shown(start, end), start, end - start, hi)
            try:
                got = scanner.value(0, 0)
            except _Deep as deep:
                deep.scanner = scanner
                raise
            if not scanner.cut():
                return got, scanner
            size *= 4

    def _json_stood_in(self, start: int, scanner: _Json, whole: _Json):
        """Rule 3a for a JSON value that failed where the scanner stopped:
        every reader's values holding the stop (``_stop_values``) are stood
        in and the value scanned again from ``start``, while each failure
        gives one. Past ``STAND_IN_ROUNDS``, every value the flat read finds
        from ``start`` on, to twice as far as the scan got is stood in, so the
        rounds after it read a length that doubles. Returns the value, if
        any, and the scanner the search goes on with."""
        rounds = 0
        while True:
            stop = scanner.base + min(scanner.reach, scanner.hi) - 1
            if not self._yields(start, stop + 1):
                return None, scanner
            new = self._stop_values(start, stop)
            if not new:
                return None, scanner
            rounds += 1
            kept = len(self.found)
            if rounds > STAND_IN_ROUNDS:
                far = self.lines[
                    _line_of(self.lines, min(2 * stop - start, whole.stop), 0)
                ][1]
                # Read from its line's start, as ``_stop_values`` does: from
                # ``start`` on, the key a value is under may be cut off.
                lo = self.lines[_line_of(self.lines, start, 0)][0]
                new += [v for v in self._values(lo, far) if v[0] >= start]
                new = sorted(set(new))
            self._stand_in(new)
            if self.holds(start, start + 1) or self._mark_opens(start):
                return None, self._scanner(start, whole)
            got, scanner = self._scan(
                start, whole.stop, 2 * (stop - start) + JSON_WINDOW
            )
            if got is not None:
                self._restore(scanner.base + got[1], kept)
                return got, scanner
            if scanner.base + scanner.reach - 1 <= stop:
                return None, scanner  # no farther: what stops it is no value

    def _stop_values(self, start: int, stop: int) -> Spans:
        """Rule 3a's values holding a JSON scan's ``stop``, read on its line
        and the line before when the value started there."""
        lines = self.lines
        k = _line_of(lines, stop, 0) if len(lines) > 1 else 0
        a, b = lines[k]
        lo = lines[k - 1][0] if k and lines[k - 1][1] >= start else a
        return self._values_at(lo, b, [stop])

    def _mark_opens(self, start: int) -> bool:
        """S-M4: a written mark first in a `[` (its stand-in a run of `1`, a
        number to the scanner) opens no JSON list: pass 1 and pass 2 must
        not differ on a value a mark wrote."""
        if self.stand[start] != "[" or not (self.index.atoms or self.stood):
            return False
        j = _WS.match(self.stand, start + 1).end()  # type: ignore[union-attr]
        return j < len(self.stand) and self.holds(j, j + 1)

    def _line_stood_in(self, k: int, stop: int) -> int:
        """Rule 3a for line ``k``, a JSON document but for one string that a
        value holding ``stop``, the character after it, broke (a quote in a
        URL's password): that value is stood in and the line read as JSON, by
        one scan where YAML takes two parses. YAML gives the same where it
        reads the line, and refuses some (a tab before it, a `}` after the
        quote). Where the line ends, or 0: nothing is stood in."""
        a, b = self.lines[k]
        if not a < stop < b or self.stand[stop - 1] != '"' or not self._yields(a, b):
            return 0
        new = self._values_at(a, b, [stop])
        if not new or any(x < stop >= y for x, y, _ in self._flat_read(a, b)[0]):
            return 0
        start = _LEAD.match(self.stand, a).end()  # type: ignore[union-attr]
        shown = self.shown(a, b, tuple((x, y) for x, y, _ in new))
        scanner = _Json(shown, a, b - a, b)
        try:
            got = scanner.value(start - a, 0)
        except _Deep:
            return 0
        if got is None or shown[got[1] :].strip(" \t\r"):
            return 0
        self._stand_in(new)
        self._json_region(start, b, [got[0]])
        return b

    def _flow(self, k: int, at: int, stop: int = 0) -> int:
        """Line ``k`` opens with a flow collection that is no JSON region:
        it is composed as one-line YAML when it may hold a key or a string
        (``_FLOW_WORTH``; a list of plain words, a TOML or INI section,
        holds neither); failing that, once more over the lines up to the one
        its brackets close on (a `pprint`ed dict, a JS object, JSON with a
        trailing comma), each line in at most one such attempt. Where the
        search goes on."""
        lines, stand = self.lines, self.stand
        a, b = lines[k]
        if stop and (end := self._line_stood_in(k, stop)):
            return end
        # A line that cannot yield alone may still open a collection that
        # can: it is tried over its lines.
        if _FLOW_WORTH.search(stand, a, b) and not self._yaml(k, k + 1, idle=[k]):
            return b
        if k < self.flowed:
            return at
        m = self._closes_on(k)
        self.flowed = m
        if k + 1 < m < len(lines) and _FLOW_WORTH.search(stand, a, lines[m - 1][1]):
            if not self._once(k, m):
                return lines[m - 1][1]
        return at

    def _closes_on(self, k: int) -> int:
        """One past the line on which the brackets opened on line ``k``
        close; ``len(lines)`` when they never do."""
        a, n, size = self.lines[k][0], len(self.stand), JSON_WINDOW
        while True:
            end = min(a + size, n)
            close = _closing(self.shown(a, end), end == n)
            if close is not None:
                break
            size *= 4
        return len(self.lines) if close < 0 else _line_of(self.lines, a + close, k) + 1

    def _yaml(self, i: int, j: int, idle: Optional[list[int]] = None) -> list[int]:
        """Compose lines ``[i, j)`` (``_compose_run``); on an error at line
        k, the lines before k are composed once more, line k is left, and the
        lines after it are composed as blocks, each once, a block ending
        before a line no more indented than line ``i`` or less indented than
        its own first; plain items at one column (``_PLAIN_ITEM``) are one
        block: no one of them fails the others, and together they may be a
        command's words. Returns the lines no region took; ``idle`` (none) when
        nothing in the lines can yield."""
        if not LIBYAML:
            return list(range(i, j))
        lines, stand = self.lines, self.stand
        a, b = lines[i][0], lines[j - 1][1]
        if not self._yields(a, b):
            # Nothing in the run can yield: neither composed nor searched for
            # JSON, on any pass.
            return [] if idle is None else idle
        docs, err = self._compose_run(i, j)
        if err is None:
            return self._composed(a, b, docs, i, j)
        if isinstance(err, UnboundedYaml):
            return list(range(i, j))  # refused: the run is left whole
        mark = getattr(err, "problem_mark", None) or getattr(err, "context_mark", None)
        bad = _line_of(lines, a + mark.index, i) if mark is not None else j - 1
        bad = min(max(bad, i), j - 1)
        left = self._once(i, bad) if bad > i else []
        left.append(bad)
        base = _indent(stand, *lines[i])
        k = bad + 1
        while k < j:
            m, own = k + 1, _indent(stand, *lines[k])
            if _PLAIN_ITEM.match(stand, *lines[k]):
                while (
                    m < j
                    and _indent(stand, *lines[m]) == own
                    and _PLAIN_ITEM.match(stand, *lines[m])
                ):
                    m += 1
            while m < j and (
                _BLANK.match(stand, *lines[m])
                or _TAB_LED.match(stand, lines[m][0])  # its block's, not a line's
                or base < _indent(stand, *lines[m]) >= own
            ):
                m += 1
            left.extend(self._once(k, m))
            k = m
        return left

    def _compose_run(self, i: int, j: int):
        """The documents of lines ``[i, j)`` or the error they fail with, by
        rule 3a (D17): on an error, every reader reads the line holding each
        of its marks and the line before it (``_values_at``); each value
        found there holding a mark is stood in and the lines composed again,
        while each failure gives a new value. Past ``STAND_IN_ROUNDS``, every
        value the flat read finds in the run is stood in at once: whether it
        then composes or is split, the next pass, which reads marks there,
        does the same. An anchor or alias is refused (an alias bomb), but one
        a key the line reader reads holds as its value (`password: &Brk9xQ`)
        is stood in as any value is.

        S-M5: when no reader's value holds a mark and the run holds a k8s
        Secret's kind, the value of the key on the mark's line is shown stood
        in, and read as text by the walk (``_quiet``): it is no span until
        the region says so, and the split reads the run without it."""
        lines, a, b = self.lines, self.lines[i][0], self.lines[j - 1][1]
        quiet: tuple = ()
        rounds = 0
        while True:
            docs, err = self._compose(a, b, quiet)
            if err is None or (
                isinstance(err, UnboundedYaml) and not isinstance(err, YamlAliasFound)
            ):
                return docs, err
            # A tab before a value is where the parse stops: the value it
            # indents is the one there.
            at = [
                _TABS.match(self.stand, a + m.index, b).end()  # type: ignore[union-attr]
                for m in (
                    getattr(err, "problem_mark", None),
                    getattr(err, "context_mark", None),
                )
                if m is not None and a + m.index < b
            ]
            near = {_line_of(lines, p, i) - d for p in at for d in (0, 1)}
            if at and self.stand[at[0] - 1 : at[0]] == "\t":
                # Tabs indent a whole block: every line from its header on,
                # each held by the value it stands in.
                k, head = _line_of(lines, at[0], i), _line_of(lines, min(at), i)
                least = _indent(self.stand, *lines[head])
                while k + 1 < j and (
                    _TAB_LED.match(self.stand, lines[k + 1][0])
                    or _indent(self.stand, *lines[k + 1]) > least
                ):
                    k += 1
                block = range(head, k + 1)
                near |= set(block)
                at += [_LEAD.match(self.stand, lines[x][0]).end() for x in block[1:]]  # type: ignore[union-attr]
            new: Spans = []
            for lo, hi in _stretches(sorted(near & set(range(i, j)))):
                # Adjacent lines are read together.
                new += self._values_at(lines[lo][0], lines[hi - 1][1], at)
            if new:
                rounds += 1
                if rounds > STAND_IN_ROUNDS:
                    new += self._values(a, b)
                self._stand_in(new)
            elif not quiet and not isinstance(err, UnboundedYaml):
                quiet = self._quiet(i, j, at)
                if not quiet:
                    return docs, err
            else:
                return self._compose(a, b) if quiet else (docs, err)

    def _quiet(self, i: int, j: int, at: list[int]) -> tuple:
        """Rule 3a by region (M5): on each line of ``[i, j)`` holding an error
        mark, the value a YAML key the key rule does not read holds, when the
        mark is in it and it holds no word or escape a reader needs (so no
        read of it is lost)."""
        lines, stand, out = self.lines, self.stand, set()
        if _SECRET_KIND.search(stand, lines[i][0], lines[j - 1][1]) is None:
            return ()  # only a k8s Secret's data is secret by its region
        for p in at:
            la, lb = lines[_line_of(lines, p, i)]
            m = _KEY_VALUE.match(stand, la, lb)
            if m is None or key_info(m.group(1).strip("\"'")) is not None:
                continue  # a key the rule reads: the flat read judged it
            vs, ve = m.end(), lb
            while ve > vs and stand[ve - 1] in " \t\r\n":
                ve -= 1
            if vs <= p < ve and not self.holds(vs, ve) and not self._yields(vs, ve):
                out.add((vs, ve))
        return tuple(sorted(out))

    def _flat_read(self, lo: int, hi: int) -> tuple[Spans, list[int], list[int]]:
        """Every reader's spans (the shapes, the line reader) over
        ``text[lo:hi]`` read as a text of its own, once a range: sorted, with
        their starts and the furthest end up to each."""
        read = self._reads.get((lo, hi))
        if read is None:
            found = sorted(
                (lo + x, lo + y, kind)
                for x, y, kind in self.flat(self.text[lo:hi])
                if kind != WITHHELD
            )
            reach = list(accumulate((y for _, y, _ in found), max))
            read = self._reads[(lo, hi)] = found, [x for x, _, _ in found], reach
        return read

    def _values(self, lo: int, hi: int) -> Spans:
        """Rule 3a's values in ``[lo, hi)``, each meeting no mark."""
        return [v for v in self._flat_read(lo, hi)[0] if not self.holds(v[0], v[1])]

    def _values_at(self, lo: int, hi: int, at: list[int]) -> Spans:
        """Those holding a position of ``at`` (``start <= p < end``), found
        by a bisect: most stops are held by none. With no shape in the range
        and no trigger word before the last of ``at``, none is, and nothing is
        read: every value of the line reader's starts after a word that names
        it."""
        if (lo, hi) not in self._reads:
            words, _ = self._places()
            i = bisect.bisect_left(words, lo)
            if i == len(words) or words[i] >= max(at, default=lo):
                # Asked once a range: many brackets of one line may stop.
                shaped = self._shapes.get((lo, hi))
                if shaped is None:
                    shaped = self.shaped(self.text[lo:hi])
                    self._shapes[(lo, hi)] = shaped
                if not shaped:
                    return []
        found, starts, reach = self._flat_read(lo, hi)
        if len(at) == 1:
            i = bisect.bisect_right(starts, at[0]) - 1
            if i < 0 or reach[i] <= at[0]:
                return []
        out = set()
        for p in at:
            i = bisect.bisect_right(starts, p) - 1
            while i >= 0 and reach[i] > p:
                x, y, _ = found[i]
                if y > p and not self.holds(x, y):
                    out.add(found[i])
                i -= 1
        return sorted(out)

    def _restore(self, end: int, since: int) -> None:
        """Take back the values the last round stood in past ``end``, where
        the value it made parse ends: they are the next reader's, as on the
        next pass, which needs no round here."""
        if not any(x >= end for x, _, _ in self.found[since:]):
            return
        self.found[since:] = [v for v in self.found[since:] if v[0] < end]
        while self.stood and self.stood[-1][0] >= end:
            self.stood.pop()

    def _stand_in(self, new: Spans) -> None:
        """Stand ``new`` in, for good: each is a span whatever the parse then
        does (the next pass reads a mark there)."""
        self.found += new
        one: list[tuple[int, int]] = []
        for x, y, _ in sorted(new):  # those that meet are one value
            if one and x < one[-1][1]:
                one[-1] = (one[-1][0], max(one[-1][1], y))
            else:
                one.append((x, y))
        for value in one:
            bisect.insort(self.stood, value)

    def _compose(self, a: int, b: int, also: tuple = ()):
        """The documents of ``[a, b)`` as stood in, or the error."""
        try:
            return _yaml_tree(self.shown(a, b, also), a), None
        except yaml.YAMLError as err:
            return [], err
        except (ValueError, RecursionError):  # pragma: no cover - guarded
            return [], UnboundedYaml()

    def _once(self, i: int, j: int) -> list[int]:
        """Compose lines ``[i, j)`` with no further split."""
        a, b = self.lines[i][0], self.lines[j - 1][1]
        if not self._yields(a, b):
            return []
        if _COLLECTION.search(self.stand, a, b) is None:
            return list(range(i, j))  # a text or an error, whichever: left
        docs, err = self._compose(a, b)
        return list(range(i, j)) if err else self._composed(a, b, docs, i, j)

    def _composed(self, a: int, b: int, docs: list, i: int, j: int) -> list[int]:
        """The lines a composed run leaves: none when it holds a collection
        (it is a region), all when it is text."""
        if all(isinstance(n, Scalar) for n in docs):
            return list(range(i, j))
        self.owned.append((a, b))
        walker = _Walker(self)
        for node in docs:
            walker.walk(node)
        walker.comments(a, b, docs)
        self.found += walker.spans
        return []

    # -- reading
    def _json_region(self, start: int, reach: int, nodes: list) -> None:
        """A JSON region is walked only when it can yield (q5); either way it
        is a region."""
        self.owned.extend((n.start, n.end) for n in nodes)
        if self._yields(start, reach):
            walker = _Walker(self)
            for node in nodes:
                walker.walk(node)
            self.found += walker.spans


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


def _closing(s: str, whole: bool) -> Optional[int]:
    """Where the first bracket of ``s`` closes; -1 when it never does; None
    when ``s``, not the ``whole`` rest of the text, ends too early to say."""
    depth = 0
    for m in _FLOW_TOKEN.finditer(s):
        got = m.group()
        c = got[0]
        if not whole and c in "[{,:" and got[-1] not in "\"'":
            # An opening quote left unmatched may close past ``s``.
            if m.end() >= len(s) or s[m.end()] in "\"'":
                return None
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth <= 0:
                return m.start()
    return -1 if whole else None


def _lines(text: str) -> list[tuple[int, int]]:
    """Each line as ``(start, end)``, its line break left out."""
    after = list(accumulate([len(line) + 1 for line in text.split("\n")]))
    return list(zip([0] + after[:-1], [b - 1 for b in after]))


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
_LEND_WORDS = keys.TRIGGER_WORDS + line_reader.EXTRA_TRIGGERS + commands.TRIGGERS
_LEND_SET = frozenset(_LEND_WORDS)


#: Where a YAML comment may start: `#` at a line start, after a blank, or (as
#: libyaml reads it) after a flow collection.
_HASH = re.compile(r"(?:^|(?<=[ \t\]}]))#", re.MULTILINE)
#: A line that is a comment.
_COMMENT = re.compile(r"[ \t]*+#")


def _code(
    src: str, key: str, bare: bool, typed: bool = True
) -> Optional[list[tuple[int, int]]]:
    """The literals of a plain scalar written in code, or None (``code``)."""
    if src[:1] not in code.FIRST and src[:1] not in ("'", '"'):
        return None
    after = code.typed(src, 0, len(src)) if typed else None
    if after is not None and (after >= len(src) or src[after - 1] not in "= \t"):
        return []
    if after is not None:
        rest = src[after:]
        string = code.STRING.match(rest)
        if string is not None and not rest[string.end() :].strip(" \t\r,;)"):
            return [(after + string.start("q") + 1, after + string.end("q") - 1)]
        inner = _code(rest, key, bare, False)  # after a type and a `=`
        if inner is None:
            return [(after, len(src))]
        return [(after + a, after + b) for a, b in inner]
    close: dict[int, int] = {}
    if "(" in src or "[" in src:
        close = line_reader._Row(src, 0, len(src)).units()
    declared = not typed
    place = code.Place(key, True, bare or declared, declared)
    got = code.read(src, 0, len(src), close, place)
    return None if got is None else got[1]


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


#: A pair written inside a mapping's key (`"x password=v": 1`).
_KEY_PAIR = re.compile(r"[\w\"'\]][ \t]*+[=:]")


_ADDRESSES = frozenset(shape.type for shape in NETWORK)


class _Walker:
    """One region's tree, read once."""

    def __init__(self, regions: Regions) -> None:
        self.r = regions
        self.spans: list[tuple[int, int, str]] = []

    def source(self, node: Scalar) -> str:
        return self.r.text[node.start : node.end]

    def _holds_atom(self, node: Scalar) -> bool:
        return self.r.holds(node.start, node.end)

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
        clock.check()
        if isinstance(node, Scalar):
            self._string(node)
        elif not self.r._yields(node.start, node.end):
            return  # nothing under it does
        elif isinstance(node, Mapping):
            self._mapping(node)
        elif isinstance(node, Numbers):
            return
        elif isinstance(node, Sequence):
            if len(node.items) > 1:
                self._command(node)
            for item in node.items:
                self.walk(item)

    def _command(self, node: Sequence) -> None:
        """A list of scalars as a command's words (``["mysql", "-pX"]``)."""
        text = self.r.text
        if not self.r.commanded() or not all(isinstance(i, Scalar) for i in node.items):
            return
        self.spans += commands.arguments(
            text, map(self._argument, node.items), self.r.runs
        )

    def _argument(self, node: Scalar) -> tuple[str, list[int]]:
        """An element's content, each written mark one character, and where
        each character stands."""
        text, out, at = self.r.text, [], []
        a, b = node.start, node.end
        src = text[a:b]
        if not self._holds_atom(node) and "\n" not in src:
            got = None
            if node.style in ("json", '"') and "\\" in src:
                got = decode(src)
            elif node.style == "'" and "''" in src:
                got = _undoubled(src)
            if got is not None:
                return got[0], [a + k for k in got[1]]
        x = a
        for s, e in self.r.runs(a, b) + [(b, b)]:
            if s > x:
                out.append(commands.MARK)
                at.append(x)
            out.append(text[s:e])
            at.extend(range(s, e))
            x = e
        return "".join(out), at + [b]

    def _mapping(self, node: Mapping) -> None:
        named: dict[str, list[Node]] = {}
        texts = [self.key(k) for k, _ in node.pairs]
        for name, (_, v) in zip(texts, node.pairs):
            if name is not None:
                named.setdefault(name.lower() if name.isascii() else name, []).append(v)
        done: set[int] = set()
        kind = named.get("kind", (None,))[0]
        secret = isinstance(kind, Scalar) and self.source(kind) == "Secret"
        # A repeated `name` or `value` hides no secret: each counts.
        infos = [
            info
            for nk in NAME_KEYS
            for v in named.get(nk, ())
            if isinstance(v, Scalar) and (info := key_info(self.key(v))) is not None
        ]
        for value in [v for vk in VALUE_KEYS for v in named.get(vk, ())]:
            if infos and not isinstance(value, Mapping):
                self.value(value, infos[0])
                done.add(id(value))
        for name, (k, v) in zip(texts, node.pairs):
            # Only a Secret's data yields with no word of its own.
            if not secret and not self.r._yields(k.start, v.end):
                continue
            n = len(self.spans)
            if not isinstance(k, Scalar):
                self.walk(k)  # `{{"password": "x"}}`: a mapping as a key
            elif " " in (src := self.source(k)) and self.r.commanded():
                # A command is a string, the `:` its own (`curl -u KEY: x`).
                # Its last word is no word of one when it is a key itself
                # (`AUTH password: x`).
                end = k.end
                if k.style == "plain":
                    last = src.rfind(" ")
                    if key_info(src[last + 1 :]) is not None:
                        end = k.start + last
                    elif self.r.text[end : end + 1] == ":":
                        end += 1
                self._string(Scalar(k.start, end, k.style))
                # The `:` stays: without it the next pass sees no mapping.
                self.spans[n:] = [
                    (x, k.end if y == k.end + 1 else y, kind)
                    for x, y, kind in self.spans[n:]
                ]
            elif _KEY_PAIR.search(src) or " " in src and forms.directive(src):
                self._string(k)  # a key holding a pair, or a directive, is a string
            if id(v) in done:
                continue
            # A key a secret was read in names none: it holds a mark on the
            # next pass (`redis AUTH <password> rejected: WRONGPASS`).
            if len(self.spans) > n:
                if any(kind not in _ADDRESSES for *_, kind in self.spans[n:]):
                    name = None
            if secret and name in SECRET_DATA and isinstance(v, Mapping):
                self._secret_data(v)
                continue
            info = key_info(name) if name not in (None, VERDICT) else None
            if info is not None and self._opens_block(name, k, v):
                info = None
            if name in STORE_KEYS and STORE_REF in named:
                info = None  # an ExternalSecret's: the entry's name
            if name is not None and info is None:
                if name[-6:].lower() in ("cookie", "ookies"):
                    self._cookies(v)
            if info is not None:
                v = self._braced(v)
            if (
                info is not None
                and isinstance(v, Scalar)
                and v.style == "plain"
                and values.message(self.source(v), info)
            ):
                info = None
            if info is not None and not isinstance(v, Mapping):
                said = words(name)  # type: ignore[arg-type]
                if said == ["secrets"] and self._is(v, INHERIT):
                    continue
                names = bool(said) and said[-1] in NAME_LISTS
                member = isinstance(k, Scalar) and k.style == '"'
                self.value(v, info, member, names, name or "")
            else:
                self.walk(v)

    def _cookies(self, node: Node) -> None:
        """The pairs of a cookie header's value, or of each in a list."""
        for v in node.items if isinstance(node, Sequence) else [node]:
            if isinstance(v, Scalar) and v.style != "|":
                found, _ = forms.crumbs(self.r.text, v.start, v.end)
                self.spans += [
                    (x, y, kind) for a, b, kind in found for x, y in self.r.runs(a, b)
                ]

    def _opens_block(self, name: str, k: Node, v: Node) -> bool:
        """Whether what reads as a key is a statement (`if check(password):`),
        and as its value the statement on the next line."""
        return self.r.text.find("\n", k.end, v.start) >= 0 and line_reader.opens_block(
            name + ":"
        )

    def _braced(self, node: Node) -> Node:
        """`{9Xq2w}` holds no pair: its text is the value, its braces
        delimiters, as the line reader reads it."""
        if isinstance(node, Mapping) and len(node.pairs) == 1:
            k, v = node.pairs[0]
            if isinstance(k, Scalar) and isinstance(v, Scalar):
                if v.start == v.end and self.r.text[node.start] == "{":
                    if ":" not in self.r.text[k.end : node.end]:
                        return k
        return node

    def _secret_data(self, node: Mapping) -> None:
        for k, v in node.pairs:
            name = self.key(k)
            info = key_info(name) if name is not None else None
            # No public word is a key the rule reads (a test pins it), so a
            # public word never overrides the key rule.
            public = (
                name is not None
                and info is None
                and (
                    name.rsplit(".", 1)[-1].lower() in PUBLIC_IN_SECRET
                    or words(name)[-1:]
                    and words(name)[-1] in PUBLIC_WORDS
                    and not self._encoded_login(v)
                )
            )
            if not isinstance(v, Scalar) or public:
                self.walk(v)
                continue
            self.value(v, info or Key("SECRET"))

    def _encoded_login(self, node: Node) -> bool:
        """Whether a Secret's base64 value holds a `user:password@host`."""
        try:
            said = base64.b64decode(self.source(node), validate=True)
        except (ValueError, AttributeError):
            return False
        return b"@" in said and b":" in said

    def _is(self, node: Node, word: str) -> bool:
        return (
            isinstance(node, Scalar)
            and node.style == "plain"
            and self.source(node) == word
        )

    def value(
        self,
        node: Node,
        info: Key,
        member: bool = False,
        names: bool = False,
        name: str = "",
    ) -> None:
        """The value under a key naming a secret (``name``): a scalar is judged
        whole; each element of a list is a value; a mapping is walked."""
        clock.check()
        if not isinstance(node, Scalar):
            # A list or mapping written as a whole mark-like text (`[FILTERED]`)
            # is judged by its text, as it is unparsed (rule 3).
            src = self.r.text[node.start : node.end].strip()
            if values.exempt(src):
                return
            if isinstance(node, Mapping):
                self.walk(node)
                return
            text, runs = self.r.text, self.r.runs
            if info.look and len(node.items) > 1:
                self._command(node)  # the key says only half
            for item in clock.each(node.items):
                if type(item) is Scalar and item.style == "plain" and not names:
                    src = text[item.start : item.end]
                    if src.isalnum() and self._with_property(item, info) is item:
                        # One word: no mark, quote, comment or join in it.
                        if not values.exempt(src, count=info.count, look=info.look):
                            for a, b in runs(item.start, item.end):
                                self.spans.append((a, b, info.type))
                        continue
                if (
                    names
                    and isinstance(item, Scalar)
                    and item.style == "plain"
                    and _NAME.fullmatch(self.source(item))
                ):
                    continue  # a list under `secrets` names secrets
                self.value(item, info)
            return
        n = len(self.spans)
        self._scalar(node, info, member, name)
        if info.look and n == len(self.spans):
            # The key said only half, and the value is not what it promised:
            # a string like any other (`auth: "mysql -phunter2"`).
            self._string(node)

    def _scalar(self, node: Scalar, info: Key, member: bool, name: str) -> None:
        """A scalar under a key naming a secret, judged whole."""
        node = _unwrapped(self.r.text, node, member)
        if node.start == node.end and node.style == "plain":
            # S-L6b: `key: #x9`: libyaml reads a comment and an empty value;
            # the text glued after the `#` is the value, as the line reader
            # reads it (the `#` is the comment's mark, a delimiter).
            glued = _GLUED_HASH.match(self.r.text, node.start)
            if glued is not None:
                node = Scalar(glued.start(1), glued.end(1), "plain")
        if node.style not in ("|", ">"):
            node = self._with_property(node, info)
        src = self.source(node)
        if node.style == "plain" and values.STATUS.match(src):
            return
        if node.style == "plain" and src[:1] not in "<[{" and "\n" not in src:
            # A line of code reads as a mapping (`token = f(x)` does not, but
            # `"token": self.token,` and a call's `password: x` do).
            got = _code(src, name, member and src.endswith(","))
            if got is not None:
                for a, b in got:
                    if marks.WRITTEN_RE.match(src, a + values.lead(src[a:b])):
                        continue  # R13
                    if a < b and not values.exempt(src[a:b], look=info.look):
                        self.spans.append((node.start + a, node.start + b, info.type))
                return
        end = node.end
        if node.style == "plain" and src.endswith("\\"):
            if commands.JOIN.match(self.r.text, end - 1) is not None:
                end -= 1  # it joins the next record: a delimiter (``lines``)
        at = values.lead(src)
        if marks.WRITTEN_RE.match(src, at) is not None or values.exempt(
            src,
            path_guard=info.path_guard,
            count=info.count,
            stored=info.stored,
            look=info.look,
        ):
            if src.startswith("$(", at):
                # The command is no secret; what it is given may be one.
                self.lend(node.start + at, node.end)
            return  # R13: a value that starts with a written mark is that mark
        for a, b in self.r.runs(node.start, end):
            piece = self.r.text[a:b]
            stripped = piece.strip()
            if stripped:
                a += len(piece) - len(piece.lstrip())
                self.spans.append((a, a + len(stripped), info.type))

    def _with_property(self, node: Scalar, info: Key) -> Scalar:
        """The value with a node property before it that may be its first
        word, as the line reader reads it (``lines.property_is_text``)."""
        text, quote = self.r.text, int(node.style != "plain")
        start = end = node.start - quote
        if text[max(start - 1, 0) : start] not in (" ", "\t", "\n"):
            return node  # no word before it: not looked for (one-line JSON)
        while end > 0 and text[end - 1] in " \t\n":
            end -= 1
        at = end
        while at > 0 and text[at - 1] not in " \t\n":
            at -= 1
        if at < end < start and text[at] in "&!":
            src = self.source(node)
            # One that ends its line is the key's value there (``lines``).
            word = "\n" in text[end:start] or line_reader.property_is_text(
                text, at, start
            )
            if (
                word
                and marks.WRITTEN_RE.match(src) is None
                and not values.is_reference(src)
            ):
                return Scalar(at, node.end + quote, "plain")
        return node

    def lend(self, a: int, b: int) -> None:
        """The line reader over ``text[a:b]`` as a text of its own (a lent
        scalar's content or a comment), when its stand-in holds a word that
        can make it find a span."""
        if not self.r.may_read(a, b):
            return
        content = self.r.text[a:b]
        found = self.r.lent.get(content)
        if found is None:
            found = self._lent(content)
            if (
                len(content) <= line_reader.EXEMPT_MEMO_LENGTH
                and len(self.r.lent) < line_reader.MEMO_LINES
            ):
                self.r.lent[content] = found
        self.spans.extend((a + s, a + e, kind) for s, e, kind in found)

    def _lent(self, content: str) -> Spans:
        if self.r.shaped(content):
            # A shape's span may end where a key starts (`10.1.2.3api_key=`).
            return self.r.flat(content)
        if content and "<" not in content and "[" not in content:
            if line_reader.cannot_yield(content):
                return []
        return line_reader.read_text(content, marks.atoms(content))

    def comments(self, a: int, b: int, nodes: list) -> None:
        """The comments of a YAML region (libyaml drops them): ``#`` at a
        line start or after a blank, outside every scalar, to the line end,
        each lent to the line reader; those a `\\` joins, as one."""
        text = self.r.text
        hit = _HASH.search(text, a, b) if text.find("#", a, b) >= 0 else None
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
                # A command commented out may go on over the next comments.
                while commands.continues(text, end + 1) and (
                    _COMMENT.match(text, end + 1, b) is not None
                ):
                    end = text.find("\n", end + 1, b)
                    end = b if end < 0 else end
                self.lend(at, end)
            hit = _HASH.search(text, end, b)

    def _string(self, node: Scalar) -> None:
        """A string's content read again as text, when it may hold a region
        or holds escapes; any other scalar no key reads is lent to the line
        reader."""
        if node.start >= node.end:
            return  # an empty scalar, a block with no line of its own (M2)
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
        elif node.style == "'" and "''" in src and "\n" not in src:
            content, offs = _undoubled(src)
        # Judged on the stand-in: a written mark's bracket opens nothing.
        stood = self.r.shown(start, node.end)
        if (
            offs is None
            and node.style not in ("|", ">")
            and not any(c in stood for c in "{[\n")
        ):
            self.lend(node.start, node.end)
            return
        for a, b, kind in self.r.descend(content, offs is not None):
            if offs is not None:
                a, b = offs[a], offs[b]
            self.spans.append((start + a, start + b, kind))
