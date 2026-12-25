"""The line reader (plan 7 §3 LN): the values on lines no structure region
reads, and in the scalars and comments a region lends it.

    Lines(text, blocked).read(lo, hi) -> spans: [(start, end, type)]

A line is read for every ``key<sep>value`` pair on it, not only the first:

- a key (``KEYSEP``) is a run of key characters (letters, digits, ``_ - . /
  @ $``) with at most one subscript (``os.environ["K"]``: its word is
  the key; an index, ``password[0]`` or ``password#2``, names an
  item of the key), or a quoted word; a separator is ``=``, ``:=``, ``=>``,
  or ``:`` before a blank, the line end, a quote or a bracket, or glued to
  anything but ``/``, ``:``, ``\\`` or a number a value cannot be told from
  (a port, a time, a date, a duration: ``_DIGIT_VALUE``). A run of non-blank
  characters ending in ``: `` that holds another separator is also one key,
  as a YAML parser reads it (``user_token=token: v``), and ends the values
  inside it; a quoted key that holds a separator is also read as a string;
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
  bracket the line did not open before it, or a quote, changes nothing, but
  no key inside a string or a reference that opens the value ends it;
- a value empty at the line end is read on the next line (``_next``): when
  that line is more indented after its prefix (the value of its first pair,
  when it opens a nested mapping), or is one bare word;
- judged by the value rule (``values.exempt``), and cut around blocked bytes.

Also: a name/value pair over one or two lines (``name: K`` then ``value:
V``, R9), XML attributes and elements (``_elements``), SQL statements with a
statement head (``SQL``, then ``SQL_MORE``: ``REPLACE '…'`` and further
accounts), and setter calls (``SETTER``).

A byte is the first value's that holds it, left to right. What decides a
reading (a bracket, a quote, a tag, a ``;``, a statement head) is looked for
only on bytes no value before it holds, since those are a mark's on the next
pass; and no limit is counted in characters or lines, since a mark written
before it would move it. A SQL statement owns no bytes: it only says how a
pair in one of its clauses is judged (``_sql_value``).

A line is read in full only when it can give a span (``_may_yield``): a
trigger word outside every mark running on to a separator, or a SQL word, a
``<``, a ``(`` or a name/value word on it.
A line holding no blocked byte, read without looking past it, is kept by
its text (``MEMO_LINES``), and a repeat is given its spans.

``blocked``: sorted, disjoint ranges no value may start in or run into: the
written marks (atoms), and the bytes a structure region owns. A key holding
a blocked byte is no key (rule 1). A record's prefix (``PREFIX``: an RFC 3339
or syslog timestamp, a docker compose service gutter) is measured once and
sets a line's indentation for the next-line and pair rules.

Commands (``commands``): the secrets a client or a flag is given as words are
read in step with the line's pairs, over the command line's every record when a
``\\`` joins them (``_shell_for``); a list's elements are a command's words
(``_lists``, ``_items_run``). On a command line a ``NAME=value`` is one shell
word (R12); any other line's is read to its end.
"""

from __future__ import annotations

import bisect
import re
import string
from dataclasses import dataclass
from typing import Callable, Collection, Iterator, Optional

from faultmaven.infrastructure.security.secrets import (
    clock,
    code,
    commands,
    forms,
    keys,
    marks,
    values,
)
from faultmaven.infrastructure.security.secrets.keys import Key, key_info

#: The words besides the key rule's that make a line worth reading: a SQL
#: statement's ``IDENTIFIED BY``, and the close of a `<name>`'s `<value>`.
_KEYED_TRIGGERS = ("identified", "</value")
EXTRA_TRIGGERS = (*_KEYED_TRIGGERS, *forms.TRIGGERS)

_KEY_CHARS = r"\w.\-/@$"
_SUBSCRIPT = r"""\[(?:"[^"\n\]]*+"|'[^'\n\]]*+'|[\w.\-]*+)\]"""
#: A value led by a digit, glued after a `:` (`password:12345678`): not a
#: port, a line number, a time, a date or a duration.
_DIGIT_VALUE = (
    r"(?!(?:\d{1,5}+|\d{1,2}+(?::\d\d)++(?:[.,]\d++)?+"
    r"|\d{4}-\d\d-\d\d(?:[T_]\d[\d:.,+Z\-]*+)?+"
    r"|(?:\d++(?:\.\d++)?+(?:[mun]?s|[mhdwy]))++)"
    rf"(?:(?![^\s,;:)\]}}\"'`<>|&])|(?={marks.WRITTEN_RE.pattern})))\d"
)
#: A key and its separator. A plain key starts where a run of key characters
#: starts, so a failed match costs its run once.
KEYSEP = re.compile(
    r"(?:"
    rf"(?P<q>\\\"[^\"\\\n]++\\\"|\"[^\"\n]++\"|'[^'\n]++')"
    rf"|(?<![{_KEY_CHARS}\]])(?P<k>[{_KEY_CHARS}]++(?:{_SUBSCRIPT}|#\d{{1,9}}+)?)"
    r")"
    rf"[ \t]*+(?P<sep>:=|=>|=(?!=(?:[\s=]|$)|[~>])|(?<![ \t])=(?=~)|:(?=[ \t]|$|[^/:\\\d\s?]|\\[\"']|{_DIGIT_VALUE}))"
)
#: A plain key right after a written mark: a mark ends a word, whatever its
#: last character (``KEYSEP`` refuses a key glued after a `]`).
_KEYSEP_AFTER_MARK = re.compile(
    KEYSEP.pattern.replace(rf"(?<![{_KEY_CHARS}\]])", "", 1)
)
#: A separator right after a written mark: the mark ends a key (S-L2).
_MARK_SEP = re.compile(KEYSEP.pattern[KEYSEP.pattern.index("[ \\t]*+(?P<sep>") :])
#: The end of a label with a key glued after it (`[pid 7]password=x`), and the
#: label, or the run of them, that ends there.
_LABELLED = re.compile(r"\](?=[A-Za-z_])")
_LABELS = re.compile(r"(?:\[[^\[\]\n]{0,64}+\])++\Z")
_LABELS_AT_MOST = 200
#: ``KEYSEP`` and the blanks after the separator: where the value starts.
_KEYSEP_VALUE = re.compile(KEYSEP.pattern + r"[ \t]*+")
#: A key whose opening quote was cut off with the start of its line.
_HALF_KEY = re.compile(
    rf"[ \t]*+(?P<k>[{_KEY_CHARS}]++)\\*+[\"'][ \t]*+(?P<sep>[:=])(?=[ \t\"'\\])[ \t]*+"
)
#: What stands before a flag an argument parser complains about.
_FLAG_SAID = re.compile(r"\bargument (?:-\w/)?-*$")
#: A YAML node property before a value: skipped when text follows it.
#: Neither an anchor nor a tag holds a flow indicator (`&x9, "k"`), and one
#: holding a separator is text a key may stand in.
_PROPERTY = re.compile(
    r"(?:&[^\s:=,\[\]{}]*+|!(?:[^\s:=,\[\]{}]|:(?=\S))*+)[ \t]++(?=\S)"
)
#: A character no usual tag or anchor name holds (``property_is_text``).
_NOT_A_NAME = re.compile(r"[^A-Za-z_.:/!\-]")
#: A quoted value, by its opening quote; ``'`` doubles to escape itself.
_QUOTED = {
    '"': re.compile(r'"(?:[^"\\\n]|\\.)*+"'),
    "'": re.compile(r"'(?:[^'\n]|'')*+'"),
    "`": re.compile(r"`[^`\n]*+`"),
}
_ESCAPED_QUOTED = re.compile(r'\\"(?:[^"\\\n]|\\[^"\n])*+\\"')
#: What a string inside another, both quoted alike, starts with.
_NESTED = re.compile(r"[\w$!@#%^*~\[{\\\-]")
#: The shapes whose span is a URL's password (``shapes.py``).
#: What a string opens with, never the empty text at a line's end.
QUOTE_PAIR = ('"', "'")
URL_TYPES = frozenset(("DATABASE_URL", "CREDENTIAL_URL"))
#: A run of one quote, and what stands before one that opens a string.
_QUOTE_RUN = re.compile(r"""(["'])\1*+""")
_STRING_START = frozenset(" \t=:([{,;|&\"'`")
#: What may end a value inside its line, besides a key and a region: a quote or
#: what escapes one, a comment, a closing bracket.
_SIGN = re.compile(r"""["'`\\#\]}]""")
#: What may follow a quoted value's close quote.
_FOLLOW = re.compile(r"""[ \t,;)\]}"'`]|:(?=[ \t]|$)|$""")
_COMMENT = re.compile(r"[ \t]#")
#: The trigger words, then the rest of a key (a phrase key's second word
#: included: `api key`) and its separator (``Lines._may_yield``).
#: Not the forms' own (``forms.TRIGGERS``), read whatever this finds: one that
#: starts with a blank or a `:` stops the scan at every one on the line.
_LINE_TRIGGER = re.compile(
    "|".join([keys.trigger_pattern(), *map(re.escape, _KEYED_TRIGGERS)])
)
#: What follows a trigger's run of key characters (``_KEY_RUN``) when it is
#: a plain key's end: one more word (a phrase key), a subscript or an index,
#: closing quotes, then the separator.
_KEY_RUN = re.compile(r"[\w.\-/@$]*+")
_AFTER_RUN = re.compile(
    r"""(?: [\w.\-/@$]++)?(?:\[[\w.\-]*+\]|#\d{1,9}+)?"""
    r"""(?:\\?["'`\]]){0,2}+[ \t]*+[:=>]"""
)
#: What closes a quoted key or a quoted subscript, whatever stands between
#: its word and the quote (`x["PASS&salt"]`).
_QUOTE_ENDS_KEY = re.compile(r"""["']\]?[ \t]*+[:=>]""")
#: Flags whose `key=path` value names a file holding the key (kubectl).
_FILE_FLAGS = ("--from-file=", "--from-env-file=")
_FILE_FLAG = "--from-"
#: A YAML key written as one non-blank run: ``_pairs``.
_YAML_RUN = re.compile(r"(?<![^ \t\n])([^ \t\n:]++(?::[^ \t\n:]++)*+):(?=[ \t]|$)")
#: What may stand between a value's start and the mark that is its value.
_LEADS = frozenset(" \t()[]{}<>,;")
_INNER_SEP = re.compile(r"[=:]")
_BRACKET_CHAR = re.compile(r"[\[\]{}]")
#: A word a SQL head or DML statement starts with: the SQL reader runs only
#: on a line holding one.
SQL_HINTS = ("select", "update", "insert", "delete", "alter", "create", "grant")
_OPENER = {"]": "[", "}": "{"}
_COMMENT_LINE = re.compile(r"[ \t]*+#")
#: A list under `secrets` or `credentials` names secrets (``structure``).
NAME_LISTS = ("secrets", "credentials")
PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_TRAIL = " \t\r,;"
#: A YAML block scalar's header, alone on its line after the key.
#: Its comment is not matched to the line end: a key in it is read as a
#: key, and each header costs constant work.
_BLOCK_HEADER = re.compile(r"[|>](?:[+-][1-9]?|[1-9][+-]?)?(?:[ \t]++#|[ \t]*+\r?$)")
_HEADER_LINE = re.compile(_BLOCK_HEADER.pattern, re.MULTILINE)
#: What follows a `'` that closes a string a URL sits in.
_QUOTE_CLOSES = frozenset(" \t\r,;)]}>\"'`")
#: The characters of a URL, or of a form's body (``Lines._in_url``).
_URL_CHARS = re.compile(r"[^\s\"'`]++")
_TAG = re.compile(r"</?[A-Za-z][\w:\-]*+[ /]*+>")
#: Words with commas and no blank between them, a flag among them.
_COMMA_RUN = re.compile(
    r"(?<![^\s\"'`\[\](){}])[^\s\"'`\[\](){},]++"
    r"(?:,(?!-)[^\s\"'`\[\](){},]*+)*+,-[^\s\"'`\[\](){}]*+"
)
#: The same words, each quoted, no bracket around them.
_COMMA_STRINGS = re.compile(r"""(?<!\\)"[^"\n]*+"(?:,[ ]?"[^"\n]*+")++""")
_COMMA_LISTS = (
    (",-", _COMMA_RUN, re.compile(r"[^,]++")),
    ('"-', _COMMA_STRINGS, re.compile(r'"[^"\n]*+"')),
)
#: What a key that ends the value before it follows (``Lines._value_ends``).
_KEY_DELIMITERS = frozenset(" \t,;\"'`([{")
#: What such a key reads as when nothing but a sign parts it from the value:
#: a name (`;Database=`, `,DB_HOST=`), not a piece of a strong password
#: (`k9;S2B=Em`, `x,G=$M`).
_GLUED_NAME = re.compile(
    r"[\"']?(?:[A-Z]{3,}+|[A-Z][A-Z0-9]++(?=_[A-Z])|[A-Z]?[a-z]{2,}+(?:[A-Z][a-z]++)*+)"
    r"(?:[ _.\-]?(?:[A-Z]++|[A-Z]?[a-z]++(?:[A-Z][a-z]++)*+))*+[0-9]{0,3}+[\"']?[ \t]*+[:=]"
)
#: A record's prefix: an RFC 3339 / ISO timestamp, a syslog header, or a
#: docker compose service gutter, each with the blank after it.
PREFIX = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d++)?+(?:Z|[+-]\d\d:?\d\d)?+[ \t]"
    r"|[A-Z][a-z]{2}[ \t]++\d{1,2}[ \t]\d\d:\d\d:\d\d[ \t]\S++[ \t][^:\s]++:[ \t]"
    r"|[\w.\-]++[ \t]++\|[ \t]"
)
_LEAD = re.compile(r"[ \t]*+(?:-[ \t]++)?")
#: The word a statement starts with whose `:` opens a block.
_STATEMENT = re.compile(
    r"[ \t]*+(?:if|elif|else|while|for|with|def|case|match|except|when|class)[ \t(]"
)
#: Two plain words side by side, of which neither joins an expression's parts:
#: a sentence's (`with the root password:`).
_PROSE = re.compile(
    r"(?<![\w.\"'(])(?!(?:not|and|or|is|in|as|await|lambda|async|del|if|else)\b)[A-Za-z]++"
    r"[ \t]++(?!(?:not|and|or|is|in|as|if|else)\b)[A-Za-z]"
)


def opens_block(line: str) -> bool:
    """Whether ``line``, up to its last key, is a statement whose `:` opens a
    block (`if not token:`): the line after it is no value."""
    m = _STATEMENT.match(line)
    return m is not None and _PROSE.search(line, m.end()) is None


_BLANKS = re.compile(r"[ \t]*+")
#: What may follow a call's `)`.
_AFTER_CALL = re.compile(r"$|[\s;,:)\]}]|\.[A-Za-z_]\w*+[(.]")
#: A call's keyword, before the literal it gives.
_KEYWORD = re.compile(r"(\w+)[ \t]*=[ \t]*[rbfu]?[\"'`]\Z")
_DASHES = re.compile(r"(?:-(?:[ \t]++|$))*+")
_BARE = re.compile(r"[ \t]*+[^\s]++[ \t\r]*+$")
NAME_KEYS = ("name",)
#: What makes a line worth a full read besides a keyed trigger
#: (``_may_yield``): a SQL word, a name/value word, a setter's `(`, a `<`.
#: A SQL word starts a word, as every ``SQL`` and ``DML`` statement does.
_SQL_WORD = r"(?<![\w$])(?:" + "|".join(SQL_HINTS) + ")"
#: A password clause's first word, on a line that may hold no statement
#: head: its statement is looked for on the lines before (``Lines._sql``).
_CLAUSE_WORDS = ("identified", "password")
_CLAUSE_WORD = r"(?<![\w$])(?:identified|password[ \t]++(?:['$]|for[ \t]))"
_SETTER_WORDS = ("setenv", "putenv", "setdefault")  # `setEnvironmentVariable` too


#: Those of a hint's words the engine looks for in every text.
_WANTED = frozenset(EXTRA_TRIGGERS)


class _Hint:
    """A search for one of ``words`` by ``regex``, which matches only where
    one of them stands: each word is found first (a substring search is a
    fraction of a regex's scan of a long line), the regex only after.
    ``standing`` gives those a text holds at all: a line is searched for these
    only."""

    __slots__ = ("words", "regex")

    def __init__(self, words: tuple[str, ...], pattern: str) -> None:
        self.words, self.regex = words, re.compile(pattern)

    def standing(self, low: str, here: Optional[Collection[str]]) -> tuple[str, ...]:
        """``here``: the engine's trigger words in the text, if it looked."""
        if here is None:
            return tuple([w for w in self.words if w in low])
        return tuple(
            [w for w in self.words if (w in here if w in _WANTED else w in low)]
        )

    def search(self, low: str, a: int, b: int, words: tuple[str, ...]):
        for w in words:
            if low.find(w, a, b) >= 0:
                return self.regex.search(low, a, b)
        return None


_SQL_HINT = _Hint(SQL_HINTS + _CLAUSE_WORDS, _SQL_WORD + "|" + _CLAUSE_WORD)
_HINT = _Hint(
    SQL_HINTS + _CLAUSE_WORDS + NAME_KEYS + _SETTER_WORDS + ("<", *forms.QUERIES),
    "|".join(
        [_SQL_WORD, _CLAUSE_WORD, *NAME_KEYS, *_SETTER_WORDS, "<", *forms.QUERIES]
    ),
)
#: (a) A trigger's key read where it stands: the separator ``KEYSEP`` takes.
_KEY_CHAR_EXTRA = "_.-/@$"
_NONBLANK = re.compile(r"[^ \t\n]*+")
#: An ARN's parts that are key words, and what stands before one.
_ARN_PARTS = ("secret",)
_ARN = re.compile(r"arn:aws[\w\-:*/.]*+")
#: A test runner's verdict (`--- PASS: TestLogin`, `PASS: test_login`), not a
#: password key, here and in a structure region.
VERDICT = "PASS"
#: A reference that opens a value is read whole, as one unit.
_UNIT_OPEN = {"$(": ")", "${": "}", "{{": "}}", "`": "`"}
_UNIT_FIRST = frozenset(k[0] for k in _UNIT_OPEN)
#: The characters a balanced reference's depth moves on, by its closer.
_UNIT_BRACKET = {
    ")": re.compile(r"[()]"),
    "}": re.compile(r"[{}]"),
    "]": re.compile(r"[\[\]]"),
}
_NONE: dict[int, int] = {}

VALUE_KEYS = ("value",)

#: XML: an element whose name the key rule reads holds its value, up to its
#: close tag; no other tag stands between (``Lines._elements``). A `<` that
#: opens no whole tag on its line is text.
_XML_TOKEN = re.compile(
    r"<(?:(?P<comment>!--)|(?P<cdata>!\[CDATA\[)|(?P<other>[?!])"
    r"|/(?P<close>[A-Za-z_][\w.\-:]*+)[ \t]*+>"
    r"|(?P<open>[A-Za-z_][\w.\-:]*+)(?:[ \t][^<>\n]*+)?(?P<empty>/)?>)"
)
#: A tag with attributes (a quoted one may hold a `<` or `>`), and each one.
_XML_TAG = re.compile(
    r"""<\w[\w.\-:]*+[ \t]++""" r"""((?:=[ \t]*+(?:"[^"\n]*+"|'[^'\n]*+')|[^<>\n])*+)"""
)
_XML_ATTR = re.compile(
    r"""(?<![\w.\-:])([\w.\-:]++)[ \t]*+=[ \t]*+(?:"([^"\n]*+)"|'([^'\n]*+)')"""
)
_ATTR_PART = re.compile(r"[.\-:]")
_XML_TEXT = re.compile(r">([^<\n]*+)</")

#: SQL: a statement head (A6), then the literal its password clause names.
_NAME = r"""(?:"[^"\n]++"|'[^'\n]++'|`[^`\n]++`|[\w$]++)"""
_USER = rf"{_NAME}(?:@{_NAME})?"


def _quoted_literal(n: str) -> str:
    """A quoted SQL literal, its groups suffixed ``n``; of a dollar-quoted
    one, its opening tag (``Lines._literal`` finds the close)."""
    return (
        rf"(?:[eEnN]?'(?P<s{n}>(?:[^'\n]|'')*+)'"
        rf'|"(?P<d{n}>[^"\n]*+)"'
        rf"|(?P<dollar{n}>\$\w*+\$))"
    )


#: The literal a password clause names: after `PASSWORD [=]` a quoted one;
#: after `IDENTIFIED [WITH plugin] BY`, a quoted one, the quoted hash after
#: `VALUES`, or one bare word, never `RANDOM`, `VALUES` or `PASSWORD`.
_PASSWORD_CLAUSE = (
    rf"(?:PASSWORD[ \t\r\n]*+=?[ \t\r\n]*+{_quoted_literal('1')}"
    rf"|IDENTIFIED[ \t\r\n]++(?:WITH[ \t\r\n]++{_NAME}[ \t\r\n]++)?BY[ \t\r\n]++"
    rf"(?:VALUES[ \t\r\n]++{_quoted_literal('2')}"
    rf"|(?:PASSWORD[ \t\r\n]++)?(?:{_quoted_literal('3')}"
    r"|(?!(?:RANDOM|VALUES|PASSWORD)(?![\w$]))(?P<w>[\w$]++))))"
)
#: A statement head (A6): option words (`WITH LOGIN SUPERUSER`, `ACCOUNT
#: UNLOCK`, a `COMMENT '…'`; PostgreSQL's role options, MySQL's account
#: options) may stand between the name and the clause.
SQL = re.compile(
    r"(?<![\w$])(?:"
    r"(?:ALTER|CREATE)[ \t\r\n]++(?:USER|ROLE|LOGIN)[ \t\r\n]++(?:IF[ \t\r\n]++NOT[ \t\r\n]++EXISTS[ \t\r\n]++)?"
    rf"{_USER}[ \t\r\n]++(?:(?:(?:COMMENT|ATTRIBUTE)[ \t\r\n]++(?:'[^']*+'|\S++)"
    r"|ACCOUNT[ \t\r\n]++(?:UN)?LOCK|WITH|ENCRYPTED|UNENCRYPTED|(?:NO)?LOGIN|(?:NO)?SUPERUSER"
    r"|(?:NO)?CREATEDB|(?:NO)?CREATEROLE|(?:NO)?INHERIT|(?:NO)?REPLICATION|(?:NO)?BYPASSRLS"
    r")[ \t\r\n]++)*+"
    rf"){_PASSWORD_CLAUSE}"
    # MySQL's `SET PASSWORD FOR 'u'@'h' = 'x'` (or `= PASSWORD('x')`).
    rf"|(?<![\w$])SET[ \t]++PASSWORD[ \t]++FOR[ \t]++{_USER}[ \t]*+=[ \t]*+"
    rf"(?:PASSWORD\([ \t]*+)?{_quoted_literal('5')}",
    re.IGNORECASE,
)
#: Where an ``SQL`` statement can start: every alternative opens so. A line
#: is searched for these, and ``SQL`` matched at each, so no scan runs past
#: the line to find a statement that does not start on it.
_SQL_HEAD = re.compile(
    r"(?<![\w$])(?:(?:ALTER|CREATE|GRANT)[ \t]|SET[ \t]++PASSWORD[ \t]++FOR[ \t])",
    re.IGNORECASE,
)
_HEAD_WORDS = ("alter", "create", "grant")
#: A password clause opening its line (after blanks and role words): its
#: statement head is looked for on the lines before (``Lines._sql_before``).
#: Only there: `password` is on most lines a trigger opens, and a line read
#: with the lines before it is not kept by its text (``Lines.line``).
_CLAUSE_LEAD = re.compile(
    r"[ \t]*+(?:(?:WITH|ENCRYPTED|UNENCRYPTED|LOGIN)[ \t]++)*+"
    r"(?:IDENTIFIED[ \t\r]|IDENTIFIED$|PASSWORD[ \t]++['$])",
    re.IGNORECASE | re.MULTILINE,
)
#: A `GRANT`'s grantee before its password clause: the clause is read after
#: the first one that follows the head with no `;` between.
_GRANT_TO = re.compile(
    rf"[ \t]TO[ \t\r\n]++{_USER}[ \t\r\n]++(?=IDENTIFIED){_PASSWORD_CLAUSE}",
    re.IGNORECASE,
)
_TO = re.compile(r"[ \t]TO[ \t\r\n]", re.IGNORECASE)
_DOLLAR_TAG = re.compile(r"(?=(\$\w*+\$))")
#: What may follow a password clause in the same statement, each read in
#: turn: MySQL's `REPLACE '<current>'`, and another account's clause after
#: a comma (`CREATE USER a IDENTIFIED BY 'x', b IDENTIFIED BY 'y'`).
SQL_MORE = re.compile(
    rf"[ \t\r\n]++REPLACE[ \t\r\n]++{_quoted_literal('4')}"
    rf"|[ \t\r\n]*+,[ \t\r\n]*+{_USER}[ \t\r\n]++{_PASSWORD_CLAUSE}",
    re.IGNORECASE,
)
#: The words that open a DML statement and its clauses (``_Dml``).
_DML_WORD = re.compile(
    r"(?<![\w$])(?:(?P<select>SELECT(?=[ \t]))|(?P<from>FROM(?=[ \t]))"
    r"|(?P<update>UPDATE[ \t]++[\w.$\"`]++[ \t]++SET(?=[ \t]))"
    r"|(?P<insert>INSERT[ \t]++INTO(?=[ \t]))|(?P<delete>DELETE[ \t]++FROM(?=[ \t]))"
    r"|(?P<where>WHERE(?=[ \t(])))|(?P<end>;)",
    re.IGNORECASE,
)
_DML_HEADS = ("select", "update", "insert", "delete")
#: The word or `,` right before a key in a DML clause.
_CLAUSE_LINK = re.compile(r"(?:^|[^\w$])(set|update|where|and|or|not|on)$|[,(]$")
#: What a DML clause's value is written with: a string literal with its
#: prefix (`E'…'`, `N'…'`), a dollar tag, a bracket or an operator, a word.
_SQL_TOKEN = re.compile(
    r"""[ \t]*+(?:(?P<escaped>[eE]'(?P<e>(?:[^'\\\n]|''|\\.)*+)')"""
    r"""|(?P<quoted>(?:[nNbBxX]|[uU]&|_\w++[ \t]*+)?'(?P<s>(?:[^'\n]|'')*+)')"""
    r"""|"(?P<d>[^"\n]*+)"|(?P<tag>\$\w*+\$)|(?P<open>\()|(?P<close>\))"""
    r"""|(?P<end>[,;])|(?P<op>\|\||\+)|(?P<word>[^\s,;()'"|]++|\S))"""
)
#: What may stand right after a string literal in SQL.
_SQL_AFTER = " \t\r,;)|+\"'`:\\"
_SQL_CLAUSE = frozenset(
    "where and or on from set returning limit order group union".split()
)
#: A setter call: ``setenv("K", "v")``, ``os.putenv``, ``Setenv``,
#: ``SetEnvironmentVariable``, ``os.environ.setdefault``.
SETTER = re.compile(
    r"(?<![\w$])(?:setenv|putenv|Setenv|SetEnvironmentVariable|setdefault)"
    r"""[ \t]*+\([ \t]*+(["'])([^"'\n]{1,120}+)\1[ \t]*+,[ \t]*+(["'])((?:(?!\3)[^\n])*+)\3""",
    re.IGNORECASE,
)

#: The lines whose reading is kept by text (``Lines.line``).
MEMO_LINES = 4096
#: A value judged under a key is judged once a call by its text (a value
#: repeated through a log is common), up to this long; so is a structure's
#: scalar the line reader reads (``structure._Walker.lend``).
EXEMPT_MEMO_LENGTH = 256


#: A line that is one element of a list: a YAML item at its column, or a
#: quoted string and a comma.
_ITEM = re.compile(
    r"""([ \t]*+(?:-[ \t]++(?=[^"'])|(?:-[ \t]++)?(?=["'])))"""
    r"""("(?:[^"\\\n]|\\.)*+"|'[^'\n]*+'|[^\s"',\[{#][^\s,]*+)(?:[ \t]*+,)?[ \t\r]*+$"""
)

#: Such a line holding one plain word.
_LONE = re.compile(r"""[ \t]*+(?:-[ \t]++)?(["']?)[A-Za-z][\w-]*+\1,?[ \t\r]*+""")


def _string_at(text: str, v: int, b: int) -> Optional[re.Match]:
    """The string that opens at ``v`` and closes before ``b``, its quotes
    included, whatever follows it."""
    if text.startswith('\\"', v):
        return _ESCAPED_QUOTED.match(text, v, b)
    regex = _QUOTED.get(text[v])
    return regex.match(text, v, b) if regex is not None else None


class _Pairs(list):
    """A line's pairs, and the starts of the keys a written mark holds
    (``marked``): no pair, but each ends the value before it."""

    __slots__ = ("marked",)

    def __init__(self) -> None:
        super().__init__()
        self.marked: list[int] = []


@dataclass(slots=True)
class _Pair:
    key: str
    key_start: int
    value_start: int  # after the separator and its blanks
    query: bool
    sep: str


@dataclass(slots=True)
class _Statement:
    """A password statement: its literals, and where it ends."""

    literals: list[tuple[int, int]]
    end: int


@dataclass(slots=True)
class _Element:
    """An open XML element: what its name (or the `<name>` before it, for a
    `<value>`) names, where its text starts and, once read, its CDATA and the
    one element in it. ``blank_from``: where what must be blank starts.
    ``until``: the close of the comment or CDATA the cursor is in."""

    name: str
    info: Optional[Key]
    start: int
    parent: Optional["_Element"] = None
    named: Optional[Key] = None
    child: Optional[tuple[int, int]] = None
    cdata: Optional[tuple[int, int]] = None
    until: str = ""
    blank_from: int = -1

    def __post_init__(self) -> None:
        self.blank_from = self.start


class _Row:
    """A line's brackets, `GRANT` clauses and dollar tags, each matched once
    a line, however many values ask where theirs close."""

    __slots__ = (
        "_firsts",
        "text",
        "a",
        "b",
        "_closes",
        "_after",
        "_open",
        "_pairs",
        "_grants",
        "_tags",
        "_quote_runs",
        "_strings",
        "_opens_from",
        "_closer",
        "_called",
        "_calls",
    )

    def __init__(self, text: str, a: int, b: int) -> None:
        self.text, self.a, self.b = text, a, b
        self._closes: Optional[dict[int, int]] = None
        #: Each bracket's place, and the first closer from it on that nothing
        #: after it opens.
        self._after: Optional[tuple[list[int], list[int]]] = None
        self._firsts: Optional[tuple[int, int]] = None
        self._open: list = [None]  # ``enclosing``: what is open, by bracket
        self._pairs: dict[str, dict[int, int]] = {}
        self._grants: Optional[list[re.Match[str]]] = None
        self._tags: Optional[dict[str, list[int]]] = None
        #: ``string_at``: each run of one quote, and what string is open
        #: before it.
        self._quote_runs: Optional[list[tuple[int, int]]] = None
        self._strings: list[str] = [""]
        self._opens_from = -1
        self._closer: Optional[int] = None
        self._calls: Optional[bool] = None
        self._called: Optional[list[tuple[int, int]]] = None  # ``argument``

    def string_at(self, k: int, held: Callable[[int], bool]) -> str:
        """The quote of the string ``k`` stands in (none: ""). A quote opens
        one where a word starts (``_STRING_START``) and one of its kind
        closes it before what may follow a value (``_FOLLOW``); a doubled
        one is the string's text. A quote a value read before ``k`` holds is
        none, as on the next pass."""
        text, states = self.text, self._strings
        if self._quote_runs is None:
            # One quote a `\\` escapes opens and closes nothing, held or not.
            self._quote_runs = [
                (x, y)
                for x, y in map(
                    re.Match.span, _QUOTE_RUN.finditer(text, self.a, self.b)
                )
                if y - x > 1 or x == self.a or text[x - 1] != "\\"
            ]
        runs = self._quote_runs
        if not runs:
            return ""
        while len(states) > 1 and runs[len(states) - 2][0] >= k:
            states.pop()
        while len(states) <= len(runs) and runs[len(states) - 1][0] < k:
            x, y = runs[len(states) - 1]
            opened, first = states[-1], x
            if held(y - 1):
                states.append(opened)
                continue
            if y - x > 1 and held(x):
                first = y - 1
                while not held(first - 1):
                    first -= 1
            elif x > self.a and text[x - 1] == "\\":
                first += 1  # escaped
            if (y - first) % 2:
                if not opened:
                    if first == self.a or (
                        first == x and text[x - 1] in _STRING_START and not held(x - 1)
                    ):
                        opened = text[x]
                elif text[x] == opened and _FOLLOW.match(text, y, self.b):
                    opened = ""
            states.append(opened)
        return states[-1]

    @property
    def quoted(self) -> bool:
        """Whether a quote on the line may open a string (``string_at``)."""
        return bool(self._quote_runs)

    @property
    def closes(self) -> dict[int, int]:
        """Each `[` or `{` its matching bracket closes, to just past the
        close: a closer of the wrong kind clears what is open. Quotes are
        not considered."""
        if self._closes is None:
            out: dict[int, int] = {}
            stack: list[int] = []
            text, b = self.text, self.b
            first = min(k if k >= 0 else b for k in self._openers())
            for m in _BRACKET_CHAR.finditer(text, first, b):
                c, at = m.group(), m.start()
                if c in "[{":
                    stack.append(at)
                elif stack and self.text[stack[-1]] == _OPENER[c]:
                    out[stack.pop()] = at + 1
                else:
                    stack.clear()
            self._closes = out
        return self._closes

    @property
    def opens_from(self) -> int:
        """Where the brackets and blanks the line ends in start: a value that
        opens from there on holds nothing else."""
        if self._opens_from < 0:
            line = self.text[self.a : self.b]
            line = line[:-1] if line.endswith("\r") else line
            self._opens_from = self.a + len(line.rstrip("[{ \t"))
        return self._opens_from

    @property
    def closer(self) -> int:
        """Where the line's last `]` or `}` is (none: -1): no bracket is
        closed past it."""
        if self._closer is None:
            text, a, b = self.text, self.a, self.b
            self._closer = max(text.rfind("]", a, b), text.rfind("}", a, b))
        return self._closer

    def _openers(self) -> tuple[int, int]:
        """Where the line's first `[` and its first `{` are (none: -1)."""
        if self._firsts is None:
            text, a, b = self.text, self.a, self.b
            self._firsts = text.find("[", a, b), text.find("{", a, b)
        return self._firsts

    def enclosing(self, v: int, held: Callable[[int], bool]) -> Optional[int]:
        """Where the innermost `[` or `{` open at ``v`` closes, if it does.
        A bracket a value read before ``v`` holds opens and closes nothing,
        as on the next pass."""
        if self.closer < v or all(k < 0 or k >= v for k in self._openers()):
            return None
        if self._after is None:
            at = [m.start() for m in _BRACKET_CHAR.finditer(self.text, self.a, self.b)]
            after, place = [-1] * (len(at) + 1), {k: i for i, k in enumerate(at)}
            for i in range(len(at) - 1, -1, -1):
                if self.text[at[i]] in _OPENER:
                    after[i] = at[i]
                elif at[i] in self.closes:
                    after[i] = after[place[self.closes[at[i]] - 1] + 1]
            self._after = at, after
        at, after = self._after
        close = after[bisect.bisect_left(at, v)]
        if close < 0:
            return None  # nothing after ``v`` closes one opened before it
        # ``_open[i]`` is what is open after ``i`` brackets, innermost first
        # (a linked list). A value may start before the last one asked for (a
        # YAML key's value is read before those of the pairs inside the key):
        # only the brackets between the two are read again.
        states = self._open
        while len(states) > 1 and at[len(states) - 2] >= v:
            states.pop()
        opened = states[-1]
        for i in range(len(states) - 1, len(at)):
            k = at[i]
            if k >= v:
                break
            c = self.text[k]
            # A closer with nothing open changes nothing, held or not.
            if (opened or c in "[{") and not held(k):
                if c in "[{":
                    opened = k, opened
                else:
                    match = opened and self.text[opened[0]] == _OPENER[c]
                    opened = opened[1] if match else None
            states.append(opened)
        if not opened:
            return None
        return close if self.text[opened[0]] == _OPENER[self.text[close]] else None

    def pairs(self, kind: str) -> dict[int, int]:
        """Each opener of ``kind`` (`()`, `{}`) that closes, no other kind
        considered, to just past its close."""
        out = self._pairs.get(kind)
        if out is None:
            out, stack = {}, []
            for m in _UNIT_BRACKET[kind[1]].finditer(self.text, self.a, self.b):
                if m.group() == kind[0]:
                    stack.append(m.start())
                elif stack:
                    out[stack.pop()] = m.end()
            self._pairs[kind] = out
        return out

    def units(self) -> dict[int, int]:
        """The ``pairs`` of `()` and `[]` in one: made once, as every value of
        the line asks."""
        out = self._pairs.get("([")
        if out is None:
            out = self._pairs["(["] = {**self.pairs("()"), **self.pairs("[]")}
        return out

    @property
    def calls(self) -> bool:
        """Whether a `(` or `[` stands on the line."""
        if self._calls is None:
            paren = self.text.find("(", self.a, self.b) >= 0
            self._calls = paren or self._openers()[0] >= 0
        return self._calls

    def argument(self, k: int) -> bool:
        """Whether ``k`` stands directly in the parentheses of a call: a name
        glued before the `(` (not `$(…)`, nor a subshell)."""
        return self.call(k) >= 0

    def call(self, k: int) -> int:
        """The `(` of the call that ``k`` is directly an argument of, or -1."""
        if self._called is None:
            self._called = []
            stack: list[int] = []
            for m in _UNIT_BRACKET[")"].finditer(self.text, self.a, self.b):
                at = m.start()
                if m.group() == "(":
                    stack.append(at)
                elif stack:
                    stack.pop()
                top = stack[-1] if stack else -1
                call = top > self.a and (
                    self.text[top - 1].isalnum() or self.text[top - 1] == "_"
                )
                self._called.append((at, top if call else -1))
        i = bisect.bisect_left(self._called, (k, -1)) - 1
        return self._called[i][1] if i >= 0 else -1

    def grantee(self, head: int, semi: int) -> Optional[re.Match[str]]:
        """The first grantee with a password clause after a `GRANT` at
        ``head`` and before ``semi``."""
        if self._grants is None:
            hits = _TO.finditer(self.text, self.a, self.b)
            got = [_GRANT_TO.match(self.text, h.start()) for h in hits]
            self._grants = [m for m in got if m is not None]
        i = bisect.bisect_right(self._grants, head, key=re.Match.start)
        if i < len(self._grants) and self._grants[i].start() < semi:
            return self._grants[i]
        return None

    def dollar(self, tag: str, at: int) -> int:
        """Where the dollar tag ``tag`` next stands from ``at`` on, or -1."""
        if self._tags is None:
            self._tags = {}
            for m in _DOLLAR_TAG.finditer(self.text, self.a, self.b):
                self._tags.setdefault(m.group(1), []).append(m.start())
        places = self._tags.get(tag, [])
        i = bisect.bisect_left(places, at)
        return places[i] if i < len(places) else -1


class _Dml:
    """The DML statement a line's pairs stand in, word by word, left to
    right. It owns no byte: it says only which `=` pairs stand in its
    clauses, whose value is one SQL literal (S3a)."""

    __slots__ = ("lines", "text", "a", "words", "head", "select", "where", "stop", "b")

    def __init__(self, lines: "Lines", a: int, b: int) -> None:
        self.lines, self.text, self.a, self.b = lines, lines.text, a, b
        self.words = list(_DML_WORD.finditer(lines.text, a, b))[::-1]
        self._end()

    def _end(self) -> None:
        self.head: Optional[str] = None
        self.select = self.where = False
        self.stop = self.b

    def _advance(self, upto: int, read: tuple[int, int]) -> None:
        while self.words and self.words[-1].start() < upto:
            m = self.words.pop()
            at, kind = m.start(), m.lastgroup
            if read[0] <= at < read[1] or self.lines._blocked(at, at + 1):
                continue  # a value's or a mark's
            if kind == "end" or at >= self.stop:
                self._end()
            if kind in _DML_HEADS:
                self.where, self.stop = False, self.b
                self.select = kind == "select"
                self.head = None if self.select else kind
                if at > self.a and self.text[at - 1] in "\"'`":
                    # A statement in a string ends with it.
                    self.stop = min(self.b, self.lines._find(self.text[at - 1], at))
            elif kind == "from" and self.select:
                self.head = "select"
            elif kind == "where":
                self.where = self.head is not None

    def owns(self, p: _Pair, read: tuple[int, int]) -> bool:
        """Whether ``p`` is a clause's: ``SET a = …, b = …`` before the
        `WHERE`; ``WHERE a = … AND (b = …`` after it."""
        self._advance(p.key_start, read)
        if self.head is None or p.sep != "=" or p.key_start >= self.stop:
            return False
        at, text, group = p.key_start, self.text, False
        while at > self.a and text[at - 1] in " \t(":
            at -= 1
            group = group or text[at] == "("
        word = at
        while word > self.a and at - word < 7 and text[word - 1].isalpha():
            word -= 1
        if read[0] <= at - 1 < read[1] or self.lines._blocked(at - 1, at):
            return False  # the word is a value's or a mark's
        link = text[word:at].lower() or text[at - 1 : at]
        if self.where:
            return group or link in ("where", "and", "or", "not")
        if self.head == "update":
            return link in ("set", ",")
        return self.head == "insert" and link in ("set", "update", ",")


class Lines:
    """The line reader over ``text``, whose ``blocked`` ranges no value
    reads (sorted, disjoint)."""

    # What a reader starts with; each is set on the reader once it changes.
    _sql_to = 0  # the DML expression read runs to it
    _held = 0  # the lines before it are a block value's own
    _looked = 0  # the lines before it were judged for a look (``Key.look``)
    #: The open element whose close is looked for, and where the search
    #: for it goes on (``_elements``).
    _element: Optional[_Element] = None
    _tag_at = 0
    _unquoted = (0, 0)  # a line no quote opens a string on
    #: A line none of ``_SIGN`` is on: no string, comment or bracket ends a
    #: value there, and no value asks.
    _bare = (0, 0)
    _signed = (0, -1)  # where the last of them was looked for from, and found
    _synced = 0  # the spans ``_read_here`` has merged
    _ahead = False  # this line's read looked past it
    _lowered: Optional[str] = None  # ``keys.lower(text)``, once
    _free = (0, 0)  # ``_block_after``'s last free stretch
    _comment = (0, -1)  # the same for a blank and a `#`
    _sharp = (0, -1)  # ``_extent``'s last search for a `#`, and its hit
    _url_run = (0, 0, -1)  # ``_in_url``'s last run, and its first `?`
    _heads = (0, -1)  # ``_last_head``'s last search and answer
    _next_line: tuple = (-1,)  # ``_next``'s reading of a next line
    #: The logical line last asked for, and its words (none: no command).
    _logical = (0, -1)
    _led: Optional[bool] = None  # ``commands.may_lead`` of it, once asked
    _shell: Optional[commands.Shell] = None
    _above: Optional[forms.Above] = None
    #: What stands anywhere in the text, once: a line is searched for no other.
    _standing: Optional[forms.Standing] = None
    _masked: Optional[bool] = None  # a run of a mask's characters
    _hints: Optional[tuple[tuple[str, ...], tuple[str, ...]]] = None  # ``_hinted``
    _joins: Optional[bool] = None  # any two records are joined
    #: The words that name a client in the text (``commands.names_in``).
    _clients: Optional[tuple[str, ...]] = None
    _argued = (0, 0)  # the last value read as a command's word
    _items_to = 0  # the list items before it are read
    _reach = _reached = 0  # where the spans read so far end

    def __init__(
        self,
        text: str,
        blocked: list[tuple[int, int]],
        atoms: Optional[list[tuple[int, int]]] = None,
        memo: Optional[dict[str, list[tuple[int, int, str]]]] = None,
        here: Optional[Collection[str]] = None,
    ) -> None:
        self.text = text
        #: The engine's trigger words in the text, if it looked for them.
        self.here = here
        self.blocked = blocked
        self.starts = [a for a, _ in blocked]
        self.index = marks.AtomIndex(blocked)
        #: The written marks alone: what a read-ahead stops at. Whether the
        #: next line holds a value is decided by its text, never by which
        #: reader owns it (a region's extent may differ between passes).
        self.spans: list[tuple[int, int, str]] = []
        self._row = _Row(text, 0, -1)  # the brackets of the line last asked for
        #: The next place of a string from an offset on, kept (``_find``), and
        #: of a quote no backslash escapes (``_close_quote``).
        self._places: dict[str, tuple[int, int]] = {}
        self._quotes: dict[tuple, tuple[int, int]] = {}
        self.upto = len(text)  # the records from here on are withheld
        #: Where the line's shape spans end inside a word, set by the pass:
        #: to a key or a phrase each is a mark's edge, as pass 2 reads it.
        #: Sorted.
        self.edges: list[int] = []
        #: The spans the pass found before this reader's, and those of the
        #: record being read (engine tuples); how many of each list, and of
        #: this reader's own, ``_shown`` is past.
        self.before: list[tuple[int, int, int, str]] = []
        self.shapes: list[tuple[int, int, int, str]] = []  # the shapes' alone
        self.beside: list[tuple[int, int, int, str]] = []
        #: Where a URL's password that is no secret starts (``_Pass.cleared``).
        self.cleared: set[int] = set()
        self._past = [0, 0, 0]
        self._labels: dict[int, int] = {}  # a labelled key's start: its label's
        self._run_ends: list[tuple[int, int]] = []  # YAML keys of this line
        self._run_starts: list[int] = []  # their starts, for a bisect
        self._read_starts: list[int] = []
        self._read_ends: list[int] = []
        #: A line's read by its text: shared by a pass and its flat reads.
        self._memo = {} if memo is None else memo
        self._exempt: dict[tuple, bool] = {}  # ``_judged``'s verdicts
        self._statements: dict[int, Optional[_Statement]] = {}  # by their head
        self._spots: list[int] = []  # ``commands.spots``, with ``_clients``
        self.marks = self
        #: The bytes a structure region owns (``blocked`` less the marks): an
        #: unquoted value ends at one, and runs on through a mark (rule 3).
        self.owned: list[tuple[int, int]] = []
        if atoms is not None and atoms != blocked:
            self.marks = Lines(text, atoms)
            self.marks.spans = self.spans  # one reader: its spans are ours
            self.owned = marks.minus(blocked, atoms)
        self._owned_starts = [a for a, _ in self.owned]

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

    def _owned_after(self, at: int) -> int:
        """Where the first range a region owns at or after ``at`` starts."""
        i = bisect.bisect_right(self._owned_starts, at)
        if i and self.owned[i - 1][1] > at:
            return at
        return self.owned[i][0] if i < len(self.owned) else len(self.text)

    def _read_here(self, at: int) -> bool:
        """Whether a value read on this line holds ``at``: to the quote test
        that byte is a mark's edge, as pass 2 sees it (rule 5). The line's
        spans are kept merged, sorted by start."""
        starts, spans = self._read_starts, self.spans
        since, n = self._synced, len(spans)
        if since != n:
            ends = self._read_ends
            if since + 1 == n and (not ends or spans[since][0] > ends[-1]):
                starts.append(spans[since][0])  # one more, past the others
                ends.append(spans[since][1])
                self._synced = n
            else:
                self._merge()
        if not starts:
            return False
        i = bisect.bisect_right(starts, at)
        return i > 0 and at < self._read_ends[i - 1]

    def _merge(self) -> None:
        """Merge the spans read since the last time into the line's."""
        starts, ends, spans = self._read_starts, self._read_ends, self.spans
        since, self._synced = self._synced, len(spans)
        for x, y, _ in spans[since:]:
            if not ends or x > ends[-1]:
                starts.append(x)
                ends.append(y)
                continue
            i = bisect.bisect_left(starts, x)
            if i and ends[i - 1] >= x:
                i -= 1
                x = starts[i]
            j = i
            while j < len(starts) and starts[j] <= y:
                y = max(y, ends[j])
                j += 1
            starts[i:j], ends[i:j] = [x], [y]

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

    def _find(self, what: str, at: int) -> int:
        """``text.find(what, at)`` (the text's end: none), the last answer
        kept: every offset between a search's start and its hit has that
        hit, so asking from every place in turn reads the text once."""
        since, hit = self._places.get(what, (0, -1))
        if not since <= at <= hit:
            hit = self.text.find(what, at)
            hit = len(self.text) if hit < 0 else hit
            self._places[what] = at, hit
        return hit

    def _close_quote(
        self, quote: str, v: int, follow: Optional[re.Pattern[str]] = None
    ) -> int:
        """The first ``quote`` from ``v`` on that no backslash escapes and
        that is not doubled (`''`: the string's text); with ``follow``, one
        before what it matches."""
        text, asked = self.text, (quote, follow)
        since, hit = self._quotes.get(asked, (0, -1))
        if not since <= v <= hit:
            hit, at, size = len(text), text.find(quote, v), len(text)
            while at >= 0:
                end = at + 1
                while end < size and text[end] == quote:
                    end += 1
                escaped = at > v and text[at - 1] == "\\"
                if (end - at - escaped) % 2:
                    if follow is None or follow.match(text, end, self._brackets(at).b):
                        hit = end - 1
                        break
                at = text.find(quote, end)
            self._quotes[asked] = v, hit
        return hit

    def _brackets(self, v: int) -> _Row:
        """The brackets of the line holding ``v``."""
        row = self._row
        if not row.a <= v <= row.b:
            text = self.text
            end = text.find("\n", v)
            row = self._row = _Row(
                text, text.rfind("\n", 0, v) + 1, len(text) if end < 0 else end
            )
        return row

    def line(self, a: int, b: int, limit: int) -> None:
        """Read the line ``text[a:b]``; the next line, up to ``limit``, may
        hold its value, unless this line is a comment (one record, read
        alone). A line holding no blocked byte, read without reading past
        it, is a function of its text: its spans are kept by text
        (``MEMO_LINES`` lines) and a repeat is
        given them without being read again. A line a block value holds
        (``_block_below``) is that value's."""
        if a < self._held:
            return
        if a < b and self._block_after(a) == a:
            # (c1) A line every byte of which is blocked (a region owns it)
            # gives nothing: no key, head or tag on it is this reader's.
            i = bisect.bisect_right(self.starts, a)
            if self.blocked[i - 1][1] >= b:
                return
        self._line_values(a, b, limit)
        if self._find("<", a) < b:
            self._elements(a, b)

    def _line_values(self, a: int, b: int, limit: int) -> None:
        """The line's own spans (``_read_line``), or those kept for its text."""
        key = self.text[a:b]
        # Nor is a line a value read before it holds part of (``_next``).
        for _, y, _ in self.spans[self._reached :]:
            self._reach = max(self._reach, y)
        self._reached = len(self.spans)
        joined = self._joins is not False and (
            self._continues(a) or self._continues(b + 1)
        )
        memo = not (self.edges or joined) and self._reach <= a
        memo = memo and not self._blocked(a, b)
        # Nor is a line a shape found on it bounds, or holds (a key block).
        memo = memo and not (self.beside or self._since(2, self.shapes, a))
        if memo:
            spans = self._memo.get(key)
            # Kept where no line above led it, a table's row says nothing.
            if spans is not None and self._told_above(a, b) is None:
                self.spans.extend(
                    spans if not a else [(a + x, a + y, kind) for x, y, kind in spans]
                )
                return
        n = len(self.spans)
        self._ahead = False
        if memo and _LONE.fullmatch(key) is not None and self._lone(a, b, limit):
            return
        self._read_line(a, b, limit)
        if memo and not self._ahead and len(self._memo) < MEMO_LINES:
            self._memo[key] = [(x - a, y - a, kind) for x, y, kind in self.spans[n:]]

    def _lone(self, a: int, b: int, limit: int) -> bool:
        """Whether the line is a client's name alone, an element of a list
        written one a line: it holds no value, but its list may (``_items_run``),
        and that is read."""
        if not self._commanded(a, b):
            return False
        self._line = (a, b)
        self._run_ends, self._run_starts = [], []
        self._synced, self._read_starts, self._read_ends = len(self.spans), [], []
        self._items_run(a, b, a + _prefix(self.text, a, b), limit)
        return True

    def _read_line(self, a: int, b: int, limit: int) -> None:
        text = self.text
        self._line = (a, b)
        self._run_ends, self._run_starts = [], []
        shell = self._shell_for(a, b)
        if shell:
            self._read_here(a)  # merges the values read last
        above = list(zip(self._read_starts, self._read_ends)) if shell else []
        self._synced, self._read_starts, self._read_ends = len(self.spans), [], []
        if shell is None and not self._may_yield(a, b):
            self._forms(a, -1, b)
            return
        lo = a + _prefix(text, a, b)
        if _COMMENT_LINE.match(text, lo, b):
            limit = b
        pairs = self._pairs(lo, b)
        key_starts = self._value_ends(pairs, lo)
        # A byte is the first value's that holds it, left to right: a key, a
        # statement head or a clause word inside a value (or a password
        # statement) already read opens nothing, as on pass 2, which reads a
        # mark there. (A quoted key that is the value, `x.password:"password"
        # = v`, is read both ways: it opens before the string's content.)
        read, judged = (lo, lo), set()
        dml, heads = None, []
        if self._sql_hint(a, b):
            dml = _Dml(self, a, b)
            heads = [m.start() for m in _SQL_HEAD.finditer(text, a, b)][::-1]
            if _CLAUSE_LEAD.match(text, a, b) is not None:
                read = a, self._sql_before(a, b)
        looked = lo  # how far a key saying only half was read in vain
        file_flag = text.find(_FILE_FLAG, a, b) >= 0
        argument = text.find("argument ", a, b) >= 0  # ``_FLAG_SAID``
        passwords = self._url_passwords(a, b)
        leads: Optional[bool] = None  # it may be a command line; asked once
        if shell is not None:
            self._lists(a, b)
            self._comma_lists(a, b)
            self._items_run(a, b, lo, limit)
            shell.hold(above + self._shaped_spans(a, b))
        since, sign = self._signed
        if not since <= a <= sign:  # the first of them from ``a`` on, kept
            m = _SIGN.search(text, a)
            sign = len(text) if m is None else m.start()
            self._signed = a, sign
        self._bare = (a, b) if sign >= b else (0, 0)
        for p in clock.each(pairs):
            start = p.key_start
            if shell is not None:
                shell.advance(start, b)
                if self._argued[0] <= start < self._argued[1]:
                    continue  # in a command's word read as a value
            while heads and heads[-1] < start:
                read = self._sql(heads.pop(), read)
            if read[0] <= start < read[1]:
                continue
            if dml is not None and dml.owns(p, read) and p.key_start >= self._sql_to:
                got = self._sql_value(p, dml.stop, key_starts)
                if got is not None:
                    read = got
                    continue
            if file_flag and text.endswith(_FILE_FLAGS, lo, start):
                continue  # `--from-file=password=./pw.txt` names a file
            if p.key == VERDICT and text[p.value_start - 1 : p.value_start] in " \t":
                if text.find(":", p.key_start, p.value_start) >= 0:
                    continue  # a test runner's `PASS: test_login`
            if p.value_start in passwords:
                continue  # `https://x-access-token:…@h`: a URL's user
            if p.sep == ":" and p.key in _ARN_PARTS and self._in_arn(start, lo):
                continue  # `arn:aws:secretsmanager:…:secret:prod/db`: a name
            if p.key == "xmlns":
                continue  # `<ns:password xmlns:ns="…">` is one tag
            if (
                argument
                and p.sep == ":"
                and (said := _FLAG_SAID.search(text, max(lo, start - 16), start))
                and not self._read_here(said.start())
            ):
                continue  # `argument --password: expected one argument`
            info = key_info(p.key, query=p.query)
            phrase = (
                _phrase(text, lo, p, self.edges)
                if start - lo >= 2 and text[start - 1] == " "
                else p.key
            )
            if phrase != p.key and not self._read_here(
                word := p.key_start - len(phrase) + len(p.key)
            ):
                # The word before, when no value read on this line holds it,
                # may make a pair with the key (`api key`) or make the key
                # another thing (``keys.NOT_BEFORE``: `using password`).
                if info is None:
                    # A pair across the blank, or a key that only says it is a
                    # value: else the word names what the sentence is about
                    # (`credential backend: type=x`).
                    if _pairs_up(text[word : p.key_start], p.key):
                        info = key_info(phrase, query=p.query)
                else:
                    before, own = keys.words(text[word : p.key_start]), keys.words(
                        p.key
                    )
                    if before and own and (before[-1], own[0]) in keys.NOT_BEFORE:
                        # `login failed password=x` names one: no phrase
                        # stands before a glued `=`.
                        if text[p.key_start + len(p.key) :][:1] != "=":
                            info = None
            if info is not None and info.look and p.value_start < looked:
                continue  # inside a value already judged for a look
            if info is not None and p.value_start not in judged:
                judged.add(p.value_start)  # a YAML key and its last pair
                stop, flag = b, False
                if p.sep in ("=", ":="):
                    flag = self._is_flag(p, lo, a)
                    if leads is None:
                        leads = shell is None and self._leads()
                    if shell is None and (leads or flag):
                        shell = self._shell_for(a, b, True)
                        shell.hold(self._shaped_spans(a, b))
                        shell.advance(start, b)
                if shell is not None:
                    word = shell.stop(start, p.sep in ("=", ":="), flag)
                    if word is not None and p.value_start < word <= b:
                        stop = word
                was, n = read, len(self.spans)
                read = self._value(p, info, key_starts, lo, stop, limit)
                if shell is not None and stop < b and len(self.spans) > n:
                    shell.valued(self.spans[-1][1], info.type)
                if info.look and n == len(self.spans):
                    # The key said only half, and its value is not what it
                    # promised: its pairs are read as any text's are.
                    looked, read = max(looked, read[1]), was
                    judged.discard(p.value_start)
        while heads:
            clock.check()
            read = self._sql(heads.pop(), read)
        if shell is not None:
            # No record past this one is read: its last word is whole.
            last = b == shell.b or b + 1 >= self.upto
            shell.advance(*((shell.b + 1, shell.b) if last else (b, b)))
            for x, y, kind in shell.rests:
                self._argue(x, y, kind)
            shell.rests.clear()
        self._name_value(pairs, key_starts, lo, b, limit)
        self._forms(a, lo, b)
        if text.find("<", a, b) >= 0 and any(
            text.find("<", x, y) >= 0 for x, y in self._runs(a, b)
        ):
            self._xml(a, b)  # a `<` a mark holds opens no tag (rule 5)
        if text.find("(", a, b) >= 0:
            self._setter(a, b)

    def _in_arn(self, start: int, lo: int) -> bool:
        """Whether the key at ``start`` is a part of an ARN."""
        text = self.text
        at = text.rfind("arn:aws", max(lo, start - 200), start)
        return at >= 0 and _ARN.fullmatch(text, at, start) is not None

    # -- commands
    def _is_flag(self, p: _Pair, lo: int, a: int) -> bool:
        """Whether ``p`` is a flag after a word: `--password=x` and
        `-Ddb.password=x` are one word of a command, whatever starts the line
        (R12). One that opens its line, item or string may be an argument
        written whole, its blanks included (`- --password=my pass`)."""
        text, k = self.text, p.key_start
        if text[k] != "-" or p.value_start != k + len(p.key) + len(p.sep):
            return False
        if k <= a or text[k - 1] not in " \t":
            return False
        return bool(text[lo:k].strip(" \t-")) or self._continues(a)

    def _shell_for(
        self, a: int, b: int, asked: bool = False
    ) -> Optional[commands.Shell]:
        """The words of the command line the record ``[a, b)`` is part of,
        read from its first record on; None when it names no client and no
        flag, unless ``asked``."""
        text = self.text
        x, y = self._logical
        if not x <= a < y + (x == y):
            x = a
            while self._continues(x):
                x = text.rfind("\n", 0, x - 1) + 1
            y = self._joined_to(b)
            self._logical, self._shell, self._led = (x, y), None, None
            asked = asked or self._commanded(x, y)
        if self._shell is None and asked:
            self._shell = commands.Shell(self, x + _prefix(text, x, y), y, self._argue)
        return self._shell

    def _leads(self) -> bool:
        """Whether the logical line may be a command line: asked once of it,
        however many records it joins."""
        if self._led is None:
            self._led = commands.may_lead(self.text, *self._logical)
        return self._led

    def _joined_to(self, y: int) -> int:
        """Where the last record joined to the one ending at ``y`` ends; the
        first one withheld, if one is, is the last: it is a mark there."""
        while y < self.upto and self._continues(y + 1):
            y = self.text.find("\n", y + 1)
            y = len(self.text) if y < 0 else y
        return y

    def _continues(self, at: int) -> bool:
        """Whether the record at ``at`` is joined to the one before it."""
        if self._joins is None:
            text = self.text
            self._joins = "\\" in text and commands.JOIN.search(text) is not None
        return self._joins and commands.continues(self.text, at)

    def _commanded(self, a: int, b: int) -> bool:
        """Whether ``[a, b)`` names a client, or a flag that names a secret,
        outside every mark and region."""
        text, low = self.text, self._low()
        if self._clients is None:
            self._clients = commands.names_in(low, self.here)
            self._spots = commands.spots(text, low, self._clients)
        shaped = self._shaped_spans(a, b)
        if shaped:
            return self._commanded_beside(a, b, shaped)
        i = bisect.bisect_left(self._spots, a)
        if i == len(self._spots) or self._spots[i] >= b:
            return False
        if any(low.find(w, a, b) >= 0 for w in self._clients) and self._names(a, b):
            return True  # its flags are on the lines below
        runs = self._runs(a, b) if self.blocked else [(a, b)]
        return commands.commanded(text, low, runs, self._clients)

    def _commanded_beside(self, a: int, b: int, shaped: list[tuple[int, int]]) -> bool:
        """The same of a line shapes were found on, asked of it as the next
        pass does: a word glued to one starts after it (`10.0.0.5mysql`)."""
        text = marks.stand_in(self.text, sorted(shaped), a, b, "\0")
        low = keys.lower(text)
        names = commands.names_in(low)
        if names and self._names(a, b):
            return True
        runs = self._runs(a, b) if self.blocked else [(a, b)]
        return commands.commanded(text, low, [(x - a, y - a) for x, y in runs], names)

    def _argue(self, a: int, b: int, kind: str) -> None:
        """A command's word ``text[a:b]``, or a part of one, is a secret."""
        for s, e in self.marks._runs(a, b):
            if self.text[s:e].strip():
                self.spans.append((s, e, kind))
        self._argued = a, b

    def _url_passwords(self, a: int, b: int) -> set[int]:
        """Where the passwords of the URLs on the line start."""
        if self.text.find("/", a, b) < 0:
            return set()
        return self.cleared | {
            span[0]
            for span in (*self._since(2, self.shapes, a), *self.beside)
            if span[0] < b and span[3] in URL_TYPES
        }

    def _shaped_spans(self, a: int, b: int) -> list[tuple[int, int]]:
        """The shapes' spans the pass found that meet ``[a, b)``."""
        found = [(x, -y) for x, y, *_ in self._since(2, self.shapes, a)]
        found += [(x, -y) for x, y, *_ in self.beside]
        return [(x, y) for x, y in found if x < b and y > a]

    def _lists(self, a: int, b: int) -> None:
        """Each bracketed list on the line as a command's words."""
        text = self.text
        if text.find("[", a, b) < 0:
            return
        for items in _bracketed(text, a, b):
            clock.check()
            self._arguments(items)

    def _comma_lists(self, a: int, b: int) -> None:
        """Each run of words, plain or quoted, with commas between them that
        names a client (`mysql,-uroot,-pX`) as a command's words."""
        text = self.text
        for sign, run, item in _COMMA_LISTS:
            if text.find(sign, a, b) < 0:
                continue
            for r in clock.each(run.finditer(text, a, b)):
                items = [m.span() for m in item.finditer(text, *r.span())]
                for i, (x, y) in enumerate(items):
                    if commands.client_name(text[x:y].strip("\"'")):
                        self._arguments(items[i:])
                        break

    def _arguments(self, items: list[tuple[int, int]]) -> None:
        text, elements, todo = self.text, [], items[::-1]
        while todo:
            s, e = todo.pop()
            quote = text[s]
            string = _QUOTED[quote].match(text, s, e) if quote in "\"'" else None
            if string is not None and string.end() < e:
                # `"-p" + pw`: the string it opens with; and what is glued
                # after it, a word of its own (`'-pA, "b",'-pB'`: the quotes
                # do not say where a word ends).
                if text[string.end()] not in " \t+":
                    todo.append((string.end(), e))
                e = string.end()
            if quote in "\"'" and e - s > 1 and text[e - 1] == quote:
                s, e = s + 1, e - 1
            elif text.startswith('\\"', s) and e - s > 3 and text.endswith('\\"', s, e):
                s, e = s + 2, e - 2
            content, at, x = [], [], s
            for m, n in self._runs(s, e) + [(e, e)]:
                if m > x:
                    content.append(commands.MARK)
                    at.append(x)
                content.append(text[m:n])
                at.extend(range(m, n))
                x = n
            elements.append(("".join(content), at + [e]))
        self.spans += commands.arguments(text, elements, self.marks._runs)

    def _names(self, a: int, b: int) -> bool:
        """Whether the line is an element of a list, one a line, that is a
        client's name or the `login` of one."""
        m = _ITEM.match(self.text, a + _prefix(self.text, a, b), b)
        return m is not None and commands.names(m.group(2))

    def _items_run(self, a: int, b: int, lo: int, limit: int) -> None:
        """The list the line is an element of, one element a line (`- mysql`,
        or `"mysql",`), from this line on, as a command's words."""
        text = self.text
        first = _ITEM.match(text, lo, b)
        if first is None:
            return
        self._ahead = True  # what it gives is its list's to say
        if a < self._items_to:
            return
        if commands.logs_in(first.group(2)):
            # The client it logs in to, no trigger itself, is above it.
            while a > self._items_to:
                top = text.rfind("\n", 0, a - 1) + 1
                m = _ITEM.match(text, top + _prefix(text, top, a - 1), a - 1)
                if m is None or m.group(1) != first.group(1):
                    break
                a = top
        items = []
        for la, lb, nlo in self._below(a, limit):
            m = _ITEM.match(text, nlo, lb)
            if m is None or m.group(1) != first.group(1):
                break
            items.append(m.span(2))
            self._items_to = lb + 1
        if len(items) > 1:
            self._arguments(items)

    def _sql_hint(self, a: int, b: int) -> bool:
        """The line holds a SQL word: its statements are looked for."""
        words = self._hinted()[1]
        return _SQL_HINT.search(self._low(), a, b, words) is not None

    def _hinted(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The words of ``_HINT`` that stand in the text, and of ``_SQL_HINT``,
        all of them words of the first."""
        if self._hints is None:
            words = _HINT.standing(self._low(), self.here)
            self._hints = words, tuple([w for w in words if w in _SQL_HINT.words])
        return self._hints

    def _low(self) -> str:
        """The text lower-cased offset for offset (``keys.lower``), once."""
        if self._lowered is None:
            self._lowered = keys.lower(self.text)
        return self._lowered

    def _may_yield(self, a: int, b: int) -> bool:
        """Whether a line that is no command's can give a span: a trigger word outside every
        mark that runs on, through key characters, to a separator (a key
        that can name a secret), or a word or character another form starts
        with (SQL, a tag, a setter, a name/value pair)."""
        text = self.text
        low = self._low()
        hints = self._hinted()[0]
        if self.edges:
            # What a shape's span leaves of a word may be a key.
            return (
                _LINE_TRIGGER.search(low, a, b) is not None
                or _HINT.search(low, a, b, hints) is not None
            )
        # (c1') Only the bytes no mark or region holds are searched: a word
        # or `<` on a blocked byte starts no form of this reader's.
        runs = ((a, b),) if self._block_after(a) >= b else self._runs(a, b)
        for x0, y0 in runs:
            if _HINT.search(low, x0, y0, hints) is not None:
                return True
        # Each run of key characters, each non-blank stretch and each stretch
        # to a next quote is measured once, however many triggers it holds.
        run_end = word_end = -1
        quotes = {'"': -1, "'": -1}
        for x0, y0 in runs:
            for m in _LINE_TRIGGER.finditer(low, x0, y0):
                y = m.end()
                for c, q in quotes.items():
                    if y > q:
                        q = text.find(c, y, b)
                        if q >= 0 and _QUOTE_ENDS_KEY.match(text, q, b) is not None:
                            return True
                        quotes[c] = b if q < 0 else q
                if y <= run_end:
                    continue  # one key: its first trigger answered
                run_end = _KEY_RUN.match(text, y, b).end()
                if run_end > word_end:
                    word_end = _NONBLANK.match(text, run_end, b).end()
                if _keyed(text, a, m.start(), run_end, word_end, b):
                    return True
        return False

    def _pairs(self, a: int, b: int) -> list[_Pair]:
        text, out = self.text, _Pairs()
        blocked = bool(self.blocked)
        found = list(clock.each(_KEYSEP_VALUE.finditer(text, a, b)))
        inner = len(found)
        quoted = text.find('"', a, b) >= 0 or text.find("'", a, b) >= 0
        # A quoted key that holds separators is a string too: the pairs in it
        # are read as well (`'x password="v" y': z`). The list grows as it is
        # read; a string's own pairs are inside its quotes, so each round is
        # over shorter text and only the quote kinds not yet open are left.
        for m in found if quoted else ():
            x, y = m.span("q")
            if x >= 0 and _INNER_SEP.search(text, x + 1, y - 1) is not None:
                found.extend(_KEYSEP_VALUE.finditer(text, x + 1, y - 1))
        nested = len(found) > inner
        for m in clock.each(found):
            start = m.start()
            if blocked and self._block_after(start) < m.start("sep"):
                # A key holding a written mark names nothing, but it ends the
                # value before it as its text did (S-L2, plan rule 3).
                out.marked.append(start)
                continue
            raw, plain, sep = m.group("q", "k", "sep")
            if raw is not None:
                key = raw[2:-2] if raw.startswith("\\") else raw[1:-1]
            elif plain.endswith("]") or "#" in plain:
                key = _subscript_word(plain)
            else:
                key = plain
            if self.edges and plain is not None and key_info(key) is None:
                # What a shape's span leaves of the key is what the next pass
                # reads (`10.1.2.3api key=`).
                k = bisect.bisect_left(self.edges, m.end("k")) - 1
                edge = self.edges[k] if k >= 0 else 0
                if edge > start:
                    key, start = _subscript_word(text[edge : m.end("k")]), edge
            if (
                sep == ":"
                and "@" in key
                and text[m.end("sep") : m.end("sep") + 1].isdigit()
            ):
                continue  # a port: `user:pw@host:5432/db`
            query = start > 0 and sep == "=" and text[start - 1] in "?&"
            out.append(_Pair(key, start, m.end(), query, sep))
        after_mark = self._after_marks(a, b, out.marked) if blocked else []
        if text.find("]", a, b) >= 0:
            for m in clock.each(_LABELLED.finditer(text, a, b)):
                if self._blocked(m.end() - 1, m.end()):
                    continue
                after_mark += (labelled := self._key_after(m.end(), b))
                if labelled:  # the label goes with its key
                    at = _LABELS.search(
                        text, max(a, m.end() - _LABELS_AT_MOST), m.end()
                    )
                    self._labels[m.end()] = at.start() if at else m.end()
        if self.edges:
            after_mark += self._after_edges(a, b)
        if quoted and (half := _HALF_KEY.match(text, a, b)) is not None:
            # A line cut inside its first key's quotes (`password":"v"`).
            if not self._blocked(half.start("k"), half.end()):
                k, y = half.start("k"), half.end()
                after_mark.append(_Pair(half["k"], k, y, False, half["sep"]))
        if after_mark or nested:
            out[:] = sorted(out + after_mark, key=lambda p: p.key_start)
        # A run of non-blank characters ending in `: ` that holds another
        # separator is a YAML key as a whole (`user_token=token: v`), as a
        # parser reads it: read beside the pairs inside it, whose values it
        # ends (``_extent``).
        runs = []
        yaml = text.find(": ", a, b) >= 0 or text.find(":\t", a, b) >= 0
        yaml = yaml or text.endswith(":", a, b)
        for m in clock.each(_YAML_RUN.finditer(text, a, b)) if yaml else ():
            if _INNER_SEP.search(text, m.start(), m.end(1)) is None:
                continue
            if self._blocked(m.start(), m.end(1)):
                continue
            if any(m.group(1).count(q) % 2 for q in "\"'"):
                continue  # a string opens in it (`PASSWORD='my: pass'`)
            value = m.end()
            while value < b and text[value] in " \t":
                value += 1
            runs.append(_Pair(m.group(1), m.start(), value, False, ":"))
            self._run_ends.append((m.start(), m.end(1)))
            self._run_starts.append(m.start())
        if runs:
            out[:] = sorted(out + runs, key=lambda p: (p.key_start, -len(p.key)))
        return out

    def _after_marks(self, a: int, b: int, marked: list[int]) -> list[_Pair]:
        """The plain keys of ``[a, b)`` that start right after a written mark
        ending in `]` (``[REDACTED]_password=v``), which ``KEYSEP`` refuses;
        and, into ``marked``, the start of each key a mark ends
        (``[REDACTED]: v``), with the key characters glued before it."""
        text, marks_, out = self.text, self.marks, []
        atoms, starts = marks_.blocked, marks_.starts
        i = max(bisect.bisect_right(starts, a) - 1, 0)
        while i < len(atoms) and starts[i] < b:
            x, y = atoms[i]
            i += 1
            if a <= x and y <= b and _MARK_SEP.match(text, y, b) is not None:
                while (
                    x > a and _is_key_char(text[x - 1]) and not self._blocked(x - 1, x)
                ):
                    x -= 1
                marked.append(x)
            if not (a <= y < b) or text[y - 1] != "]":
                continue
            out += self._key_after(y, b)
        return out

    def _after_edges(self, a: int, b: int) -> list[_Pair]:
        """The same keys after a shape's span, which is a mark on the next
        pass (`]10.0.0.5password: v`): those glued after a `]`."""
        text, out, floor, refused = self.text, [], a, False
        for y in self.edges:
            x = y
            while x > floor and _is_key_char(text[x - 1]):
                x -= 1
            refused = text[x - 1 : x] == "]" if x > floor else refused
            if refused:
                out += self._key_after(y, b)
            floor = y
        return out

    def _key_after(self, y: int, b: int) -> list[_Pair]:
        """The pair of the plain key starting at ``y``, right after a mark."""
        text = self.text
        m = _KEYSEP_AFTER_MARK.match(text, y, b)
        if m is None or m.group("k") is None or self._blocked(y, m.start("sep")):
            return []
        plain, sep = m.group("k", "sep")
        if "@" in plain:
            return []  # what a URL's user left of its host (`pw9@db:5432`)
        key = _subscript_word(plain) if plain.endswith("]") or "#" in plain else plain
        value = m.end()
        while value < b and text[value] in " \t":
            value += 1
        return [_Pair(key, y, value, False, sep)]

    def _value_ends(self, pairs: list[_Pair], lo: int) -> list[int]:
        """The starts of the keys that end an unquoted value before them
        (rule 4): a key at the line's first key position, after a blank or a
        written mark, or after a ``,`` or ``;``, a quote or an opening bracket
        when it reads as a name (``_GLUED_NAME``) or its sign is before another
        key of the line too: a list's (`;DB=app;TZ=UTC`). A
        ``key<sep>`` glued to the value by any other character
        (``aGVsbG8+d29ybGQ=``, ``Hk3!xQ:Zt9w``, ``Tr0ub4dor&3=x``) is part of
        it."""
        text, out = self.text, []
        marked = pairs.marked if isinstance(pairs, _Pairs) else ()
        glued = [text[p.key_start - 1] for p in pairs if p.key_start > lo]
        listed = [sign for sign in ",;" if glued.count(sign) > 1]
        secret = {p.key_start for p in pairs if keys.key_info(p.key) is not None}
        for at in (
            sorted([p.key_start for p in pairs] + marked)
            if marked
            else (p.key_start for p in pairs)
        ):
            named = at in secret
            at = self._labels.get(at, at)
            before = text[at - 1] if at > lo else " "
            if (
                before in " \t"
                or before in _KEY_DELIMITERS
                and (
                    before in listed or named or _GLUED_NAME.match(text, at) is not None
                )
                or self._block_after(at - 1) == at - 1
            ):
                out.append(at)
        return out

    def _value(
        self,
        p: _Pair,
        info: Key,
        key_starts: list[int],
        lo: int,
        b: int,
        limit: int,
    ) -> tuple[int, int]:
        """Read the value of ``p``; the part of this line it holds."""
        text = self.text
        v = p.value_start
        c = text[v] if v < b else ""
        if c in "brufBRUF" and text[v + 1 : v + 2] in QUOTE_PAIR and not p.query:
            v += 1  # Python's `b'…'`: the string is the value
            c = text[v]
        if c and c in "\"'" and text.startswith(c * 3, v) and not p.query:
            close = self._find(c * 3, v + 3)
            if v + 3 < close < limit:
                return self._long_string(info, v + 3, close, b)
            if _BLANKS.match(text, v + 3, b).end() == b:  # type: ignore[union-attr]
                self._next(p, info, lo, b, limit)  # cut before its closer
                return b, b
        if c not in code.WORD:  # what a sign starts
            # A YAML node property (`password: !!str v`) only after a `:`: after
            # `=` or in a query, `!Winter2026` is the value.
            if c and c in "&!" and p.sep == ":":
                prop = _PROPERTY.match(text, v, b)
                if prop is not None:
                    rest = prop.end()
                    got = None
                    if (
                        property_is_text(text, v, rest)
                        and self._block_after(rest) != rest
                    ):
                        got = self._extent(rest, b, key_starts, False, p.key_start)
                    if got is None or values.is_reference(text[got[0] : got[1]]):
                        v = rest
                    elif got[0] > rest:  # a quoted value: both, to its close quote
                        end = got[1] + (got[0] - rest)
                        self.marks._judged(v, end, info)
                        return v, end
                    c = text[v] if v < b else ""
            if (
                not c
                or c == "\r"
                or (
                    # S-L6b: `#` after `: ` and before a blank or the line end is a
                    # comment (YAML's), the value empty; glued, `#x9` is the value.
                    c == "#"
                    and p.sep == ":"
                    and text[v - 1] in " \t"
                    and (v + 1 >= b or text[v + 1] in " \t\r")
                )
            ):
                self._next(p, info, lo, b, limit)
                return b, b
            if c in "|>" and _BLOCK_HEADER.match(text, v, b) is not None:
                self._block_below(p, info, lo, b, limit)
                return b, b
            if c == "#" and p.sep == ":" and text[v - 1] in " \t":
                v += 1  # `key: #x9`: the text after YAML's comment mark is the value
                c = text[v]
            if c in "[{" and not p.query and not self._bare[0] <= v < self._bare[1]:
                row = self._brackets(v)
                close = row.closes.get(v) if row.closer > v else None
                if close is not None and close > b:
                    close = None
                # Closed, with nothing glued after it: `[FILTERED]Hunter2` is one
                # plain value.
                if close is not None and _FOLLOW.match(text, close, b) is not None:
                    if text.startswith("{{", v) and values.exempt(text[v:close]):
                        return v, close  # a template, whole
                    if text[v] == "{":
                        inner = v + 1
                        while inner < close and text[inner] in " \t":
                            inner += 1
                        if KEYSEP.match(text, inner, close) is not None:
                            return v, v  # a mapping: its pairs are read as pairs
                        # Else a scalar judged by its text (rule 3): `{9Xq2w}`,
                        # its braces delimiters, as a parser reads them.
                        if self._block_after(v) != v:
                            self._judged(v + 1, close - 1, info)
                        return v, close
                    # A one-line list is read item by item, as the structure
                    # reader reads a list, whoever owns its bytes.
                    self.marks._items(p.key, info, v, close)
                    return v, close
        named = p.sep == "=" or text[p.key_start] in "\"'"
        got = None
        if c in code.WORD and not named and not p.query:
            # One word that is all of the value is code only as a type: most
            # values after a bare `key:` are, and nothing more is asked.
            got = self._extent(v, b, key_starts, False, p.key_start)
            if got is not None and (got[1] >= b or text[got[1]] in code.CLOSES):
                word = text[v : got[1]]
                if word.isalnum() and word not in code.TYPES:
                    if self.marks._block_after(v) != v:
                        self.marks._judged(v, got[1], info)
                    return got
        if c in code.FIRST and not p.query:
            maybe = code.MAYBE.match(text, v, b)
            if maybe is not None:
                declared = False
                if (
                    p.sep == ":"
                    and code.TYPE.match(text, v, b) is not None
                    and self._block_after(v) != v
                ):
                    after = code.typed(text, v, b)
                    if after is not None:
                        if after >= b or text[after - 1] not in "= \t":
                            return v, after
                        v, declared = after, True  # what the type is set to
                        c, got = text[v], None
                        maybe = code.MAYBE.match(text, v, b)
                if maybe is not None and (
                    maybe.end("name") < 0
                    or named
                    and self._may_be_name(p, maybe.group("name"))
                ):
                    end = self._code(p, info, v, b, lo, declared)
                    if end is not None:
                        return v, end
        if c not in code.WORD:
            if c in "{?" and (unit := values.NAMED.match(text, v)) is not None:
                return v, unit.end()
            if c == "$" and values.COMMAND_WORD.match(text, v, b) is not None:
                return v, v  # its pairs are read (`TOKEN=$(curl -d password=x) && y`)
        if got is None:
            got = self._extent(v, b, key_starts, p.query, p.key_start)
        if got is None:
            return v, v
        if p.sep == "=":
            if not p.query and got[0] == v:
                got = v, self._in_call(p.key_start, v, got[1])
        elif p.sep == ":" and text[v - 1] == " " and c.isalpha() and got[0] == v:
            if values.message(text[v : got[1]], info):
                return got
        if self.marks._block_after(got[0]) != got[0]:
            # R13: a value that starts with a written mark is that mark. A
            # quoted string is one value, whatever region its content holds
            # (`T='{"id": "…"}'`); an unquoted one ends at a region.
            self.marks._judged(got[0], got[1], info)
        if (
            (c == "$" or got[0] != v)
            and text.startswith("$(", got[0])
            and values.is_reference(text[got[0] : got[1]])
        ):
            # The command is no secret; what it is given may be one
            # (`TOKEN=$(curl -d password=x …)`): its pairs are read.
            return got[0], got[0]
        return got

    def _in_call(self, k: int, v: int, end: int) -> int:
        """Where the unquoted value ``[v, end)`` of a call's argument ends: at
        the call's own `)`, when code or nothing follows it (`f(password=x)
        + 1`; `f(password=a)b)` is one value)."""
        row = self._brackets(k)
        if not row.calls or (opener := row.call(k)) < 0:
            return end
        close = row.pairs("()").get(opener, -1)
        if v + 1 < close <= end and _AFTER_CALL.match(self.text, close, end):
            return close - 1
        return end

    def _may_be_name(self, p: _Pair, name: str) -> bool:
        """Whether a value that is one name, under a quoted key or after a `=`,
        may be code: a secret's, there or as a call's argument."""
        if self.text[p.key_start] not in "\"'" and (
            not self._brackets(p.key_start).calls
        ):
            return False
        return name in code.NOTHING or key_info(name) is not None

    def _code(
        self, p: _Pair, info: Key, v: int, b: int, lo: int, declared: bool
    ) -> Optional[int]:
        """Read a value written in code (``code``): its literals are judged,
        and the rest is no secret. Where it ends, or None: it is text."""
        text = self.text
        if text[v] in "\"'`\\[{<":
            return None
        if self._block_after(v) == v or self.owned and self._owned_after(v) < b:
            return None  # a mark starts it (R13), or a region holds some of it
        row = self._brackets(v)
        close = row.units() if row.calls else _NONE
        k = p.key_start
        quoted = text[k] in "\"'"
        bare = quoted and (text[lo:k].strip()[-1:] in ("{", ",") or text[b - 1] in ",")
        if not bare and p.sep == "=":
            bare = row.argument(k)
        place = code.Place(p.key, text[v - 1] in " \t", bare or declared, declared)
        got = code.read(text, v, b, close, place)
        if got is None:
            return None
        end, literals = got
        for x, y in literals:
            if x < y and not self._keyed_literal(v, x):
                self.marks._judged(x, y, info)
        call = text.find("(", v, end)
        # A call's own pairs are read as any (`login(user=a, password=b)`).
        return end if call < 0 or text.find("=", call, end) < 0 else call

    def _keyed_literal(self, v: int, x: int) -> bool:
        """Whether the literal at ``x``, in a value starting at ``v``, is given
        by a keyword that names a secret: that pair is read by itself."""
        m = _KEYWORD.search(self.text, max(v, x - 64), x)
        return m is not None and key_info(m.group(1)) is not None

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
            elif names and PLAIN_NAME.fullmatch(text, s, e):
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
        query: bool,
        key_start: int = -1,
    ) -> Optional[tuple[int, int]]:
        """The value starting at ``v`` on a line ending at ``b``; its key
        starts at ``key_start``, and ``key_starts`` are the keys that can end
        it (``_value_ends``). None when the line ends first."""
        text = self.text
        if v >= b:
            return None  # `name=` at the end of the text
        quote = ""
        x, y = self._bare
        bare = x <= key_start and b <= y
        if key_start > 0 and not bare:
            x, y = self._unquoted
            if not x <= key_start < y or text[key_start - 1] in "\"'`":
                quote = self._string_of(key_start)
        if quote and text.startswith(quote, v) and _NESTED.match(text, v + 1, b):
            # `msg="password="x9" was refused"`: a string in it, its quotes
            # not escaped. `"password=" + x` closes there.
            inner = _string_at(text, v, b)
            if inner is not None and _FOLLOW.match(text, inner.end(), b):
                return v + 1, inner.end() - 1
        elif quote:
            # The pair stands in a string (`echo "TOKEN=…" >> f`): its value
            # never crosses the quote that closes it (R1).
            # A quote a value read before holds opens none, as on pass 2.
            opens = text[key_start - 1] == quote
            opens = opens and not self._read_here(key_start - 1)
            b = min(b, self._close_quote(quote, v, None if opens else _FOLLOW))
            if v >= b:
                return None
            if text.startswith(quote * 2, v):  # its quotes doubled
                v += 2
                close = text.find(quote * 2, v, b)
                if close >= 0 and _FOLLOW.match(text, close + 2, len(text)):
                    return (v, close) if close > v else None
                if v >= b:
                    return None
        if query:
            # A query value ends at `&`, `#`, a blank, `"`, `<` or `>`, and at
            # a `'` that closes a string the URL sits in (a blank, the line
            # end, a closer or another quote after it): `it's9Xq2` is one.
            # In a form's body, which no `?` opens, `#`, `<` and `>` are the
            # value's own characters, but for a tag's.
            end, stop = v, min(b, self._block_after(v))
            url = self._in_url(key_start)
            while end < stop:
                c = text[end]
                if (
                    c in '& \t"'
                    or c in "#<>"
                    and (url or c == "<" and _TAG.match(text, end, b) is not None)
                ):
                    break
                if c == "'" and (end + 1 >= b or text[end + 1] in _QUOTE_CLOSES):
                    break
                end += 1
            return v, end
        first = text[v]  # what the value starts with, its open quote aside
        if first not in code.WORD and first in "\"'`\\":
            quoted = self._quoted(v, b)
            if quoted is not None:
                return quoted
            if first in "\"'" and text.find(first, v + 1, b) < 0 and v + 1 < b:
                v += 1  # a quote never closed on the line is a delimiter
                first = text[v]
        end = b
        if self._masked is None:
            self._masked = any([m in text for m in values.MASKS])
        status = None
        if self._masked or first in "tfn":
            status = values.STATUS.match(text, v, b)
        if status is not None:
            return v, status.end()
        if first.isdigit() and text[v - 1 : v] == ":":
            end = _NONBLANK.match(text, v, b).end()  # one word, as a port is
        if self._run_starts:
            k = bisect.bisect_left(self._run_starts, v) - 1
            if k >= 0 and v < self._run_ends[k][1]:
                end = min(
                    end, self._run_ends[k][1]
                )  # a value inside a YAML key ends with it
        # A reference opening the value is one unit: no key inside it ends
        # the value (`$(vault kv get -field=password …)`).
        # Nor does one inside a string that opens it (`"x9=="+salt`).
        unit = v
        if first not in code.WORD:
            if first in _UNIT_FIRST:
                unit = self._unit_end(v, b)
            elif first in "\"'`\\" and (string := _string_at(text, v, b)):
                unit = string.end()
        j = bisect.bisect_right(key_starts, v if unit == v else max(v, unit - 1))
        if j < len(key_starts) and key_starts[j] < end:
            end = key_starts[j]
        if self.owned:
            end = min(end, self._owned_after(v))
        if not bare:
            since, sharp = self._sharp
            if not since <= v <= sharp:  # the first `#` from ``v`` on, kept
                sharp = text.find("#", v)
                sharp = len(text) if sharp < 0 else sharp
                self._sharp = v, sharp
            if sharp < end:
                since, comment = self._comment
                if not since <= v <= comment:  # the first comment, kept too
                    c = _COMMENT.search(text, v)
                    comment = len(text) if c is None else c.start()
                    self._comment = v, comment
                end = min(end, comment)
            # A bracket opened before the value on the line closes it: the
            # value of `{password: x}` ends at the `}`; an unopened closer is
            # the value's (`Xy7)pQ9zz`).
            close = self._brackets(v).enclosing(v, self._read_here)
            if close is not None and close < end:
                end = close
        while end > v and text[end - 1] in _TRAIL:
            end -= 1
        if end > v and text[end - 1] == "\\":
            eol = _BLANKS.match(text, end).end()  # type: ignore[union-attr]
            if eol >= len(text) or self._continues(eol + 1):
                end -= 1  # it joins the next record: a delimiter
                while end > v and text[end - 1] in _TRAIL:
                    end -= 1
        return (v, end) if end > v else None

    def _in_url(self, k: int) -> bool:
        """Whether a `?` stands before the query key at ``k`` in its run of
        characters a URL can hold. The run is kept: it holds many keys."""
        x, y, mark = self._url_run
        if not x <= k < y:
            a, b = self._line
            for m in _URL_CHARS.finditer(self.text, y if a <= y <= k else a, b):
                if m.end() > k:
                    x, y = m.span()
                    mark = self.text.find("?", x, y)
                    self._url_run = x, y, mark
                    break
            else:
                return False
        return 0 <= mark < k

    def _string_of(self, k: int) -> str:
        """The quote of the string the key at ``k`` stands in (none: "")."""
        text = self.text
        if text[k] in "\"'`":
            return ""  # a quoted key
        if text[k - 1] in "\"'`" and not self._read_here(k - 1):
            return text[k - 1]
        row = self._brackets(k)
        quote = row.string_at(k, self._read_here)
        if not row.quoted:
            self._unquoted = row.a, row.b
        return quote

    def _unit_end(self, v: int, b: int) -> int:
        """Where a reference opening the value at ``v`` ends (``v`` if none):
        ``$(…)`` and ``${…}`` balanced, ``{{…}}`` and a back-quoted run to
        their close."""
        for opener, closer in _UNIT_OPEN.items():
            if self.text.startswith(opener, v):
                break
        else:
            return v
        if len(closer) == 1 and len(opener) == 2:
            end = self._brackets(v).pairs(opener[1] + closer).get(v + 1, b + 1)
        else:
            end = self._find(closer, v + len(opener)) + len(closer)
        return end if end <= b else v

    def _quoted(self, v: int, b: int) -> Optional[tuple[int, int]]:
        text = self.text
        m = _string_at(text, v, b)
        inner = 2 if text.startswith('\\"', v) else 1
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
        if (
            text[a] in "[{"
            and text[b - 1] in "[{ \t"
            and a >= self._brackets(a).opens_from
        ):
            return
        value = given = text[a:b]
        if info.look == "handed" and text[a - 1] in values.QUOTES:
            given = text[a - 1 : b + 1]  # its quotes say it is a value
        memo = len(value) <= EXEMPT_MEMO_LENGTH
        asked = given, info
        said = self._exempt.get(asked) if memo else None
        if said is None:
            said = values.exempt(given, info)
            if memo and len(self._exempt) < MEMO_LINES:
                self._exempt[asked] = said
        if said:
            return
        if self.blocked and value[0] in _LEADS:
            at = a + 1
            while at < b and text[at] in _LEADS and self._block_after(at) != at:
                at += 1
            if at < b and self._block_after(at) == at:
                return  # brackets, then a mark: that mark (R13)
        if not self.blocked:
            stripped = value.strip()
            if stripped:
                if stripped[0] != value[0]:
                    a += len(value) - len(value.lstrip())
                self.spans.append((a, a + len(stripped), info.type))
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
        self._ahead = True  # at the text's end too: the reading depends on it
        if b >= limit or (p.sep == ":" and opens_block(text[lo : p.value_start])):
            return
        # The next line's reading, once a line: a line of `k: # k: # …` asks
        # once per key (S-L6b), each in constant work.
        if self._next_line[0] != b:
            na = b + 1
            nb = text.find("\n", na, limit)
            nb = limit if nb < 0 else nb
            nlo = na + _prefix(text, na, nb)
            lead = _LEAD.match(text, nlo, nb).end()  # type: ignore[union-attr]
            bare = _BARE.match(text, nlo, nb) is not None
            pair = self._first_pair(lead, nb) if lead < nb else None
            self._next_line = (b, na, nb, nlo, lead, bare, pair)
        _, na, nb, nlo, lead, bare, pair = self._next_line
        if lead >= nb or text[lead] in "\r#":
            return
        key_col = p.key_start - lo
        if text[nlo:lead].strip(" \t") == "-":
            col = text.index("-", nlo) - nlo
            if col >= key_col:
                said = keys.words(p.key)  # a plain name under `secrets` names one
                names = bool(said) and said[-1] in NAME_LISTS
                self._items_below(info, na, limit, col, names)  # `password:\n  - v`
            return
        deeper = (lead - nlo) > key_col and text[nlo:lead].strip(" \t") == ""
        if not deeper and not bare:
            return
        if pair is not None and not deeper:
            return  # a line of its own pairs
        if pair is not None and pair[0] == lead and pair[2] != "=":
            # A nested mapping's first line: its value is the secret's, its
            # key and separator are not (`password:\n  tok: V`).
            lead = pair[1]
            while lead < nb and text[lead] in " \t":
                lead += 1
            if lead >= nb:
                return
        ahead = self.marks
        if ahead._block_after(lead) == lead:
            return
        end = nb
        if self._continues(nb + 1):
            end = text.rfind("\\", lead, nb)  # it joins the next record
        while end > lead and text[end - 1] in _TRAIL:
            end -= 1
        quoted = self._quoted(lead, nb)
        a, e = quoted if quoted is not None else (lead, end)
        if e > a:
            ahead._judged(a, e, info)

    def _first_pair(self, a: int, b: int) -> Optional[tuple[int, int, str]]:
        """The first key and separator on ``[a, b)``: where the key starts,
        where the separator ends, and the separator. A mark ends a key (S-L2):
        a prompt's `root@<mark>:~#` is one, as `root@10.0.0.5:~#` was."""
        text = self.text
        m = KEYSEP.search(text, a, b)
        first = None if m is None else (m.start(), m.end(), m.group("sep"))
        starts, atoms = self.marks.starts, self.marks.blocked
        i = bisect.bisect_left(starts, a)
        while i < len(starts) and starts[i] < (b if first is None else first[0]):
            x, y = atoms[i]
            i += 1
            m = _MARK_SEP.match(text, y, b)
            if m is not None:
                while x > a and _is_key_char(text[x - 1]):
                    x -= 1
                return x, m.end(), m.group("sep")
        return first

    def _below(self, na: int, limit: int):
        """The lines from ``na`` on, each as ``(start, end, start after its
        record prefix)``: a value's block takes them to its dedent."""
        text = self.text
        while na < limit:
            nb = text.find("\n", na, limit)
            nb = limit if nb < 0 else nb
            yield na, nb, na + _prefix(text, na, nb)
            na = nb + 1

    def _items_below(
        self, info: Key, na: int, limit: int, col: int, names: bool = False
    ) -> None:
        """A key's block sequence (`password:` then `- v` lines): each item
        at column ``col`` or in a sequence nested deeper is a value, its
        dashes delimiters; an item that is a mapping is read as its own
        pairs; under a key naming a list of secrets (``names``) a plain name
        is a name, as in ``_items``."""
        text, ahead = self.text, self.marks
        for la, lb, nlo in self._below(na, limit):
            first = lead = _BLANKS.match(text, nlo, lb).end()  # type: ignore[union-attr]
            if lead >= lb or text[lead] == "\r":
                continue  # a blank line
            lead = _DASHES.match(text, lead, lb).end()  # type: ignore[union-attr]
            if first - nlo < col or (lead == first and first - nlo == col):
                return
            if lead == first or lead >= lb:
                continue  # an item's further line, or an empty item
            if KEYSEP.match(text, lead, lb) is not None or text[lead] == "#":
                continue
            end = lb
            while end > lead and text[end - 1] in _TRAIL:
                end -= 1
            quoted = self._quoted(lead, lb)
            if quoted is None and names and PLAIN_NAME.fullmatch(text, lead, end):
                continue
            a, e = quoted if quoted is not None else (lead, end)
            if e > a and ahead._block_after(a) != a:
                ahead._judged(a, e, info)

    def _long_string(self, info: Key, a: int, close: int, b: int) -> tuple[int, int]:
        """A string between tripled quotes (TOML's, Python's), its content
        ``[a, close)``: each of its lines is the value's. The line that closes
        it is read on after the quotes."""
        text, at = self.text, a
        self._ahead = self._ahead or close > b
        while at < close:
            end = text.find("\n", at, close)
            end = close if end < 0 else end
            lead = _BLANKS.match(text, at, end).end()  # type: ignore[union-attr]
            last = end
            while last > lead and text[last - 1] in " \t\r\\":
                last -= 1
            if last > lead and self.marks._block_after(lead) != lead:
                self.marks._judged(lead, last, info)
            at = end + 1
        if close > b:
            self._held = max(self._held, text.rfind("\n", 0, close) + 1)
        return a - 3, min(b, close + 3)

    def _block_below(self, p: _Pair, info: Key, lo: int, b: int, limit: int) -> None:
        """A block scalar's content (`password: |` then deeper lines): each
        line more indented than the key is the value's, and is read by
        nothing else (``_held``), so a block in a block is read once. Under a
        key that says only half, each line is judged and read as well."""
        text, ahead = self.text, self.marks
        self._ahead = True  # at the text's end too: the reading depends on it
        if b >= limit or info.look and b < self._looked:
            return
        key_col = p.key_start - lo
        for la, lb, nlo in self._below(b + 1, limit):
            lead = nlo
            while lead < lb and text[lead] in " \t":
                lead += 1
            if lead >= lb or text[lead] == "\r":
                continue  # a blank line is the block's
            if lead - nlo <= key_col:
                return
            if info.look:
                self._looked = lb + 1
            else:
                self._held = lb + 1
            end = lb
            while end > lead and text[end - 1] in " \t\r":
                end -= 1
            if ahead._block_after(lead) != lead:
                ahead._judged(lead, end, info)

    def _name_value(
        self, pairs: list[_Pair], key_starts: list[int], a: int, b: int, limit: int
    ) -> None:
        """``name: K`` then ``value: V``, on this line or the next (R9);
        ``key_starts`` are the line's value enders (``_value_ends``)."""
        text = self.text
        lowered = [p.key.lower() for p in pairs]
        names = [i for i, k in enumerate(lowered) if k in NAME_KEYS]
        if not names:
            return
        # The first `value` pair after each pair, found once from the right.
        after: list[int] = [-1] * len(pairs)
        nxt = -1
        for k in range(len(pairs) - 1, -1, -1):
            after[k] = nxt
            if lowered[k] in VALUE_KEYS:
                nxt = k
        seen, opened = a, -1  # the last `<` before the name no `>` closes
        given = -1  # the `value` a name before it was read for
        for i in names:
            p = pairs[i]
            if after[i] == given >= 0:
                continue  # each value is one name's, so each is read once
            lt = text.rfind("<", seen, p.key_start)
            gt = text.rfind(">", seen, p.key_start)
            opened = lt if lt > gt else -1 if gt >= 0 else opened
            seen = p.key_start
            # An attribute's value is one of its own tag's.
            tag_end = self._find(">", seen) if opened >= 0 else b
            got = self._extent(p.value_start, b, key_starts, False, p.key_start)
            if got is None:
                continue
            # Its end says what it names (``keys.MAX_KEY`` a segment): many
            # names may each read to the line's end.
            since = max(got[0], got[1] - 4 * keys.MAX_KEY)
            info = key_info(text[since : got[1]])
            if info is None or self.marks._blocked(since, got[1]):
                continue  # a name holding a written mark names nothing (rule 1)
            if after[i] >= 0:
                if pairs[after[i]].key_start < tag_end or opened < 0:
                    self._pair_value(pairs[after[i]], info, key_starts, b)
                    given = after[i]
                continue
            if tag_end < b:
                continue
            self._ahead = True  # at the text's end too: the reading depends on it
            if b >= limit:
                continue
            na = b + 1
            nb = text.find("\n", na, limit)
            nb = limit if nb < 0 else nb
            nlo = na + _prefix(text, na, nb)
            if _COMMENT_LINE.match(text, nlo, nb):
                continue
            ahead = self.marks
            nxt_pairs = ahead._pairs(nlo, nb)
            for q in nxt_pairs:
                if q.key.lower() in VALUE_KEYS:
                    ahead._pair_value(q, info, ahead._value_ends(nxt_pairs, nlo), nb)
                    break
            # A later name on this line reads the same next line: once.
            return

    def _pair_value(self, q: _Pair, info: Key, key_starts: list[int], b: int) -> None:
        v = q.value_start
        if v >= b or self._block_after(v) == v or values.NAMED.match(self.text, v):
            return
        got = self._extent(v, b, key_starts, False, q.key_start)
        if got is not None:
            self._judged(got[0], got[1], info)

    def _xml(self, a: int, b: int) -> None:
        shown = self._shown(a, b)
        for m in _XML_TAG.finditer(shown):
            self._xml_attributes(shown, m, a)

    def _xml_attributes(self, shown: str, tag: re.Match[str], base: int) -> None:
        """A `key="K"` or `name="K"` attribute, `K` naming a secret: the
        value is the tag's next `value="…"`, or its text. ``shown`` is the
        line from ``base`` (``_shown``)."""
        info = None
        for m in _XML_ATTR.finditer(shown, *tag.span(1)):
            part = _ATTR_PART.split(m.group(1))[-1]
            g = 2 if m.group(2) is not None else 3
            if part in ("key", "name") and info is None:
                info = key_info(m.group(g))
            elif part == "value" and info is not None:
                self._xml_content(base + m.start(g), base + m.end(g), info)
                return
        if info is not None:
            got = _XML_TEXT.match(shown, tag.end())
            if got is not None:
                self._xml_content(base + got.start(1), base + got.end(1), info)

    def _shown(self, a: int, b: int) -> str:
        """``text[a:b]`` with every byte a mark or a value already read holds
        shown as `1`: a tag is judged as the next pass sees it. ``a`` only
        grows, so each span is looked at once a line it reaches."""
        held = [(x, y) for x, y, _ in self._since(0, self.spans, a)]
        held += [(x, -y) for x, y, *_ in self._since(1, self.before, a)]
        held += [(x, -y) for x, y, *_ in self.beside]
        i = max(bisect.bisect_right(self.starts, a) - 1, 0)
        while i < len(self.starts) and self.starts[i] < b:
            held.append(self.blocked[i])
            i += 1
        return marks.stand_in(self.text, sorted(held), a, b)

    def _since(self, which: int, spans: list, a: int) -> list:
        """The spans of a list that may reach past ``a``."""
        i = self._past[which]
        while i < len(spans) and abs(spans[i][1]) <= a:
            i += 1
        self._past[which] = i
        return spans[i:]

    def _elements(self, a: int, b: int) -> None:
        """The elements a tag on the line ``[a, b)`` closes. Read by a cursor
        that only goes on: a tag counts when it is reached, after the values
        before it are read, and only on bytes no mark and no such value holds
        (``_shown``), so a byte that vetoes an element here vetoes it on the
        next pass. An element holds its text, its CDATA, or one element that
        holds only text; any other tag in it is not a value's."""
        text = self.text
        if self._element is None or self._tag_at > a:
            self._tag_at = max(a, self._tag_at) if self._element else a
        base = self._tag_at
        s, at, el = self._shown(base, b), 0, self._element
        while True:
            if el is not None and el.until:  # in a comment or a CDATA
                close = s.find(el.until, at)
                if close < 0:
                    self._element, self._tag_at = el, max(b - 2, base + at)
                    return
                if el.until == "]]>" and el.cdata is not None and el.cdata[1] < 0:
                    el.cdata = el.cdata[0], base + close
                at, el.until = close + 3, ""
                el.blank_from = base + at
            m = _XML_TOKEN.search(s, at)
            if m is None:
                break
            x, at, kind = base + m.start(), m.end(), m.lastgroup
            if m.group("open"):
                kind = "open"
            if kind in ("comment", "cdata"):
                if el is None:
                    el = _Element("", None, x)
                elif kind == "cdata" and not text[el.blank_from : x].strip():
                    el.cdata = base + at, -1
                el.until = "-->" if kind == "comment" else "]]>"
            elif kind == "open":
                name = m.group("open")
                parent = el
                if (
                    parent is None
                    or parent.info is None
                    or parent.child is not None
                    or text[parent.blank_from : x].strip()
                ):
                    parent = None
                info = key_info(name)
                if m.group("empty"):
                    el = None
                    continue
                if name == "value" and el is not None and el.named is not None:
                    if not text[el.blank_from : x].strip():
                        info, parent = el.named, None
                el = _Element(name, info, base + at, parent)
            elif kind == "close" and el is not None and el.name == m.group("close"):
                el = self._closed(el, x, base + at)
            else:
                el = None
        self._element, self._tag_at = el, b

    def _closed(self, el: _Element, x: int, after: int) -> Optional[_Element]:
        """The element ``el`` closes at ``x``: its value, if any, is read. The
        element its close leaves open, if one still matters."""
        a, e = el.start, x
        if el.child is not None:
            if self.text[el.blank_from : x].strip():
                return None
            a, e = el.child
        elif el.cdata is not None and not self.text[el.blank_from : x].strip():
            a, e = el.cdata
        if el.info is not None:
            self._xml_content(a, e, el.info)
        elif el.parent is not None:
            el.parent.child, el.parent.blank_from = (a, e), after
            return el.parent
        elif el.name == "name":
            info = None if self._blocked(a, e) else key_info(self.text[a:e].strip())
            if info is not None:
                return _Element("", None, after, named=info)
        return None

    def _xml_content(self, a: int, b: int, info: Key) -> None:
        text = self.text
        while a < b and text[a] in " \t\r\n":
            a += 1
        while b > a and text[b - 1] in " \t\r\n":
            b -= 1
        if b > a and self._block_after(a) != a:
            self._judged(a, b, info)

    def _sql(self, head: int, read: tuple[int, int]) -> tuple[int, int]:
        """Read the password statement whose head is at ``head``, unless a
        value already read or a mark holds the head; the bytes it owns (from
        its head to its last literal), or ``read``."""
        if read[0] <= head < read[1] or self._blocked(head, head + 1):
            return read
        # The match may read past the line, found or not, and where the text
        # ends decides it: not a function of the line (``line``'s memo).
        self._ahead = True
        got = self._statement(head)
        if got is None:
            return read
        self._literals(got, 0)
        return head, got.end

    def _statement(self, head: int) -> Optional[_Statement]:
        """The password statement at ``head``, read once."""
        if head not in self._statements:
            self._statements[head] = self._parse_statement(head)
        return self._statements[head]

    def _parse_statement(self, head: int) -> Optional[_Statement]:
        text = self.text
        if text[head] in "gG":
            m = self._brackets(head).grantee(head, self._find(";", head))
        else:
            m = SQL.match(text, head)
        out = _Statement([], 0)
        while m is not None and m.end() > out.end:
            got = self._literal(m)
            if got is None:
                break
            out.literals.append(got[:2])
            out.end = got[2]
            m = SQL_MORE.match(text, out.end)
        return out if out.literals else None

    def _literal(self, m: re.Match[str]) -> Optional[tuple[int, int, int]]:
        """The literal a password clause names, and where the clause ends;
        None for a dollar-quoted one its line does not close."""
        g = next(g for g in m.re.groupindex if m.group(g) is not None)
        s, e = m.span(g)
        if g.startswith("dollar"):
            tag = m.group(g)
            close = self._brackets(e).dollar(tag, e)
            return None if close < 0 else (e, close, close + len(tag))
        return s, e, m.end()

    def _literals(self, got: _Statement, since: int) -> None:
        """Each literal from ``since`` on is a password, unless written or
        exempt (a bind)."""
        for s, e in got.literals:
            if e <= s or s < since or self._block_after(s) == s:
                continue
            if not values.exempt(self.text[s:e], sql=True):
                self.spans.extend((x, y, "PASSWORD") for x, y in self._runs(s, e))

    def _sql_before(self, a: int, b: int) -> int:
        """A password clause on a line no statement on it holds (`CREATE USER
        app` then `IDENTIFIED BY '…'`): the last statement head before the
        line, when its statement runs on into it. Where that ends."""
        self._ahead = True  # the reading looks at the lines before
        head = self._last_head(a)
        got = self._statement(head) if head >= 0 else None
        if got is None or got.end <= a:
            return a
        self._literals(got, a)
        return got.end

    def _last_head(self, a: int) -> int:
        """The last statement head before the line at ``a`` on no blocked
        byte, or -1: found backwards by its words, to where the last search
        began, whose answer is kept."""
        low, (since, best) = self._low(), self._heads
        if since > a:
            since, best = 0, -1
        for w in _HEAD_WORDS:
            at = a
            while True:
                at = low.rfind(w, since, at)
                if at < 0 or at <= best:
                    break
                if _SQL_HEAD.match(self.text, at) is not None and not self._blocked(
                    at, at + 1
                ):
                    best = at
                    break
        self._heads = a, best
        return best

    def _sql_value(
        self, p: _Pair, end: int, key_starts: list[int]
    ) -> Optional[tuple[int, int]]:
        """The value of a pair in a DML clause, up to the clause's next `,`,
        its next word or its end, whatever calls or operators join its parts:
        every string literal and every word in it but a call's name, a bind
        exempt (R2's SQL scope). The bytes the first part holds: what else
        stands in the expression is also read by its own pairs. None for a
        value no SQL literal is (`'a'b`): it is read as on any line. The next
        key outside a literal ends the value."""
        text, at, depth = self.text, p.value_start, 0
        i = bisect.bisect_left(key_starts, max(at, p.key_start + 1))
        stop = key_starts[i] if i < len(key_starts) else end
        info = key_info(p.key)
        if info is None or self._block_after(at) == at:
            return at, at
        parts: list[tuple[int, int]] = []
        joined = True  # an operand may follow
        while at < stop and (m := _SQL_TOKEN.match(text, at, end)) is not None:
            if m.group("end"):
                if depth <= 0 or m.group() == ";":
                    break
                joined = True
            elif m.group("op"):
                joined = True
            elif m.group("open"):
                depth, joined = depth + 1, True
            elif m.group("close"):
                depth -= 1
                if depth < 0:
                    break
            else:
                word = m.group("word")
                if depth == 0 and not joined:
                    break
                if word:
                    if word.lower() in _SQL_CLAUSE:
                        break
                    s, e = m.start("word"), min(m.end(), stop)
                    if s < e and text[e : e + 1] != "(":
                        parts.append((s, e))
                elif m.group("tag"):
                    close = self._brackets(m.end()).dollar(m.group("tag"), m.end())
                    if not 0 <= close < end:
                        return None
                    parts.append((m.end(), close))
                else:
                    g = next(g for g in ("e", "s", "d") if m.group(g) is not None)
                    parts.append(m.span(g))
                at = close + len(m.group("tag")) if m.group("tag") else m.end()
                if not word and at < end and text[at] not in _SQL_AFTER:
                    return None  # a quote glued to more text encloses nothing
                joined = False
                continue
            at = m.end()
        if at > p.value_start:
            self._sql_to = max(self._sql_to, at)
        for s, e in parts:
            if e > s and self._block_after(s) != s:
                if not values.exempt(text[s:e], sql=True):
                    self.spans.extend((x, y, info.type) for x, y in self._runs(s, e))
        return parts[0] if parts else (p.value_start, p.value_start)

    def _forms(self, a: int, lo: int, b: int) -> None:
        """The forms with no separator (``forms``); ``lo``: where the line's
        prefix ends, -1 when it is not known."""
        may = self._standing or self._may_form()
        if may.any:
            lo = a + _prefix(self.text, a, b) if lo < 0 else lo
            for x, y, kind in forms.read(self.text, self._low(), lo, b, may):
                self._formed(x, y, kind)
        found = self._told_above(a, b)  # `token | x` is a log's prefix too
        if found is not None:
            self._ahead = True  # the lines above decide it: no memo
            for x, y, kind in found:
                self._formed(x, y, kind)

    def _told_above(self, a: int, b: int) -> Optional[list[forms.Found]]:
        """What the lines above say the line holds; None when they say nothing."""
        may = self._standing or self._may_form()
        if not (may.netrc or 0 <= may.ruled < a):
            return None
        if self._above is None:
            self._above = forms.Above(self.text)
        return self._above.read(a, b, may)

    def _may_form(self) -> forms.Standing:
        if self._standing is None:
            self._standing = forms.Standing(self._low(), self.here)
        return self._standing

    def _formed(self, x: int, y: int, kind: str) -> None:
        # A mark that starts it is that mark (R13); a pair's value is read once.
        if self._block_after(x) != x and not self._read_here(x):
            self.marks._judged(x, y, Key(kind))

    def _setter(self, a: int, b: int) -> None:
        text = self.text
        for m in SETTER.finditer(text, a, b):
            if self._blocked(*m.span(2)):
                continue
            info = key_info(m.group(2))
            if info is not None and self._block_after(m.start(4)) != m.start(4):
                self._judged(m.start(4), m.end(4), info)


_LETTERS = frozenset(string.ascii_letters)


def _word_before(text: str, since: int, at: int) -> int:
    """Where the word that ends one blank before ``at`` starts, looked for
    back to ``since``; -1 when there is none."""
    end = at - 1
    x = end
    while x > since and text[x - 1] in _LETTERS:
        x -= 1
    return x if since <= x < end and text[end] == " " else -1


def _phrase(text: str, lo: int, p: _Pair, edges: list[int]) -> str:
    """The key with the word one blank before it, when there is one: the
    key rule reads them together (`api key`, `failed password`, `using
    password`)."""
    if (
        p.key_start - lo < 2
        or text[p.key_start - 1] != " "
        or p.key != text[p.key_start : p.key_start + len(p.key)]
    ):
        return p.key
    at = _word_before(text, max(lo, p.key_start - 64), p.key_start)
    if at < 0:
        return p.key
    k = bisect.bisect_left(edges, p.key_start - 1) - 1
    at = max(edges[k], at) if k >= 0 else at
    if at > lo and _is_key_char(text[at - 1]) and (k < 0 or edges[k] != at):
        return p.key  # a whole word only: `proxy_pass` gives no `pass`
    return text[at : p.key_start] + p.key


#: Keys that name a value and not whose: the word before one says that (`set
#: password value=x`).
_SAYS_VALUE = frozenset(("value", "string", "code"))


def _pairs_up(before: str, key: str) -> bool:
    """Whether a secret word before ``key`` names its value: the two make one
    of the key rule's pairs (`api key`), or the key only says `value`."""
    second = keys.words(key)
    if not second:
        return False
    if len(second) == 1 and second[0] in _SAYS_VALUE:
        return True
    first = keys.words(before)
    if not first:
        return False
    if second[0] == "key" and first[-1] in keys.QUALIFIERS:
        return True
    return any(second[0] == b and first[-1].endswith(a) for a, b in keys.PAIRS)


def property_is_text(text: str, a: int, b: int) -> bool:
    """Whether what reads as a YAML node property, ``text[a:b]`` with the
    blanks after it, may be a password before more text (`!Winter2026 is
    refused`): its name holds a digit or a sign no usual tag or anchor does.
    It is then the value's first word, unless a bracket or a block header
    follows, or (the caller's to say) a mark or a reference."""
    if _NOT_A_NAME.search(text[a + 1 : b].rstrip(" \t")) is None:
        return False
    return text[b : b + 1] not in "[{" and _HEADER_LINE.match(text, b) is None


def _is_key_char(c: str) -> bool:
    """Whether ``c`` may be part of a plain key (``KEYSEP``)."""
    return c.isalnum() or c in "_.-/@$"


def _prefix(text: str, a: int, b: int) -> int:
    """The length of the record prefix of the line ``text[a:b]``."""
    m = PREFIX.match(text, a, b)
    return m.end() - a if m is not None else 0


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


_LIST_TOKEN = re.compile(
    r"""(?P<string>\\"(?:[^"\\\n]|\\[^"\n])*+\\"|"(?:[^"\\\n]|\\.)*+"|'(?:[^'\n]|'')*+')"""
    r"""|(?P<open>[\[{(])|(?P<close>[\]})])|(?P<comma>,)"""
)


def _bracketed(text: str, a: int, b: int) -> Iterator[list[tuple[int, int]]]:
    """The elements of each `[…]` on the line, one never closed included,
    each without its blanks. In a list, a `[` glued to a word is the word's
    (`-pa[b`). One scan, whatever the nesting: an element ends where a list
    inside a list in it opens, so two hold a character at most."""
    stack: list[list] = []  # where its element starts, its elements, the cut

    def element(start: int, end: int, items: list, cut: int) -> None:
        end = min(end, cut)
        while start < end and text[start] in " \t":
            start += 1
        while end > start and text[end - 1] in " \t":
            end -= 1
        if end > start:
            items.append((start, end))

    at = text.find("[", a, b)
    while at < b:
        m = _LIST_TOKEN.search(text, at, b)
        if m is None:
            break
        at = m.end()
        if m.group("open"):
            glued = bool(stack) and text[m.start() - 1] not in " \t,[{(=:\"'"
            lists = m.group() == "[" and not glued
            stack.append([at if lists else -1, [], b])
            if len(stack) > 2 and not glued:
                stack[-3][2] = min(stack[-3][2], m.start())
        elif stack and m.group("comma"):
            start, items, cut = stack[-1]
            if start >= 0:
                element(start, m.start(), items, cut)
                stack[-1] = [at, items, b]
        elif stack and m.group("close"):
            start, items, cut = stack.pop()
            if start >= 0:
                element(start, m.start(), items, cut)
                if len(items) > 1:
                    yield items
    for start, items, cut in stack:
        if start >= 0:
            element(start, b, items, cut)
            if len(items) > 1:
                yield items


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
    return keys.may_name_secret(low) or any(
        w in low for w in EXTRA_TRIGGERS + commands.TRIGGERS
    )


def read_text(text: str, blocked: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    """Every span the line reader finds in ``text`` as a text of its own."""
    lines = Lines(text, blocked)
    lines.read(0, len(text))
    return lines.spans


def cannot_yield(content: str) -> bool:
    """(b) For a text holding no written mark: whether no line of it can give
    a span (``Lines._may_yield``)."""
    lines = Lines(content, [])
    at = joined = 0  # the command line read last ends before ``joined``
    while at <= len(content):
        end = content.find("\n", at)
        end = len(content) if end < 0 else end
        if at >= joined:
            # A client and its flag may stand on two lines of one command.
            joined = lines._joined_to(end) + 1
            if lines._commanded(at, joined - 1):
                return False
        if lines._may_yield(at, end):
            return False
        may = lines._standing or lines._may_form()
        if may.any:
            lo = at + _prefix(content, at, end)
            if forms.read(content, lines._low(), lo, end, may):
                return False
        at = end + 1
    return True


def _keyed(text: str, a: int, x: int, run_end: int, word_end: int, b: int) -> bool:
    """(a) Whether the trigger at ``x``, whose key characters run to
    ``run_end`` and whose non-blank characters to ``word_end``, may stand in
    a key the key rule reads, or be the word a phrase key starts with. False
    only where every pair that could hold it is known here and none names a
    secret: no separator follows it; or the run starts the line or follows a
    blank, no YAML key written as one run holds it, no key follows it by one
    blank, and the plain key at the run, with its subscript or index and the
    word before it, names nothing or has no separator."""
    if word_end - 1 > run_end and text[word_end - 1] == ":":
        return True  # a YAML key written as one run may hold it
    if _AFTER_RUN.match(text, run_end, b) is None and not (
        text.startswith(" ", run_end)
        and text.endswith(":", 0, _NONBLANK.match(text, run_end + 1, b).end())
    ):
        return False
    s = x
    while s > a:
        c = text[s - 1]
        if c.isalnum() or c in _KEY_CHAR_EXTRA:
            s -= 1
        else:
            break
    if s > a and text[s - 1] not in " \t":
        return True  # glued to something before it: read in full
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
        w = _word_before(text, max(a, s - 64), s)
        if w >= 0 and not (w > a and _is_key_char(text[w - 1])):
            return key_info(text[w:s] + key) is not None
    return False


#: Blanks then one separator character: the plain tail of a key.
_SEP_AT = re.compile(r"[ \t]*+[:=>]")
