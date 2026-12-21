"""The line reader (plan 7 §3 LN): the values on lines no structure region
reads, and in the scalars and comments a region lends it.

    Lines(text, blocked).read(lo, hi) -> [(start, end, type)], steps

A line is read for every ``key<sep>value`` pair on it, not only the first:

- a key (``KEYSEP``) is a run of key characters (letters, digits, ``_ - . /
  @ $``) with at most one subscript (``os.environ["K"]``, ``user[password]``:
  its word is the key), or a quoted word; a separator is ``=``, ``:=``,
  ``=>``, or ``:`` before a blank, the line end, a quote or a bracket, or
  glued to anything but ``/``, ``:``, ``\\``, a digit or a blank;
- the key is judged by the key rule (``keys.key_info``), a URL query key
  (after ``?`` or ``&``) as one;
- the value (rule 4, R1) starts after the separator, its blanks and a YAML
  node property followed by more text. A value opening with a quote (``"``,
  ``'``, a back-quote, or ``\\"`` from a string not decoded) that the same
  quote closes before a blank, ``, ; ) ] }``, a quote of another kind, ``#``
  after a blank or the line end, is the string's content. Any other value
  runs to the first of: the next ``key<sep>`` after its first character, a
  blank and ``#``, a blocked byte, or the line end, less trailing blanks,
  ``,`` and ``;``. A quote or bracket inside it changes nothing;
- a value empty at the line end is read on the next line (``_next``): when
  that line is more indented after its prefix, or is one bare word;
- judged by the value rule (``values.exempt``), and cut around blocked bytes.

Also: a name/value pair over one or two lines (``name: K`` then ``value:
V``, R9), XML elements and attributes (``XML``), SQL statements with a
statement head (``SQL``), and setter calls (``SETTER``).

``blocked``: sorted, disjoint ranges no value may start in or run into: the
written marks (atoms), and the bytes a structure region owns. A key holding
a blocked byte is no key (rule 1). A record's prefix (``PREFIX``: an RFC 3339
or syslog timestamp, a docker compose service gutter) is measured once and
sets a line's indentation for the next-line and pair rules.

Commands (R12's command-line clause: one shell word) are the argv rule's
(B5); here every line is read as a non-command line.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Optional

from faultmaven.infrastructure.security.secrets import keys, marks, values
from faultmaven.infrastructure.security.secrets.keys import Key, key_info

#: The words besides the key rule's that make a line worth reading: a SQL
#: statement's ``IDENTIFIED BY``.
EXTRA_TRIGGERS = ("identified",)

_KEY_CHARS = r"\w.\-/@$"
_SUBSCRIPT = r"""\[(?:"[^"\n\]]{0,120}+"|'[^'\n\]]{0,120}+'|[\w.\-]{0,120}+)\]"""
#: A key and its separator. A plain key starts where a run of key characters
#: starts, so a failed match costs its run once.
KEYSEP = re.compile(
    r"(?:"
    rf"(?P<q>\\\"[^\"\\\n]{{1,120}}+\\\"|\"[^\"\n]{{1,120}}+\"|'[^'\n]{{1,120}}+')"
    rf"|(?<![{_KEY_CHARS}\]])(?P<k>[{_KEY_CHARS}]++(?:{_SUBSCRIPT})?)"
    r")"
    r"[ \t]*+(?P<sep>:=|=>|=(?![=~>])|:(?=[ \t\"'`\[{]|$|[A-Za-z]))"
)
#: A YAML node property before a value: skipped when text follows it.
_PROPERTY = re.compile(r"[&!][^\s]*+[ \t]++(?=\S)")
#: A quoted value, by its opening quote; ``'`` doubles to escape itself.
_QUOTED = {
    '"': re.compile(r'"(?:[^"\\\n]|\\.)*+"'),
    "'": re.compile(r"'(?:[^'\n]|'')*+'"),
    "`": re.compile(r"`[^`\n]*+`"),
}
_ESCAPED_QUOTED = re.compile(r'\\"(?:[^"\\\n]|\\[^"\n])*+\\"')
#: What may follow a quoted value's close quote.
_FOLLOW = re.compile(r"""[ \t,;)\]}"'`]|$""")
_COMMENT = re.compile(r"[ \t]#")
_FIRST_WORD = re.compile(r"[^ \t]++")
_COMMENT_LINE = re.compile(r"[ \t]*+#")
#: A list under `secrets` or `credentials` names secrets (``structure``).
NAME_LISTS = ("secrets", "credentials")
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_TRAIL = " \t\r,;"
#: A record's prefix: an RFC 3339 / ISO timestamp, a syslog header, or a
#: docker compose service gutter, each with the blank after it.
PREFIX = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d++)?+(?:Z|[+-]\d\d:?\d\d)?+[ \t]"
    r"|[A-Z][a-z]{2}[ \t]++\d{1,2}[ \t]\d\d:\d\d:\d\d[ \t]\S++[ \t][^:\s]++:[ \t]"
    r"|[\w.\-]++[ \t]++\|[ \t]"
)
_LEAD = re.compile(r"[ \t]*+(?:-[ \t]++)?")
_BARE = re.compile(r"[ \t]*+[^\s]++[ \t\r]*+$")
NAME_KEYS = ("name",)
#: A test runner's verdict (`--- PASS: TestLogin`), not a password key, as in
#: a structure region (``structure.VERDICT``).
VERDICT = "PASS"
#: A reference that opens a value is read whole, as one unit.
_UNIT_OPEN = {"$(": ")", "${": "}", "{{": "}}", "`": "`"}
VALUE_KEYS = ("value",)

#: XML: an element whose name the key rule reads holds its value up to the
#: matching close tag (``XML_LINES`` lines and ``XML_MAX`` characters at
#: most: a PEM block fits); a name/value pair of
#: elements or attributes reads the value by the name.
XML_OPEN = re.compile(r"<([A-Za-z_][\w.\-:]{0,120}+)(?:[ \t][^<>\n]*+)?>")
XML_LINES = 16
XML_MAX = 8192
_CDATA = re.compile(r"[ \t\r\n]*+<!\[CDATA\[(.*?)\]\]>[ \t\r\n]*+$", re.S)
_XML_NAME_VALUE = re.compile(
    r"<name>([^<\n]{1,200}+)</name>[ \t\r\n]*+<value>([^<]*+)</value>"
)
_XML_ATTR = re.compile(
    r"""<\w[\w.\-:]{0,120}+[ \t]++[^<>\n]{0,512}?\b(?:key|name)[ \t]*+=[ \t]*+(["'])([^"'\n]{1,200}+)\1"""
    r"""(?:[^<>\n]{0,512}?\bvalue[ \t]*+=[ \t]*+(["'])([^"'\n]*+)\3[^<>\n]*+/?>"""
    r"""|[^<>\n]*+>([^<\n]*+)</)"""
)

#: How far a lazy scan of one statement or tag reaches, and a reference or
#: list read whole: past it, no statement, unit or list (each scan is
#: bounded, so a line of repeats is read in linear time).
SPAN_MAX = 2048

#: SQL: a statement head (A6), then the literal its password clause names.
_NAME = r"""(?:"[^"\n]{1,120}+"|'[^'\n]{1,120}+'|`[^`\n]{1,120}+`|[\w$]++)"""
_USER = rf"{_NAME}(?:@{_NAME})?"


def _quoted_literal(n: str) -> str:
    """A quoted SQL literal, its groups suffixed ``n``."""
    return (
        rf"(?:[eEnN]?'(?P<s{n}>(?:[^'\n]|'')*+)'"
        rf'|"(?P<d{n}>[^"\n]*+)"'
        rf"|\$(?P<tag{n}>\w{{0,64}}+)\$(?P<dollar{n}>[^\n]{{0,{SPAN_MAX}}}?)\$(?P=tag{n})\$)"
    )


#: The literal a password clause names: after `PASSWORD [=]` a quoted one;
#: after `IDENTIFIED [WITH plugin] BY`, a quoted one, the quoted hash after
#: `VALUES`, or one bare word, never `RANDOM`, `VALUES` or `PASSWORD`.
_PASSWORD_CLAUSE = (
    rf"(?:PASSWORD[ \t]*+=?[ \t]*+{_quoted_literal('1')}"
    rf"|IDENTIFIED[ \t]++(?:WITH[ \t]++{_NAME}[ \t]++)?BY[ \t]++"
    rf"(?:VALUES[ \t]++{_quoted_literal('2')}"
    rf"|(?:PASSWORD[ \t]++)?(?:{_quoted_literal('3')}"
    r"|(?!(?:RANDOM|VALUES|PASSWORD)(?![\w$]))(?P<w>[\w$]++))))"
)
_LITERAL_GROUPS = tuple(f"{g}{n}" for n in "123" for g in ("s", "d", "dollar")) + ("w",)
#: A statement head (A6): option words (`WITH LOGIN SUPERUSER`, `ACCOUNT
#: UNLOCK`, a `COMMENT '…'`; PostgreSQL's role options, MySQL's account
#: options) may stand between the name and the clause.
SQL = re.compile(
    r"(?<![\w$])(?:"
    r"(?:ALTER|CREATE)[ \t]++(?:USER|ROLE|LOGIN)[ \t]++(?:IF[ \t]++NOT[ \t]++EXISTS[ \t]++)?"
    rf"{_USER}[ \t]++(?:(?:(?:COMMENT|ATTRIBUTE)[ \t]++(?:'[^'\n]*+'|\S++)"
    r"|ACCOUNT[ \t]++(?:UN)?LOCK|WITH|ENCRYPTED|UNENCRYPTED|(?:NO)?LOGIN|(?:NO)?SUPERUSER"
    r"|(?:NO)?CREATEDB|(?:NO)?CREATEROLE|(?:NO)?INHERIT|(?:NO)?REPLICATION|(?:NO)?BYPASSRLS"
    r")[ \t]++)*+"
    rf"|GRANT[ \t][^;\n]{{0,{SPAN_MAX}}}?[ \t]TO[ \t]++{_USER}[ \t]++(?=IDENTIFIED)"
    rf"){_PASSWORD_CLAUSE}",
    re.IGNORECASE,
)
#: A DML statement the SQL reader owns, by its head.
DML = re.compile(
    rf"(?<![\w$])(?:SELECT[ \t][^;\n]{{0,{SPAN_MAX}}}?[ \t]FROM|UPDATE[ \t]++[\w.$\"`]++[ \t]++SET"
    r"|INSERT[ \t]++INTO|DELETE[ \t]++FROM)[ \t]",
    re.IGNORECASE,
)
#: A literal in a DML comparison: quoted, or one word.
_SQL_VALUE = re.compile(r"""'((?:[^'\n]|'')*+)'|"([^"\n]*+)"|([^\s,;)'"]++)""")
#: A setter call: ``setenv("K", "v")``, ``os.putenv``, ``Setenv``,
#: ``SetEnvironmentVariable``, ``os.environ.setdefault``.
SETTER = re.compile(
    r"(?<![\w$])(?:setenv|putenv|Setenv|SetEnvironmentVariable|setdefault)"
    r"""[ \t]*+\([ \t]*+(["'])([^"'\n]{1,120}+)\1[ \t]*+,[ \t]*+(["'])((?:(?!\3)[^\n])*+)\3""",
    re.IGNORECASE,
)

#: Steps a line read costs beyond its characters, and each character read
#: by one expression (``_line`` runs about four over each line).
LINE_STEPS = 256
CHAR_STEPS = 6


@dataclass(slots=True)
class _Pair:
    key: str
    key_start: int
    value_start: int  # after the separator and its blanks
    query: bool
    sep: str


class Lines:
    """The line reader over ``text``, whose ``blocked`` ranges no value
    reads (sorted, disjoint)."""

    def __init__(
        self,
        text: str,
        blocked: list[tuple[int, int]],
        atoms: Optional[list[tuple[int, int]]] = None,
    ) -> None:
        self.text = text
        self.blocked = blocked
        self.starts = [a for a, _ in blocked]
        self.index = marks.AtomIndex(blocked)
        #: The written marks alone: what a read-ahead stops at. Whether the
        #: next line holds a value is decided by its text, never by which
        #: reader owns it (a region's extent may differ between passes).
        self.steps = 0
        self.spans: list[tuple[int, int, str]] = []
        self.marks = self
        if atoms is not None and atoms != blocked:
            self.marks = Lines(text, atoms)
            self.marks.spans = self.spans  # one reader: its spans are ours

    # -- blocked bytes
    def _block_after(self, at: int) -> int:
        """Where the first blocked range at or after ``at`` starts (a range
        holding ``at`` counts as starting there)."""
        i = bisect.bisect_right(self.starts, at)
        if i and self.blocked[i - 1][1] > at:
            return at
        return self.blocked[i][0] if i < len(self.blocked) else len(self.text)

    def _blocked(self, a: int, b: int) -> bool:
        return self._block_after(a) < b

    def _runs(self, a: int, b: int) -> list[tuple[int, int]]:
        """The unblocked runs of ``[a, b)``."""
        out, at = [], a
        i = max(bisect.bisect_right(self.starts, a) - 1, 0)
        while i < len(self.blocked) and self.blocked[i][0] < b:
            s, e = self.blocked[i]
            if e > at:
                if s > at:
                    out.append((at, s))
                at = max(at, e)
            i += 1
        if at < b:
            out.append((at, b))
        return out

    # -- reading
    def read(self, a: int, b: int) -> None:
        """Read the lines of ``text[a:b]`` (``a`` at a line start; ``b`` at a
        line end or the text's end)."""
        text = self.text
        at = a
        while at < b:
            end = text.find("\n", at, b)
            end = b if end < 0 else end
            self.line(at, end, b)
            at = end + 1

    def _charge(self, a: int, b: int, times: int = 1) -> None:
        """Charge the reading of ``[a, b)``: its unblocked characters only, so
        a second pass, which reads marks where the first read values, is
        charged no more (rule 5)."""
        self.steps += times * CHAR_STEPS * self.index.free(a, b)

    def line(self, a: int, b: int, limit: int) -> None:
        """Read the line ``text[a:b]``; the next line, up to ``limit``, may
        hold its value, unless this line is a comment (one record, read
        alone)."""
        text = self.text
        self.steps += LINE_STEPS
        self._charge(a, b)
        lo = a + _prefix(text, a, b)
        if _COMMENT_LINE.match(text, lo, b):
            limit = b
        statements = self._sql(a, b)
        pairs = self._pairs(lo, b)
        key_starts = [p.key_start for p in pairs]
        # A key inside a value already read is in that value: not read again
        # (a quoted key that is the value, `x.password:"password" = v`, is
        # read both ways: it opens before the string's content).
        read = (lo, lo)
        for i, p in enumerate(pairs):
            if read[0] <= p.key_start < read[1]:
                continue
            owner = _within(statements, p.key_start)
            if owner is not None:
                # One owner: a pair in a SQL statement is the SQL reader's.
                if owner[2] and p.sep == "=":
                    self._sql_value(p, owner[1])
                continue
            if p.key == VERDICT and text[p.value_start - 1 : p.value_start] in " \t":
                if text.find(":", p.key_start, p.value_start) >= 0:
                    continue  # a test runner's `PASS: test_login`
            info = key_info(p.key, query=p.query)
            phrase = _phrase(text, lo, p)
            if phrase != p.key:
                # The word before may make the key another thing, or make a
                # pair with it; it never changes what a key alone names.
                joined = key_info(phrase, query=p.query)
                info = joined if info is None or joined is None else info
            if info is not None:
                read = self._value(p, info, key_starts, i, lo, b, limit)
        self._name_value(pairs, lo, b, limit)
        if "<" in text[a:b]:
            self._xml(a, b, limit)
        self._setter(a, b)

    def _pairs(self, a: int, b: int) -> list[_Pair]:
        text, out = self.text, []
        for m in KEYSEP.finditer(text, a, b):
            if self._blocked(m.start(), m.start("sep")):
                continue  # a key holding a written mark names nothing
            if m.group("q") is not None:
                raw = m.group("q")
                key = raw[2:-2] if raw.startswith("\\") else raw[1:-1]
            else:
                key = _subscript_word(m.group("k"))
            query = m.start() > 0 and text[m.start() - 1] in "?&" and m["sep"] == "="
            value = m.end()
            while value < b and text[value] in " \t":
                value += 1
            out.append(_Pair(key, m.start(), value, query, m["sep"]))
        return out

    def _value(
        self,
        p: _Pair,
        info: Key,
        key_starts: list[int],
        i: int,
        lo: int,
        b: int,
        limit: int,
    ) -> tuple[int, int]:
        """Read the value of ``p``; the part of this line it holds."""
        text = self.text
        v = p.value_start
        prop = _PROPERTY.match(text, v, b)
        if prop is not None:
            v = prop.end()
        if v >= b or text[v] in "\r":
            self._next(p, info, lo, b, limit)
            return b, b
        if text[v] in "[{" and not p.query:
            close = _bracket_end(text, v, b)
            # Closed, with nothing glued after it: `[FILTERED]Hunter2` is one
            # plain value.
            if close is not None and _FOLLOW.match(text, close, b) is not None:
                if text[v] == "{":
                    return v, v  # a mapping: its pairs are read as pairs
                # A one-line list is read item by item, as the structure
                # reader reads a list, whoever owns its bytes.
                self.marks._items(p.key, info, v, close)
                return v, close
        got = self._extent(v, b, key_starts, i, p.query, p.key_start)
        if got is None:
            return v, v
        if self._block_after(got[0]) != got[0]:
            # R13: a value that starts with a written mark is that mark
            self._judged(got[0], got[1], info)
        return got

    def _items(self, key: str, info: Key, a: int, b: int) -> None:
        """The items of the list ``text[a:b]`` (its brackets included), each
        a value; a plain name under `secrets` names a secret."""
        text = self.text
        said = keys.words(key)
        names = bool(said) and said[-1] in NAME_LISTS
        for s, e in _list_items(text, a + 1, b - 1):
            if self._block_after(s) == s:
                continue
            quoted = self._quoted(s, e)
            if quoted is not None:
                s, e = quoted
            elif names and _PLAIN_NAME.fullmatch(text, s, e):
                continue
            elif text[s] in "[{":
                continue
            if e > s:
                self._judged(s, e, info)

    def _extent(
        self,
        v: int,
        b: int,
        key_starts: list[int],
        i: int,
        query: bool,
        key_start: int = -1,
    ) -> Optional[tuple[int, int]]:
        """The value starting at ``v`` on a line ending at ``b``; its key
        starts at ``key_start``."""
        text = self.text
        if (
            key_start > 0
            and text[key_start - 1] in "\"'`"
            and text[key_start] not in "\"'`"
        ):
            # The pair opens a string (`echo "TOKEN=…" >> f`): its value never
            # crosses the quote that closes it (R1).
            close = text.find(text[key_start - 1], v, b)
            if close >= 0:
                b = close
        if query:
            end = v
            while end < b and text[end] not in "&# \t\"'<>":
                end += 1
            return v, min(end, self._block_after(v))
        quoted = self._quoted(v, b)
        if quoted is not None:
            return quoted
        end = b
        # A reference opening the value is one unit: no key inside it ends
        # the value (`$(vault kv get -field=password …)`).
        unit = _unit_end(text, v, b)
        j = bisect.bisect_right(key_starts, max(v, unit - 1), i + 1)
        if j < len(key_starts):
            end = min(end, key_starts[j])
        c = _COMMENT.search(text, v, end)
        if c is not None:
            end = c.start()
        end = min(end, self._block_after(v))
        # A value whose first word is wholly a type literal or a reference is
        # that word (as a written mark is, R13): `${DB_PASSWORD} in the
        # entrypoint`, `true for 14 accounts`.
        first = _FIRST_WORD.match(text, v, end)
        if first is not None and first.end() < end:
            word = text[v : first.end()].rstrip(_TRAIL)
            if values.LITERAL.fullmatch(word) or values.REFERENCE.fullmatch(word):
                end = v + len(word)
        # A closing bracket the value never opened closes what holds it.
        k = v
        depth = 0
        while k < end:
            c2 = text[k]
            if c2 in "([{":
                depth += 1
            elif c2 in ")]}":
                if depth == 0:
                    end = k
                    break
                depth -= 1
            k += 1
        while end > v and text[end - 1] in _TRAIL:
            end -= 1
        return (v, end) if end > v else None

    def _quoted(self, v: int, b: int) -> Optional[tuple[int, int]]:
        text = self.text
        if text.startswith('\\"', v):
            m = _ESCAPED_QUOTED.match(text, v, b)
            inner = 2
        else:
            regex = _QUOTED.get(text[v])
            m = regex.match(text, v, b) if regex is not None else None
            inner = 1
        if m is None:
            return None
        after = m.end()
        if after < b:
            nxt = text[after]
            if _FOLLOW.match(text, after, b) is None or nxt == text[v]:
                if not (nxt == "#" and text[after - 1] in " \t"):
                    return None
        return v + inner, after - inner

    def _judged(self, a: int, b: int, info: Key) -> None:
        text = self.text
        if values.exempt(text[a:b], path_guard=info.path_guard):
            return
        for s, e in self._runs(a, b):
            piece = text[s:e]
            stripped = piece.strip()
            if stripped:
                s += len(piece) - len(piece.lstrip())
                self.spans.append((s, s + len(stripped), info.type))

    def _next(self, p: _Pair, info: Key, lo: int, b: int, limit: int) -> None:
        """A value empty at the line end: the next line's content when it is
        more indented than the key after its prefix, or one bare word."""
        text = self.text
        if b >= limit:
            return
        na = b + 1
        nb = text.find("\n", na, limit)
        nb = limit if nb < 0 else nb
        nlo = na + _prefix(text, na, nb)
        lead = _LEAD.match(text, nlo, nb).end()  # type: ignore[union-attr]
        if lead >= nb or text[lead] in "\r#":
            return
        key_col = p.key_start - lo
        deeper = (lead - nlo) > key_col and text[nlo:lead].strip(" \t") == ""
        if not deeper and _BARE.match(text, nlo, nb) is None:
            return
        if KEYSEP.search(text, lead, nb) is not None and not deeper:
            return
        ahead = self.marks
        if ahead._block_after(lead) == lead:
            return
        end = nb
        while end > lead and text[end - 1] in _TRAIL:
            end -= 1
        self._charge(na, nb)
        quoted = self._quoted(lead, nb)
        a, e = (
            quoted if quoted is not None else (lead, min(end, ahead._block_after(lead)))
        )
        if e > a:
            ahead._judged(a, e, info)

    def _name_value(self, pairs: list[_Pair], lo: int, b: int, limit: int) -> None:
        """``name: K`` then ``value: V``, on this line or the next (R9)."""
        text = self.text
        for i, p in enumerate(pairs):
            if p.key.lower() not in NAME_KEYS:
                continue
            got = self._extent(p.value_start, b, [q.key_start for q in pairs], i, False)
            if got is None:
                continue
            info = key_info(text[got[0] : got[1]])
            if info is None:
                continue
            later = [q for q in pairs[i + 1 :] if q.key.lower() in VALUE_KEYS]
            if later:
                q = later[0]
                self._pair_value(
                    q, info, [r.key_start for r in pairs], pairs.index(q), b
                )
                continue
            if b >= limit:
                continue
            na = b + 1
            nb = text.find("\n", na, limit)
            nb = limit if nb < 0 else nb
            nlo = na + _prefix(text, na, nb)
            if _COMMENT_LINE.match(text, nlo, nb):
                continue
            ahead = self.marks
            nxt = ahead._pairs(nlo, nb)
            self._charge(na, nb)
            for k, q in enumerate(nxt):
                if q.key.lower() in VALUE_KEYS:
                    ahead._pair_value(q, info, [r.key_start for r in nxt], k, nb)
                    break

    def _pair_value(
        self, q: _Pair, info: Key, key_starts: list[int], i: int, b: int
    ) -> None:
        v = q.value_start
        if v >= b or self._block_after(v) == v:
            return
        got = self._extent(v, b, key_starts, i, False)
        if got is not None:
            self._judged(got[0], got[1], info)

    def _xml(self, a: int, b: int, limit: int) -> None:
        text = self.text
        self._charge(a, b, 3)
        # A pair of elements starts on this line and ends on it or the next.
        nxt = text.find("\n", b + 1, limit) if b < limit else -1
        window = limit if b >= limit else (limit if nxt < 0 else nxt)
        for m in _XML_NAME_VALUE.finditer(text, a, window):
            if m.start() >= b:
                break
            if self._blocked(*m.span(1)):
                continue  # a written mark is never a key (rule 1)
            info = key_info(m.group(1).strip())
            if info is not None:
                self._xml_content(m.start(2), m.end(2), info)
        for m in _XML_ATTR.finditer(text, a, b):
            if self._blocked(*m.span(2)):
                continue
            info = key_info(m.group(2))
            if info is None:
                continue
            g = 4 if m.group(4) is not None else 5
            self._xml_content(m.start(g), m.end(g), info)
        for m in XML_OPEN.finditer(text, a, b):
            if self._blocked(m.start(), m.end()):
                continue  # a written mark (`<API_KEY_…>`) is no element
            name = m.group(1)
            info = key_info(name)
            if info is None:
                continue
            close = "</" + name + ">"
            at = m.end()
            stop = cap = min(limit, at + XML_MAX)
            for _ in range(XML_LINES):
                nl = text.find("\n", at, cap)
                if nl < 0:
                    break
                at = nl + 1
            else:
                stop = at
            end = text.find(close, m.end(), stop)
            self._charge(m.end(), stop if end < 0 else end)
            if end < 0:
                continue
            self._xml_content(m.end(), end, info)

    def _xml_content(self, a: int, b: int, info: Key) -> None:
        text = self.text
        cdata = _CDATA.match(text, a, b)
        if cdata is not None:
            a, b = cdata.span(1)
        while a < b and text[a] in " \t\r\n":
            a += 1
        while b > a and text[b - 1] in " \t\r\n":
            b -= 1
        if b > a and self._block_after(a) != a:
            self._judged(a, b, info)

    def _sql(self, a: int, b: int) -> list[tuple[int, int, bool]]:
        """Read the password clauses of the SQL statements on the line, and
        return every statement the SQL reader owns, as ``(start, end,
        dml)``: a password statement to its literal, a DML statement to its
        `;`, the quote that closes the string it opens in, or the line end."""
        text = self.text
        owned: list[tuple[int, int, bool]] = []
        for m in DML.finditer(text, a, b):
            end = b
            if m.start() > a and text[m.start() - 1] in "\"'`":
                close = text.find(text[m.start() - 1], m.end(), b)
                end = close if close >= 0 else b
            semi = text.find(";", m.end(), end)
            owned.append((m.start(), semi if semi >= 0 else end, True))
        for m in SQL.finditer(text, a, b):
            owned.append((m.start(), m.end(), False))
            for g in _LITERAL_GROUPS:
                if m.group(g) is not None:
                    s, e = m.span(g)
                    break
            if e <= s or self._block_after(s) == s:
                continue
            if values.exempt(text[s:e], sql=True):
                continue
            for x, y in self._runs(s, e):
                self.spans.append((x, y, "PASSWORD"))
        owned.sort()
        return owned

    def _sql_value(self, p: _Pair, end: int) -> None:
        """A comparison or assignment in a DML statement: one SQL literal,
        its binds exempt (R2's SQL scope)."""
        m = _SQL_VALUE.match(self.text, p.value_start, end)
        if m is None:
            return
        g = m.lastindex or 0
        s, e = m.span(g)
        info = key_info(p.key)
        if e > s and info is not None and self._block_after(s) != s:
            if not values.exempt(self.text[s:e], sql=True):
                for x, y in self._runs(s, e):
                    self.spans.append((x, y, info.type))

    def _setter(self, a: int, b: int) -> None:
        text = self.text
        for m in SETTER.finditer(text, a, b):
            if self._blocked(*m.span(2)):
                continue
            info = key_info(m.group(2))
            if info is not None and self._block_after(m.start(4)) != m.start(4):
                self._judged(m.start(4), m.end(4), info)


_WORD_BEFORE = re.compile(r"[A-Za-z]++ $")


def _phrase(text: str, lo: int, p: _Pair) -> str:
    """The key with the word one blank before it, when there is one: the
    key rule reads them together (`api key`, `failed password`, `using
    password`)."""
    if (
        p.key_start - lo < 2
        or text[p.key_start - 1] != " "
        or p.key != text[p.key_start : p.key_start + len(p.key)]
    ):
        return p.key
    m = _WORD_BEFORE.search(text, max(lo, p.key_start - 64), p.key_start)
    if m is None or (m.start() > lo and text[m.start() - 1].isalnum()):
        return p.key
    return text[m.start() : p.key_start] + p.key


def _within(ranges: list[tuple[int, int, bool]], at: int):
    """The range of ``ranges`` holding ``at``, if any."""
    for r in ranges:
        if r[0] <= at < r[1]:
            return r
    return None


def _prefix(text: str, a: int, b: int) -> int:
    """The length of the record prefix of the line ``text[a:b]``."""
    m = PREFIX.match(text, a, b)
    return m.end() - a if m is not None else 0


def _unit_end(text: str, v: int, b: int) -> int:
    """Where a reference opening the value at ``v`` ends (``v`` if none):
    ``$(…)`` and ``${…}`` balanced, ``{{…}}`` and a back-quoted run to
    their close."""
    for opener, closer in _UNIT_OPEN.items():
        if text.startswith(opener, v):
            break
    else:
        return v
    b = min(b, v + SPAN_MAX)
    if closer in ")}" and len(opener) == 2:
        depth, k = 0, v + 1
        while k < b:
            c = text[k]
            if c == opener[1]:
                depth += 1
            elif c == closer:
                depth -= 1
                if depth == 0:
                    return k + 1
            k += 1
        return v
    end = text.find(closer, v + len(opener), b)
    return v if end < 0 else end + len(closer)


def _bracket_end(text: str, v: int, b: int) -> Optional[int]:
    """Where the bracket opening at ``v`` closes on the line ending at
    ``b`` (after the close), outside quotes, within ``SPAN_MAX``; None when
    it does not."""
    depth, quote, k = 0, "", v
    b = min(b, v + SPAN_MAX)
    while k < b:
        c = text[k]
        if quote:
            if c == "\\":
                k += 1
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    return None


def _list_items(text: str, a: int, b: int) -> list[tuple[int, int]]:
    """The comma-separated items of ``text[a:b]``, outside quotes and
    nested brackets, each without its blanks."""
    out, depth, quote, start, k = [], 0, "", a, a
    while k <= b:
        c = text[k] if k < b else ","
        if quote:
            if c == "\\":
                k += 1
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == "," and depth == 0:
            s, e = start, k
            while s < e and text[s] in " \t":
                s += 1
            while e > s and text[e - 1] in " \t":
                e -= 1
            if e > s:
                out.append((s, e))
            start = k + 1
        k += 1
    return out


def _subscript_word(key: str) -> str:
    """A key's subscript word when it has one (``os.environ["K"]`` → ``K``)."""
    if key.endswith("]") and "[" in key:
        inner = key[key.index("[") + 1 : -1].strip("\"'")
        if inner:
            return inner
    return key


def may_read(low: str) -> bool:
    """Whether a lower-cased text holds a word that can make the line reader
    find a span."""
    return keys.may_name_secret(low) or any(w in low for w in EXTRA_TRIGGERS)


def read_text(text: str, blocked: list[tuple[int, int]]) -> tuple[list, int]:
    """Every span the line reader finds in ``text`` as a text of its own,
    and the steps it took."""
    lines = Lines(text, blocked)
    lines.read(0, len(text))
    return lines.spans, lines.steps
