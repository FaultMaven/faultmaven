"""The line reader (plan 7 §3 LN): the values on lines no structure region
reads, and in the scalars and comments a region lends it.

    Lines(text, blocked).read(lo, hi) -> [(start, end, type)], steps

A line is read for every ``key<sep>value`` pair on it, not only the first:

- a key (``KEYSEP``) is a run of key characters (letters, digits, ``_ - . /
  @ $``) with at most one subscript (``os.environ["K"]``, ``user[password]``:
  its word is the key; an index, ``password[0]`` or ``password#2``, names an
  item of the key), or a quoted word; a separator is ``=``, ``:=``, ``=>``,
  or ``:`` before a blank, the line end, a quote or a bracket, or glued to
  anything but ``/``, ``:``, ``\\``, a digit or a blank. A run of non-blank
  characters ending in ``: `` that holds another separator is also one key,
  as a YAML parser reads it (``user_token=token: v``), and ends the values
  inside it;
- the key is judged by the key rule (``keys.key_info``), a URL query key
  (after ``?`` or ``&``) as one. The word one blank before it may make a
  pair with it (``api key``) or make it another thing (``keys.NOT_BEFORE``:
  ``using password``), never when a value read on the line holds that word;
  a pair that is a ``--from-file=`` flag's value names a file;
- the value (rule 4, R1) starts after the separator, its blanks and a YAML
  node property followed by more text. A value opening with a quote (``"``,
  ``'``, a back-quote, or ``\\"`` from a string not decoded) that the same
  quote closes before a blank, ``, ; ) ] }``, ``: ``, a quote of another
  kind, ``#`` after a blank or the line end, is the string's content; a
  quote never closed on the line is a delimiter. Any other value runs to the
  first of: the next ``key<sep>`` after its first character, a blank and
  ``#``, a blocked byte, the close of a ``[`` or ``{`` the line opened before
  the value, or the line end, less trailing blanks, ``,`` and ``;``. A
  bracket the line did not open before it, or a quote, changes nothing;
- a value empty at the line end is read on the next line (``_next``): when
  that line is more indented after its prefix (the value of its first pair,
  when it opens a nested mapping), or is one bare word;
- judged by the value rule (``values.exempt``), and cut around blocked bytes.

Also: a name/value pair over one or two lines (``name: K`` then ``value:
V``, R9), XML elements and attributes (``XML``), SQL statements with a
statement head (``SQL``, then ``SQL_MORE``: ``REPLACE '…'`` and further
accounts), and setter calls (``SETTER``).

A line is read in full only when it can give a span (``_may_yield``): a
trigger word outside every mark running on to a separator, or a SQL word, a
``<``, a ``(`` or a name/value word on it; the skip is charged as the read.
A line holding no blocked byte, read without looking past it, is kept by
its text (``MEMO_LINES``), and a repeat is given its spans and steps.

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
    rf"|(?<![{_KEY_CHARS}\]])(?P<k>[{_KEY_CHARS}]++(?:{_SUBSCRIPT}|#\d{{1,9}}+)?)"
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
_FOLLOW = re.compile(r"""[ \t,;)\]}"'`]|:(?=[ \t]|$)|$""")
_COMMENT = re.compile(r"[ \t]#")
#: The trigger words, then the rest of a key (a phrase key's second word
#: included: `api key`) and its separator (``Lines._may_yield``).
_LINE_TRIGGER = re.compile(
    "|".join([keys.trigger_pattern(), *map(re.escape, EXTRA_TRIGGERS)])
)
#: A trigger word's key tail to a separator: the key characters after it
#: (``_KEY_RUN``, one run per line read once: every trigger in a run ends
#: there), then one more word, a subscript or an index, and closing quotes;
#: or a quoted key's rest (``QUOTED_TAIL``, bounded).
_KEY_RUN = re.compile(r"[\w.\-/@$]*+")
_AFTER_RUN = re.compile(
    r"""(?: [\w.\-/@$]++)?(?:\[[^\]\n]{0,120}+\]|#\d{1,9}+)?"""
    r"""(?:\\?["'`\]]){0,2}+[ \t]*+[:=>]"""
)
#: A YAML key written as one run (``_YAML_RUN``) that holds the trigger's
#: word, or follows it by one blank (a phrase key): a run ending in `:`.
_YAML_TAIL = re.compile(r"(?:[^ \t\n]{2,}+| [^ \t\n]++)(?<=:)")
_QUOTED_TAIL = re.compile(r"""(?:[^"\n]{0,120}+"|[^'\n]{0,120}+')[ \t]*+[:=>]""")
#: Flags whose `key=path` value names a file holding the key (kubectl).
_FILE_FLAGS = ("--from-file=", "--from-env-file=")
#: A YAML key written as one non-blank run: ``_pairs``.
_YAML_RUN = re.compile(r"(?<![^ \t])([^ \t\n:]++(?::[^ \t\n:]++)*+):(?=[ \t]|$)")
_INNER_SEP = re.compile(r"[=:]")
_BRACKET_CHAR = re.compile(r"[\[\]{}]")
#: A word a SQL head or DML statement starts with: the SQL reader runs only
#: on a line holding one.
SQL_HINTS = ("select", "update", "insert", "delete", "alter", "create", "grant")
_OPENER = {"]": "[", "}": "{"}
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
#: What makes a line worth a full read besides a keyed trigger
#: (``_may_yield``): a SQL word, a name/value word, a setter's `(`, a `<`.
#: A SQL word starts a word, as every ``SQL`` and ``DML`` statement does.
_SQL_WORD = r"(?<![\w$])(?:" + "|".join(SQL_HINTS) + ")"
_SQL_HINT = re.compile(_SQL_WORD)
_SETTER_WORDS = ("setenv", "putenv", "setenvironmentvariable", "setdefault")
_HINT = re.compile("|".join([_SQL_WORD, *NAME_KEYS, *_SETTER_WORDS, "<"]))
#: (a) A trigger's key read where it stands: the separator ``KEYSEP`` takes.
_KEY_CHAR_EXTRA = "_.-/@$"
_NONBLANK = re.compile(r"[^ \t\n]*+")
#: A test runner's verdict (`--- PASS: TestLogin`), not a password key, as in
#: a structure region (``structure.VERDICT``).
VERDICT = "PASS"
#: A reference that opens a value is read whole, as one unit.
_UNIT_OPEN = {"$(": ")", "${": "}", "{{": "}}", "`": "`"}
_UNIT_FIRST = frozenset(k[0] for k in _UNIT_OPEN)
#: The characters a balanced reference's depth moves on, by its closer.
_UNIT_BRACKET = {")": re.compile(r"[()]"), "}": re.compile(r"[{}]")}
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
    rf"{_USER}[ \t]++(?:(?:(?:COMMENT|ATTRIBUTE)[ \t]++(?:'[^']{{0,8192}}+'|\S++)"
    r"|ACCOUNT[ \t]++(?:UN)?LOCK|WITH|ENCRYPTED|UNENCRYPTED|(?:NO)?LOGIN|(?:NO)?SUPERUSER"
    r"|(?:NO)?CREATEDB|(?:NO)?CREATEROLE|(?:NO)?INHERIT|(?:NO)?REPLICATION|(?:NO)?BYPASSRLS"
    r")[ \t]++)*+"
    rf"|GRANT[ \t][^;\n]{{0,{SPAN_MAX}}}?[ \t]TO[ \t]++{_USER}[ \t]++(?=IDENTIFIED)"
    rf"){_PASSWORD_CLAUSE}",
    re.IGNORECASE,
)
#: Where an ``SQL`` statement can start: every alternative opens so. A line
#: is searched for these, and ``SQL`` matched at each, so no scan runs past
#: the line to find a statement that does not start on it.
_SQL_HEAD = re.compile(r"(?<![\w$])(?:ALTER|CREATE|GRANT)[ \t]", re.IGNORECASE)
#: What may follow a password clause in the same statement, each read in
#: turn: MySQL's `REPLACE '<current>'`, and another account's clause after
#: a comma (`CREATE USER a IDENTIFIED BY 'x', b IDENTIFIED BY 'y'`).
SQL_MORE = re.compile(
    rf"[ \t]++REPLACE[ \t]++{_quoted_literal('4')}"
    rf"|[ \t]*+,[ \t]*+{_USER}[ \t]++{_PASSWORD_CLAUSE}",
    re.IGNORECASE,
)
_MORE_GROUPS = _LITERAL_GROUPS + tuple(f"{g}4" for g in ("s", "d", "dollar"))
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

#: The lines whose reading is kept by text (``Lines.line``), and their
#: longest.
MEMO_LINES = 4096
MEMO_LENGTH = 512
#: A value judged under a key is judged once a call by its text (a value
#: repeated through a log is common), up to this long.
EXEMPT_MEMO_LENGTH = 256
#: Steps a line read costs beyond its characters, and each character read
#: by one expression (``_line`` runs about four over each line).
LINE_STEPS = 256
CHAR_STEPS = 6
#: A value judged under a key (its extent, phrase and value rule): its
#: measured cost past its characters' (bounds ``line-many-keys``).
VALUE_STEPS = 512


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
        self._bracket_line, self._closes = -1, {}  # ``_brackets`` of a line
        self._line = (-1, -1)  # the line being read
        self._encl_line = -1  # ``_enclosing``'s line, and its map
        self._encl: tuple[list[int], list[Optional[int]]] = ([], [])
        self._run_ends: list[tuple[int, int]] = []  # YAML keys of this line
        self._run_starts: list[int] = []  # their starts, for a bisect
        self._synced = 0  # the spans ``_read_here`` has merged
        self._read_starts: list[int] = []
        self._read_ends: list[int] = []
        self._closes_at: dict[str, tuple[int, int, int]] = {}  # ``_find_close``
        self._memo: dict[str, tuple[list[tuple[int, int, str]], int]] = {}
        self._ahead = False  # this line's read looked past it
        self._lowered: Optional[str] = None  # ``keys.lower(text)``, once
        self._free = (0, 0)  # ``_block_after``'s last free stretch
        self._exempt: dict[tuple[str, bool], bool] = {}  # ``_judged``'s verdicts
        self.marks = self
        if atoms is not None and atoms != blocked:
            self.marks = Lines(text, atoms)
            self.marks.spans = self.spans  # one reader: its spans are ours

    # -- blocked bytes
    def _block_after(self, at: int) -> int:
        """Where the first blocked range at or after ``at`` starts (a range
        holding ``at`` counts as starting there). The last free stretch
        found is kept: every position in it has the same answer."""
        lo, hi = self._free
        if lo <= at < hi:
            return hi
        i = bisect.bisect_right(self.starts, at)
        if i and self.blocked[i - 1][1] > at:
            return at
        hi = self.blocked[i][0] if i < len(self.blocked) else len(self.text)
        self._free = (at, hi)
        return hi

    def _read_here(self, at: int) -> bool:
        """Whether a value read on this line holds ``at``: to the quote test
        that byte is a mark's edge, as pass 2 sees it (rule 5). The line's
        spans are kept merged, sorted by start."""
        starts, ends = self._read_starts, self._read_ends
        for x, y, _ in self.spans[self._synced :]:
            i = bisect.bisect_left(starts, x)
            if i and ends[i - 1] >= x:
                i -= 1
                x = starts[i]
            j = i
            while j < len(starts) and starts[j] <= y:
                y = max(y, ends[j])
                j += 1
            starts[i:j], ends[i:j] = [x], [y]
        self._synced = len(self.spans)
        i = bisect.bisect_right(starts, at)
        return i > 0 and at < ends[i - 1]

    def _blocked(self, a: int, b: int) -> bool:
        return self._block_after(a) < b

    def _runs(self, a: int, b: int) -> list[tuple[int, int]]:
        """The unblocked runs of ``[a, b)``."""
        if a < b and self._block_after(a) >= b:
            return [(a, b)]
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
        alone). A line holding no blocked byte, read without reading past
        it, is a function of its text: its spans and steps are kept by text
        (``MEMO_LINES`` lines of at most ``MEMO_LENGTH``) and a repeat is
        given them, charged the same steps, without being read again."""
        if a < b and self._block_after(a) == a:
            # (c1) A line every byte of which is blocked (a region owns it)
            # gives nothing: no key, head or tag on it is this reader's.
            i = bisect.bisect_right(self.starts, a)
            if self.blocked[i - 1][1] >= b:
                self.steps += LINE_STEPS
                return
        key = self.text[a:b]
        memo = len(key) <= MEMO_LENGTH and not self._blocked(a, b)
        if memo:
            hit = self._memo.get(key)
            if hit is not None:
                spans, steps = hit
                self.spans.extend((a + x, a + y, kind) for x, y, kind in spans)
                self.steps += steps
                return
        n, before = len(self.spans), self.steps
        self._ahead = False
        self._read_line(a, b, limit)
        if memo and not self._ahead and len(self._memo) < MEMO_LINES:
            self._memo[key] = (
                [(x - a, y - a, kind) for x, y, kind in self.spans[n:]],
                self.steps - before,
            )

    def _read_line(self, a: int, b: int, limit: int) -> None:
        text = self.text
        self._line = (a, b)
        self._run_ends, self._run_starts = [], []
        self._synced, self._read_starts, self._read_ends = len(self.spans), [], []
        self.steps += LINE_STEPS
        self._charge(a, b)
        if not self._may_yield(a, b):
            return
        lo = a + _prefix(text, a, b)
        if _COMMENT_LINE.match(text, lo, b):
            limit = b
        statements = self._sql(a, b) if self._sql_hint(a, b) else []
        pairs = self._pairs(lo, b)
        key_starts = [p.key_start for p in pairs]
        # A key inside a value already read is in that value: not read again
        # (a quoted key that is the value, `x.password:"password" = v`, is
        # read both ways: it opens before the string's content).
        read, judged = (lo, lo), set()
        for i, p in enumerate(pairs):
            if read[0] <= p.key_start < read[1]:
                continue
            owner = _within(statements, p.key_start) if statements else None
            if owner is not None:
                # One owner: a pair in a SQL statement is the SQL reader's.
                if owner[2] and p.sep == "=":
                    self._sql_value(p, owner[1])
                continue
            if text.endswith(_FILE_FLAGS, lo, p.key_start):
                continue  # `--from-file=password=./pw.txt` names a file
            if p.key == VERDICT and text[p.value_start - 1 : p.value_start] in " \t":
                if text.find(":", p.key_start, p.value_start) >= 0:
                    continue  # a test runner's `PASS: test_login`
            info = key_info(p.key, query=p.query)
            phrase = (
                _phrase(text, lo, p)
                if p.key_start - lo >= 2 and text[p.key_start - 1] == " "
                else p.key
            )
            word = p.key_start - len(phrase) + len(p.key)
            if phrase != p.key and not self._read_here(word):
                # The word before, when no value read on this line holds it,
                # may make a pair with the key (`api key`) or make the key
                # another thing (``keys.NOT_BEFORE``: `using password`).
                if info is None:
                    info = key_info(phrase, query=p.query)
                else:
                    before, own = keys.words(text[word : p.key_start]), keys.words(
                        p.key
                    )
                    if before and own and (before[-1], own[0]) in keys.NOT_BEFORE:
                        info = None
            if info is not None and p.value_start not in judged:
                judged.add(p.value_start)  # a YAML key and its last pair
                self.steps += VALUE_STEPS
                read = self._value(p, info, key_starts, i, lo, b, limit)
        self._name_value(pairs, lo, b, limit)
        if text.find("<", a, b) >= 0 and any(
            text.find("<", x, y) >= 0 for x, y in self._runs(a, b)
        ):
            self._xml(a, b, limit)  # a `<` a mark holds opens no tag (rule 5)
        if text.find("(", a, b) >= 0:
            self._setter(a, b)

    def _sql_hint(self, a: int, b: int) -> bool:
        """The line holds a SQL word: its statements are looked for."""
        return _SQL_HINT.search(self._low(), a, b) is not None

    def _low(self) -> str:
        """The text lower-cased offset for offset (``keys.lower``), once."""
        if self._lowered is None:
            self._lowered = keys.lower(self.text)
        return self._lowered

    def _may_yield(self, a: int, b: int) -> bool:
        """Whether the line can give a span: a trigger word outside every
        mark that runs on, through key characters, to a separator (a key
        that can name a secret), or a word or character another form starts
        with (SQL, a tag, a setter, a name/value pair). Charged as the read
        it skips, so it moves no step."""
        text = self.text
        low = self._low()
        # (c1') Only the bytes no mark or region holds are searched: a word
        # or `<` on a blocked byte starts no form of this reader's.
        runs = ((a, b),) if self._block_after(a) >= b else self._runs(a, b)
        for x0, y0 in runs:
            if _HINT.search(low, x0, y0) is not None:
                return True
        run_end, run_ok = -1, False
        for x0, y0 in runs:
            for m in _LINE_TRIGGER.finditer(low, x0, y0):
                x, y = m.start(), m.end()
                if y > run_end:
                    run_end = _KEY_RUN.match(text, y, b).end()
                    run_ok = _AFTER_RUN.match(text, run_end, b) is not None
                if _QUOTED_TAIL.match(text, y, b):
                    return True
                if (run_ok or _YAML_TAIL.match(text, run_end, b)) and _keyed(
                    text, a, x, run_end, b
                ):
                    return True
        return False

    def _pairs(self, a: int, b: int) -> list[_Pair]:
        text, out = self.text, []
        for m in KEYSEP.finditer(text, a, b):
            if self._blocked(m.start(), m.start("sep")):
                continue  # a key holding a written mark names nothing
            raw, plain, sep = m.group("q", "k", "sep")
            if raw is not None:
                key = raw[2:-2] if raw.startswith("\\") else raw[1:-1]
            elif plain.endswith("]") or "#" in plain:
                key = _subscript_word(plain)
            else:
                key = plain
            start = m.start()
            query = start > 0 and sep == "=" and text[start - 1] in "?&"
            value = m.end()
            while value < b and text[value] in " \t":
                value += 1
            out.append(_Pair(key, start, value, query, sep))
        # A run of non-blank characters ending in `: ` that holds another
        # separator is a YAML key as a whole (`user_token=token: v`), as a
        # parser reads it: read beside the pairs inside it, whose values it
        # ends (``_extent``).
        runs = []
        for m in _YAML_RUN.finditer(text, a, b):
            if _INNER_SEP.search(text, m.start(), m.end(1)) is None:
                continue
            if self._blocked(m.start(), m.end(1)):
                continue
            value = m.end()
            while value < b and text[value] in " \t":
                value += 1
            runs.append(_Pair(m.group(1), m.start(), value, False, ":"))
            self._run_ends.append((m.start(), m.end(1)))
            self._run_starts.append(m.start())
        if runs:
            out = sorted(out + runs, key=lambda p: (p.key_start, -len(p.key)))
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
        # A YAML node property (`password: !!str v`) only after a `:`: after
        # `=` or in a query, `!Winter2026` is the value.
        prop = (
            _PROPERTY.match(text, v, b)
            if p.sep == ":" and text[v : v + 1] in ("&", "!")
            else None
        )
        if prop is not None:
            v = prop.end()
        if v >= b or text[v] in "\r":
            self._next(p, info, lo, b, limit)
            return b, b
        if text[v] in "[{" and not p.query:
            if self._bracket_line != lo:
                self._bracket_line, self._closes = lo, _brackets(text, lo, b)
            close = self._closes.get(v)
            if close is not None and close - v > SPAN_MAX:
                close = None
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
        starts at ``key_start``. None when the line ends first."""
        text = self.text
        if v >= b:
            return None  # `name=` at the end of the text
        if (
            key_start > 0
            and text[key_start - 1] in "\"'`"
            and text[key_start] not in "\"'`"
            and not self._read_here(key_start - 1)
        ):
            # The pair opens a string (`echo "TOKEN=…" >> f`): its value never
            # crosses the quote that closes it (R1).
            close = _closing_quote(text, text[key_start - 1], v, b)
            if close >= 0:
                b = close
        if query:
            end = v
            while end < b and text[end] not in "&# \t\"'<>":
                end += 1
            return v, min(end, self._block_after(v))
        first = text[v]
        if first in "\"'`\\":
            quoted = self._quoted(v, b)
            if quoted is not None:
                return quoted
            if first in "\"'" and text.find(first, v + 1, b) < 0 and v + 1 < b:
                v += 1  # a quote never closed on the line is a delimiter
        end = b
        k = bisect.bisect_left(self._run_starts, v) - 1
        if k >= 0 and v < self._run_ends[k][1]:
            end = self._run_ends[k][1]  # a value inside a YAML key ends with it
        # A reference opening the value is one unit: no key inside it ends
        # the value (`$(vault kv get -field=password …)`).
        unit = v
        if text[v] in _UNIT_FIRST:
            unit, read = _unit_end(text, v, b)
            self._charge(v, read)  # the search for its close
        j = bisect.bisect_right(key_starts, max(v, unit - 1), i + 1)
        if j < len(key_starts):
            end = min(end, key_starts[j])
        c = _COMMENT.search(text, v, end)
        if c is not None:
            end = c.start()
        end = min(end, self._block_after(v))
        # A bracket opened before the value on the line closes it: the value
        # of `{password: x}` ends at the `}`; an unopened closer is the
        # value's (`Xy7)pQ9zz`).
        close = self._enclosing(v)
        if close is not None and close < end:
            end = close
        while end > v and text[end - 1] in _TRAIL:
            end -= 1
        return (v, end) if end > v else None

    def _enclosing(self, v: int) -> Optional[int]:
        """Where the innermost `[` or `{` opened before ``v`` on this line
        closes, if it closes after ``v``: from the line's matched brackets
        (``_brackets``), each segment between two brackets mapped to its
        innermost open pair's close, built once a line."""
        lo, b = self._line
        if not lo <= v < b:
            return None
        if self._encl_line != lo:
            self._encl_line, at, encl = lo, [], []
            if self._bracket_line != lo:
                self._bracket_line, self._closes = lo, _brackets(self.text, lo, b)
            stack: list[int] = []
            for m in _BRACKET_CHAR.finditer(self.text, lo, b):
                k = m.start()
                if k in self._closes:
                    stack.append(self._closes[k] - 1)
                elif stack and stack[-1] == k:
                    stack.pop()
                at.append(k)
                encl.append(stack[-1] if stack else None)
            self._encl = at, encl
        at, encl = self._encl
        i = bisect.bisect_right(at, v - 1) - 1
        return encl[i] if i >= 0 else None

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
        value = text[a:b]
        memo = len(value) <= EXEMPT_MEMO_LENGTH
        said = self._exempt.get((value, info.path_guard)) if memo else None
        if said is None:
            said = values.exempt(value, path_guard=info.path_guard)
            if memo and len(self._exempt) < MEMO_LINES:
                self._exempt[(value, info.path_guard)] = said
        if said:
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
        self._ahead = True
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
        pair = KEYSEP.search(text, lead, nb)
        if pair is not None and not deeper:
            return  # a line of its own pairs
        if pair is not None and pair.start() == lead:
            # A nested mapping's first line: its value is the secret's, its
            # key and separator are not (`password:\n  tok: V`).
            lead = pair.end()
            while lead < nb and text[lead] in " \t":
                lead += 1
            if lead >= nb:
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
        key_starts = [p.key_start for p in pairs]
        # The first `value` pair after each pair, found once from the right.
        after: list[int] = [-1] * len(pairs)
        nxt = -1
        for k in range(len(pairs) - 1, -1, -1):
            after[k] = nxt
            if pairs[k].key.lower() in VALUE_KEYS:
                nxt = k
        for i, p in enumerate(pairs):
            if p.key.lower() not in NAME_KEYS:
                continue
            if p.value_start >= b:
                continue  # (crash fix) `name:` at the text's end names nothing
            got = self._extent(p.value_start, b, key_starts, i, False)
            if got is None:
                continue
            info = key_info(text[got[0] : got[1]])
            if info is None:
                continue
            if after[i] >= 0:
                self._pair_value(pairs[after[i]], info, key_starts, after[i], b)
                continue
            if b >= limit:
                continue
            self._ahead = True
            na = b + 1
            nb = text.find("\n", na, limit)
            nb = limit if nb < 0 else nb
            nlo = na + _prefix(text, na, nb)
            if _COMMENT_LINE.match(text, nlo, nb):
                continue
            ahead = self.marks
            nxt_pairs = ahead._pairs(nlo, nb)
            self._charge(na, nb)
            for k, q in enumerate(nxt_pairs):
                if q.key.lower() in VALUE_KEYS:
                    ahead._pair_value(q, info, [r.key_start for r in nxt_pairs], k, nb)
                    break
            # A later name on this line reads the same next line: once.
            return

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
        self._ahead = True  # an element may close on a later line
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
            end = self._find_close(close, m.end(), stop)
            if end < 0:
                continue
            self._xml_content(m.end(), end, info)

    def _find_close(self, close: str, a: int, b: int) -> int:
        """``text.find(close, a, b)``, each close tag's last answer kept as
        ``(since, upto, at)``: the first one in ``[since, upto)`` is at
        ``at`` (-1: none). A search from a later start reuses it and reads
        only what it has not, so a line of open tags is read once; only
        what is read is charged."""
        start = a
        hit = self._closes_at.get(close)
        if hit is not None and hit[0] <= a:
            since, upto, at = hit
            if at >= a:
                return at if at + len(close) <= b else -1
            if at < 0:
                if b <= upto:
                    return -1
                start = max(a, upto - len(close) + 1)
        at = self.text.find(close, start, b)
        self._closes_at[close] = (a, b, at)
        self._charge(start, b if at < 0 else at + len(close))
        return at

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
        # A statement may run on past the line (a `COMMENT '…'` holding a
        # key block): it is read from the line it starts on.
        reach = min(len(text), b + XML_MAX)
        at = a
        for head in _SQL_HEAD.finditer(text, a, b):
            if head.start() < at:
                continue  # inside the statement just read
            m = SQL.match(text, head.start(), reach)
            if m is None:
                continue
            at = end = m.end()
            self._sql_literal(m, _LITERAL_GROUPS)
            more = SQL_MORE.match(text, end, reach)
            while more is not None and more.end() > end:
                self._sql_literal(more, _MORE_GROUPS)
                end = more.end()
                more = SQL_MORE.match(text, end, reach)
            if end > b:
                self._ahead = True
            owned.append((m.start(), min(end, b), False))
        owned.sort()
        return owned

    def _sql_literal(self, m: re.Match[str], groups: tuple[str, ...]) -> None:
        """The literal a password clause names, a password unless written
        or exempt (a bind)."""
        for g in groups:
            if m.group(g) is not None:
                s, e = m.span(g)
                break
        else:
            return
        if e <= s or self._block_after(s) == s:
            return
        if values.exempt(self.text[s:e], sql=True):
            return
        for x, y in self._runs(s, e):
            self.spans.append((x, y, "PASSWORD"))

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


def _unit_end(text: str, v: int, b: int) -> tuple[int, int]:
    """Where a reference opening the value at ``v`` ends (``v`` if none):
    ``$(…)`` and ``${…}`` balanced, ``{{…}}`` and a back-quoted run to
    their close; and how far the search read, to be charged."""
    for opener, closer in _UNIT_OPEN.items():
        if text.startswith(opener, v):
            break
    else:
        return v, v
    b = min(b, v + SPAN_MAX)
    if closer in ")}" and len(opener) == 2:
        depth = 0
        for m in _UNIT_BRACKET[closer].finditer(text, v + 1, b):
            if m.group() == closer:
                depth -= 1
                if depth == 0:
                    return m.end(), m.end()
            else:
                depth += 1
        return v, b
    end = text.find(closer, v + len(opener), b)
    return (v, b) if end < 0 else (end + len(closer), end + len(closer))


def _closing_quote(text: str, quote: str, v: int, b: int) -> int:
    """The first ``quote`` in ``text[v:b]`` no backslash escapes, within
    ``SPAN_MAX``, or -1."""
    b = min(b, v + SPAN_MAX)
    at = text.find(quote, v, b)
    while at > v and text[at - 1] == "\\":
        at = text.find(quote, at + 1, b)
    return at


def _brackets(text: str, a: int, b: int) -> dict[int, int]:
    """Each bracket of ``text[a:b]`` that its matching bracket closes, by
    where it opens, to just past its close: one pass with a stack, quotes
    not considered; a closer of the wrong kind clears the stack."""
    out: dict[int, int] = {}
    stack: list[int] = []
    for m in _BRACKET_CHAR.finditer(text, a, b):
        c, at = m.group(), m.start()
        if c in "[{":
            stack.append(at)
        elif stack and text[stack[-1]] == _OPENER[c]:
            out[stack.pop()] = at + 1
        else:
            stack.clear()
    return out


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
    """A key's subscript word when it has one (``os.environ["K"]`` → ``K``);
    an index names an item of the key (``password[0]``, ``password#2``)."""
    if key.endswith("]") and "[" in key:
        inner = key[key.index("[") + 1 : -1].strip("\"'")
        if inner.isdigit():
            return key[: key.index("[")]
        if inner:
            return inner
    hash_at = key.rfind("#")
    if hash_at > 0 and key[hash_at + 1 :].isdigit():
        return key[:hash_at]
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


def cannot_yield(content: str) -> int:
    """(b) For a text holding no written mark: 0 when a line of it may give
    a span (``Lines._may_yield``), else the steps ``read_text`` charges for
    reading it (every line skipped by the pre-check)."""
    low = keys.lower(content)
    if _HINT.search(low) is not None:
        return 0
    n = len(content)
    run_end, run_ok = -1, False
    la, lb = 0, -1  # the line holding the trigger
    for m in _LINE_TRIGGER.finditer(low):
        x, y = m.start(), m.end()
        if x > lb:
            la = content.rfind("\n", 0, x) + 1
            lb = content.find("\n", y)
            lb = n if lb < 0 else lb
            run_end = -1
        if y > run_end:
            run_end = _KEY_RUN.match(content, y, lb).end()
            run_ok = _AFTER_RUN.match(content, run_end, lb) is not None
        if _QUOTED_TAIL.match(content, y, lb):
            return 0
        if (run_ok or _YAML_TAIL.match(content, run_end, lb)) and _keyed(
            content, la, x, run_end, lb
        ):
            return 0
    breaks = content.count("\n")
    lines = breaks + (0 if content.endswith("\n") else 1)
    return LINE_STEPS * lines + CHAR_STEPS * (n - breaks)


def _keyed(text: str, a: int, x: int, run_end: int, b: int) -> bool:
    """(a) Whether the trigger at ``x``, whose key characters run to
    ``run_end``, may stand in a key the key rule reads, or be the word a
    phrase key starts with. False only where every pair that could hold it
    is known here and none names a secret: the run starts the line or
    follows a blank; no YAML key written as one run holds it; no key
    follows it by one blank; and the plain key at the run, with its
    subscript or index and the word before it, names nothing or has no
    separator."""
    s = x
    while s > a:
        c = text[s - 1]
        if c.isalnum() or c in _KEY_CHAR_EXTRA:
            s -= 1
        else:
            break
    if s > a and text[s - 1] not in " \t":
        return True  # glued to something before it: read in full
    nb = _NONBLANK.match(text, run_end, b).end()
    if nb - 1 > run_end and text[nb - 1] == ":" and _INNER_SEP.search(text, s, nb - 1):
        return True  # a YAML key written as one run holds it
    if (
        text.startswith(" ", run_end)
        and run_end + 1 < b
        and text[run_end + 1] not in " \t"
    ):
        at = run_end + 1  # a key one blank on: the trigger's word may make a phrase
        if KEYSEP.match(text, at, b) is not None:
            return True
        nb = _NONBLANK.match(text, at, b).end()
        if text[nb - 1] == ":" and _INNER_SEP.search(text, at, nb - 1):
            return True
    m = KEYSEP.match(text, s, b)
    if m is None:
        # No pair at the run: `key:8080`, `key ==`, `key and`. A closing
        # quote or bracket after it may end a longer key: read in full.
        c = text[run_end : run_end + 1]
        return c not in " \t" and _SEP_AT.match(text, run_end, b) is None
    key = m.group("k")
    if m.end("k") != run_end:
        key = _subscript_word(key)  # a subscript or an index
        if not text.startswith(key, s):
            return key_info(key) is not None  # a subscript word: no phrase
    if key_info(key) is not None:
        return True
    if s - a >= 2 and text[s - 1] == " ":
        w = _WORD_BEFORE.search(text, max(a, s - 64), s)
        if w is not None and not (w.start() > a and text[w.start() - 1].isalnum()):
            return key_info(text[w.start() : s] + key) is not None
    return False


#: Blanks then one separator character: the plain tail of a key.
_SEP_AT = re.compile(r"[ \t]*+[:=>]")
