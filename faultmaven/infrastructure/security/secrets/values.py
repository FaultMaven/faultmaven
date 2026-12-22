"""The value rule (plan 7 §3 VL): whether the value under a secret key is a
secret's characters. It fails closed. A value is exempt only when it is,
whole, one of the forms below. Every other value is a secret, a status word,
a path, a port or a dictionary word included (ruling R2):

- empty, or an empty quoted string, list or mapping written as text
  (``""``, ``[]``, ``{}``);
- a written mark (``marks``): what a pass already wrote (rule 2);
- mark-like text (``MARK_LIKE``: ``***``, ``xxxx``, ``WITHHELD``,
  ``[FILTERED]``), only as the whole value;
- a reference (``REFERENCE_FORMS``): ``${X}`` (not ``${X:-word}``),
  ``${{ … }}``, ``$(…)``, one ``{{ … }}``, ``%(name)s``, an all-caps
  ``$VAR``, ``$1``, or a ``<placeholder>`` holding no blank (ruling R10: a
  reference is not a credential);
- a type literal: ``null``, ``~``, ``true``, ``false``, in any case;
- in a SQL statement only, a bind parameter: ``?``, ``:name``, ``%s``
  (R2's SQL scope; universal, ``:name`` would clear ``password=:Summer2024``);
- under a path-guarded key (``pwd``), a value starting with a path: the
  working directory (R3; ``pwd=/S3cr3tP4ss`` is a named cost).

A value is judged by its text, the same parsed or not (§2.3 rule 3): one pair
of quotes enclosing the whole value (``"``, ``'`` or a back-quote) is not
part of it. A parsed mapping or list is no value at all; the reader descends
into it. Only the value's own text decides: its key decides nothing here
(``keys`` decides the key). Contract: a reader passes a parsed scalar's
SOURCE text, never ``str()`` of a node, so ``True`` and ``"True"`` are judged
as written.

Accepted costs of the rulings, each a row: ``$P4SSW0RD`` and ``<Hunter2>``
read as references (R10); ``PasswordAuthentication: no``, ``password_required:
yes`` and numbers under ``access_token_lifetime`` are read as secrets (R2).
Every form is load-bearing: removing it fails a row of ``rules.jsonl``.
"""

from __future__ import annotations

import re

from faultmaven.infrastructure.security.secrets import marks
from faultmaven.infrastructure.security.secrets.keys import key_info

#: Mark-like text other tools write in a value's place, by name.
MARK_LIKE_FORMS: dict[str, str] = {
    "stars": r"\*{3,}",
    "xs": r"x{4,}|X{4,}",
    "withheld": r"WITHHELD",
    "filtered": r"\[FILTERED\]",
}
#: A variable's name inside ``${…}``: `X`, `var.db_password`, `env:X`.
_NAME = r"[A-Za-z_][\w.]*(?::[A-Za-z_][\w.]*)?"
#: Whole references, by name: the value names where the secret comes from.
#: A ``${X:-word}`` default or ``${X:+word}`` alternative word is a value,
#: not a reference; ``${X}``, ``${X:-}``, ``${X:?message}`` and a default
#: that is itself a reference are references.
REFERENCE_FORMS: dict[str, str] = {
    "template": r"\$?\{\{(?:(?!\}\})[^\n])*\}\}",  # {{ .Values.x }}, ${{ secrets.X }}
    "braced": (
        rf"\$\{{{_NAME}"
        rf"(?::?\?[^\n{{}}]*|:?[-=+](?:\$\{{{_NAME}\}}|\${_NAME})?)?\}}"
    ),
    "command": r"\$\((?:[^()\n]|\([^()\n]*\))*\)",  # $(cmd args), one level nested
    "printf": r"%\(\w+\)s",  # %(name)s
    "variable": r"\$[A-Z_][A-Z0-9_]*",  # $VAR, all caps
    "positional": r"\$[0-9]",  # $1; `$12345678` is a value
    "placeholder": r"<[A-Za-z][\w-]*>",  # <your-password>, no blank
}
#: The type literals, in any case.
LITERALS = ("null", "~", "true", "false")
#: SQL bind parameters, by name: exempt only inside a statement the SQL
#: reader owns.
SQL_BIND_FORMS: dict[str, str] = {
    "question": r"\?",
    "named": r":(?:[a-z_][a-z0-9_]*|[A-Z_][A-Z0-9_]*)",  # `:Winter26x` is a value
    "percent": r"%s",
}
#: Empty containers written as text.
EMPTY = re.compile(r"\[\s*\]|\{\s*\}")
#: A flag's or an option's setting that a sentence goes on after
#: (`reset_password=true for 14 accounts`): it ends there, and is no secret.
#: Never one in quotes; a passphrase of that form is lost (a named limit).
STATUS = re.compile(
    r"(true|false|null)(?=[ \t]++(?:for|in|on|at|by|from|since|after|during)\b)"
)
#: A path: what a path-guarded key's value starts with when it is one.
PATH_START = re.compile(r"[/~]")
#: The quotes that may enclose a whole value; a back-quote pair is a quote
#: too (Markdown code in a chat turn), so ``\`hunter2\``` is judged inside.
QUOTES = ('"', "'", "`")


def _one(forms) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{f})" for f in forms))


MARK_LIKE = _one(MARK_LIKE_FORMS.values())
REFERENCE = _one(REFERENCE_FORMS.values())
LITERAL = re.compile("|".join(map(re.escape, LITERALS)), re.IGNORECASE)
SQL_BIND = _one(SQL_BIND_FORMS.values())


def unquoted(value: str) -> str:
    """``value`` without one pair of quotes enclosing all of it."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in QUOTES:
        return value[1:-1]
    return value


def _is_reference(v: str) -> bool:
    """A reference, or one whose name a shape reader redacted."""
    return REFERENCE.fullmatch(v) is not None or (
        v.startswith("${") and v.endswith("}") and marks.is_written(v[2:-1])
    )


def is_reference(value: str) -> bool:
    """Whether ``value``, whole or in one pair of quotes, is a reference."""
    return _is_reference(unquoted(value.strip()).strip())


#: What may stand before a mark that starts a value: brackets, blanks.
_LEAD = re.compile(rf"(?:(?!{marks.WRITTEN_RE.pattern})[\s()\[\]{{}}<>,;])*+")


def lead(value: str) -> int:
    """How many brackets and blanks ``value`` starts with."""
    return _LEAD.match(value).end()  # type: ignore[union-attr]


def after_mark(value: str, mark: str) -> bool:
    """Whether ``value``, its marks each shown as ``mark``, starts with one,
    but for brackets, blanks and quotes: it is that mark (R13)."""
    return value.lstrip(" \t()[]{}<>,;\"'`\\").startswith(mark)


#: A bracket alone opens what is on the next lines.
_OPENERS = ("[", "{", "(")


def exempt(
    value: str, *, path_guard: bool = False, sql: bool = False, count: bool = False
) -> bool:
    """Whether ``value``, whole, is not a secret's characters."""
    v = unquoted(value.strip()).strip()
    if v[:1].isalnum():  # no mark, reference, bind or path starts so
        if LITERAL.fullmatch(v) or MARK_LIKE.fullmatch(v):
            return True
        return count and v.isdecimal()  # a count of tokens, no token
    if not v or v in _OPENERS or EMPTY.fullmatch(v):
        return True
    if marks.is_written(v) or MARK_LIKE.fullmatch(v):
        return True
    if _is_reference(v) or LITERAL.fullmatch(v):
        return True
    if v[0] == "=" and (LITERAL.fullmatch(v, 1) or REFERENCE.fullmatch(v, 1)):
        return True  # `x.credentials==null`
    if sql and SQL_BIND.fullmatch(v):
        return True
    return path_guard and PATH_START.match(v) is not None


def judge(
    key: str, value: str, *, sql: bool = False, query: bool = False
) -> str | None:
    """The type of the secret ``value`` holds under ``key``, else None: the
    key rule, then the value rule."""
    info = key_info(key, query=query)
    if info is None or exempt(
        value, path_guard=info.path_guard, sql=sql, count=info.count
    ):
        return None
    return info.type
