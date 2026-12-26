"""The code judge (plan 7, stage B6): whether an unquoted value is written in a
programming language, and which of its characters may be a secret.

``read(text, v, b, …)`` reads the value starting at ``v`` on a line ending at
``b``. A value it does not know as code is None, and is judged as text. Of one
it knows (``os.environ["K"]``, ``cfg.get("k") or "literal"``, ``await
f(x).token``) only the string literals are values, each judged by the caller,
since a secret written in code is written in one. Not judged:

- a subscript's string (``x["NAME"]``);
- the first argument of a call that looks a name up (``LOOKUPS``, or one
  named `get…`), and of a `get…` any that itself names a secret
  (``getattr(settings, "jwt_secret_key")``);
- a keyword argument that describes (``SAYINGS``), and a dict's key.

What makes a value code, fail closed:

- a dotted name with a call or a subscript after it;
- one name with a call or a subscript, only after a blank (``K = f("x")``) and
  only when what it is given is empty, a string, a name of two parts or a
  keyword argument (``PASSWORD=Summer(24)`` is text);
- a dotted name alone, when its first part is one code keeps settings by
  (``ROOTS``), or of three parts and more when its last names a secret; of two
  parts, only as a call's argument (``bare``);
- one name alone that is the key's own (``password=db_password``), only as a
  call's argument or under a quoted key in a literal (``bare``);
- numbers joined by an operator (``60 * 60 * 2``).

It ends where its line's value may end: at the line end, a comment, a ``,``,
``;`` or a closing bracket. Anything else after it makes it text.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional

from faultmaven.infrastructure.security.secrets.keys import key_info, words

#: What a call looks up by its first argument, by the call's last name.
LOOKUPS = frozenset("""
    get getenv environ env fetch dig lookup read config secret get_secret
    getsecret get_secret_string get_secret_value getproperty getstring getparameter prompt getpass input
    """.split())
#: Keyword arguments that say something of a value and never are one.
#: What an argument is given to say there is none (`f(password=None)`).
NOTHING = frozenset("None nil undefined".split())
SAYINGS = frozenset("description help title algorithm alg".split())
#: What an `encode` or a `decode` is given.
_CHARSET = re.compile(r"(?i:utf-?8|ascii|latin-?1)")
#: The names code keeps its settings and its caller's values under.
ROOTS = frozenset("""
    os process self this req request var local module data settings config cfg
    conf args opts options params env ctx context app event props state input
    """.split())
#: Type names an annotation gives (``password: str``), and those written only
#: in a language where a field's declaration may end its line with one.
TYPES = frozenset(
    "str string String int bool boolean bytes char SecretStr any Any object".split()
)
_TYPES = f"(?:{'|'.join(sorted(TYPES))})"
_NAMED_TYPE = (
    rf"(?:(?:Optional|List|list|Union|Final|Annotated)\[[\w ,.|]*+(?:\[[\w ,.|]*+\][\w ,.|]*+)*+\]|{_TYPES}\b(?:\[\])?+\??+)"
    r"(?:[ \t]*+\|[ \t]*+(?:None|null|undefined|str|string|bytes))*+"
)
TYPE = re.compile(_NAMED_TYPE)
_TYPE_ENDS = re.compile(
    r"[ \t]*+(?:=[ \t]*+(?:None|null|undefined)(?=[ \t\r]*+(?:[,;)#]|$))"
    r"|(?P<set>=(?!=)[ \t]*+)|[,;)])"
)
_TYPE_ALONE = re.compile(
    r"(?:str|bytes|SecretStr|String|(?:Optional|Union|List|list)\[.*\]|.*\|.*)[ \t]*+$"
)
_WORD = r"[A-Za-z_$][\w$]*+"
_NAME = re.compile(
    rf"(?:(?:await|new|not|return|typeof)[ \t]++)?+[!&*]?+({_WORD}(?:\??\.{_WORD}|::{_WORD})*+)"
)
_MORE = re.compile(rf"\??\.{_WORD}(?:\??\.{_WORD})*+[!?]?+")
STRING = re.compile(
    r"""(?P<p>[rbfuRBFU]{0,2}+)(?P<q>"(?:[^"\\\n]|\\.)*+"|'(?:[^'\\\n]|\\.)*+'|`[^`\n]*+`)"""
)
_MEMBER = re.compile(r"\??\.|::")
_NUMBER = re.compile(r"-?[0-9][0-9_]*+(?:\.[0-9]++)?+(?![\w.])")
_JOINS = re.compile(
    r"[ \t]*+(?:\|\||\?\?|&&)[ \t]*+|[ \t]++(?:or|and|if|else|\+|\?|:|==|!=)[ \t]++|(?<=[)\]\"'])\+(?=[\w\"'])"
)
_SUM = re.compile(r"[ \t]++[*+/\-][ \t]++")
_ENDS = re.compile(r"[ \t]*+(?:\r?$|[ \t](?:#|//)|[,;)\]}]|=>)")
_PLAIN_ARGUMENT = re.compile(
    rf"[ \t]*+(?:$|[rbfu]?[\"'`]|[&*]?{_WORD}(?:(?:\.{_WORD})++|[ \t]*+=(?!=)))"
)
#: What a value that is code starts with: asked before anything is read.
_START = re.compile(r"[A-Za-z_$!&*(0-9\-]")

#: Parentheses within parentheses that are read: deeper, a value is text.
MAX_DEPTH = 8

#: What may be code, asked of every value before any of this is read: a name
#: glued to what makes it an expression, a parenthesis, a sum, a type name
#: before what ends one; or (``name``) one name alone, which only a call or a
#: quoted key makes code.
MAYBE = re.compile(
    r"(?:(?:await|new|not|return|typeof)[ \t]++)?+[!&*]?+"
    r"(?:[A-Za-z_$][\w$]*+(?:[.(\[?!]|::)"
    r"|\(|-?[0-9][0-9_.]*+[ \t]*+[*+/\-]"
    r"|(?P<name>[A-Za-z_$][\w$]*+)(?=[ \t\r]*+(?:[,;)}\]=|]|$)|[ \t]++(?:or|and|if|\?)))"
)
#: What it starts with: asked before the expression, as most values do not.
FIRST = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_$!&*(-0123456789"
)

#: What a word starts with: a value that does is none of what a sign starts.
WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789")
#: What ends one word that is a whole value.
CLOSES = frozenset(",;)]}")

Literals = list[tuple[int, int]]


class Place(NamedTuple):
    """Where a value stands: under what ``key``; whether after a blank
    (``spaced``); as a call's argument or a literal's value under a quoted key
    (``bare``); after a type and a `=` (``declared``)."""

    key: str
    spaced: bool
    bare: bool
    declared: bool = False


def _own(name: str, key: str) -> bool:
    """Whether ``name`` is the key's own (``token=access_token``), or one word
    for the same (``password=pwd``). One with a digit, or that ends in another
    secret word (``password=changeme_pass``), may be the secret itself."""
    if any(c.isdigit() for c in name):
        return False
    said, asked = words(name), words(key.rsplit(".", 1)[-1])
    if said[-1:] == asked[-1:] != []:
        return True
    info, own = key_info(name), key_info(key)
    return len(said) == 1 and None not in (info, own) and info.type == own.type


def typed(text: str, v: int, b: int) -> Optional[int]:
    """Where a value after a type starts (``str = "x"``), the line's end when
    the type is all there is, or None when ``v`` starts no type."""
    m = TYPE.match(text, v, b)
    if m is None:
        return None
    end = _TYPE_ENDS.match(text, m.end(), b)
    if end is None:
        return (
            b
            if _TYPE_ALONE.fullmatch(text, v, b) and m.end() >= _trim(text, v, b)
            else None
        )
    return end.end() if end.group("set") else m.end()


def _trim(text: str, v: int, b: int) -> int:
    while b > v and text[b - 1] in " \t\r":
        b -= 1
    return b


def read(
    text: str,
    v: int,
    b: int,
    close: dict[int, int],
    place: Place,
    depth: int = 0,
) -> Optional[tuple[int, Literals]]:
    """The code at ``v``: where it ends and the literals in it, or None.
    ``close``: each `(` and `[` of the line that closes, to just past its
    close."""
    if depth > MAX_DEPTH or _START.match(text, v) is None:
        return None
    literals: Literals = []
    code, at = False, v
    while True:
        got = _term(text, at, b, close, place, literals, depth)
        if got is None:
            return None
        at, said = got
        code = code or said
        joined = _JOINS.match(text, at, b)
        if joined is None or joined.end() >= b:
            break
        at = joined.end()
        place = place._replace(spaced=True)
    if not code or _ENDS.match(text, at, b) is None and at < b:
        return None
    return at, literals


def _term(
    text: str,
    at: int,
    b: int,
    close: dict[int, int],
    place: Place,
    literals: Literals,
    depth: int,
) -> Optional[tuple[int, bool]]:
    """One operand at ``at``: its end, and whether it alone is code."""
    if at >= b:
        return None
    string = STRING.match(text, at, b)
    if string is not None:
        literals.append((string.start("q") + 1, string.end("q") - 1))
        return _trailers(text, string.end(), b, close, literals)[0], False
    if text[at] == "(":
        end = close.get(at)
        if end is None or end > b or end == at + 2:
            return None
        inner = read(
            text, at + 1, end - 1, close, place._replace(spaced=True), depth + 1
        )
        if inner is None or _trim(text, inner[0], end - 1) != inner[0]:
            return None
        literals += inner[1]
        return _trailers(text, end, b, close, literals)[0], True
    number = _NUMBER.match(text, at, b)
    if number is not None:
        end, n = number.end(), 1
        while place.spaced and (sign := _SUM.match(text, end, b)) is not None:
            number = _NUMBER.match(text, sign.end(), b)
            if number is None:
                return None
            end, n = number.end(), n + 1
        return end, n > 1
    name = _NAME.match(text, at, b)
    if name is None:
        return None
    said = name.group(1)
    parts = _MEMBER.split(said)
    end, used = name.end(), 0
    if end < b and text[end] in "([":
        set_to = place.declared or text[at - 2 : at] == "= "
        if len(parts) == 1 and not (set_to and _opens(text, end, b)):
            stop = close.get(end, b + 1)
            if not place.spaced or stop > b:
                return None
            plain = (
                place.declared
                or _looks_up(said.lower())
                or _PLAIN_ARGUMENT.match(text, end + 1, stop - 1)
            )
            if not plain:
                return None
        end, used = _trailers(text, end, b, close, literals, parts[-1])
        if not used:
            return None
        return end, True
    if any(c.isdigit() for part in parts[1:] for c in part):
        return end, False  # no call: `config.Winter2026` may be a password
    if parts[0] in ROOTS and len(parts) > 1:
        return end, True
    if said in NOTHING:
        return end, place.bare
    if key_info(parts[-1]) is None:
        return end, False
    if len(parts) == 1:
        return end, place.bare and _own(said, place.key)
    return end, len(parts) > 2 or place.bare


def _trailers(
    text: str,
    at: int,
    b: int,
    close: dict[int, int],
    literals: Literals,
    name: str = "",
) -> tuple[int, int]:
    """The calls, subscripts and attributes glued at ``at``: where they end
    and how many are calls or subscripts."""
    used = 0
    while at < b:
        c = text[at]
        if c in "([":
            end = close.get(at)
            if end is None and c == "(" and _opens(text, at, b):
                return b, used + 1  # its arguments are on the next lines
            if end is None or end > b:
                break
            if c == "(":
                _arguments(text, at + 1, end - 1, name.lower(), literals)
            at, used, name = end, used + 1, ""
            continue
        more = _MORE.match(text, at, b)
        if more is None:
            if c in "!?" and text[at + 1 : at + 2] in (".", "[", "("):
                at += 1
                continue
            break
        at = more.end()
        name = more.group().rsplit(".", 1)[-1].rstrip("!?")
    return at, used


def _opens(text: str, at: int, b: int) -> bool:
    """Whether the `(` at ``at`` is the last of its line."""
    return _trim(text, at, b) == at + 1


def _looks_up(name: str) -> bool:
    return name in LOOKUPS or name.startswith("get")


_KEYWORD = re.compile(r"(\w+)[ \t]*=$")
_DICT_KEY = re.compile(r"[ \t]*+:")
_ARGUMENT = re.compile(
    r"""(?P<open>[\w$]*+[(\[])|(?P<close>[)\]])|(?P<comma>,)|(?P<q>"(?:[^"\\\n]|\\.)*+"|'(?:[^'\\\n]|\\.)*+'|`[^`\n]*+`)"""
)


def _arguments(text: str, a: int, b: int, name: str, literals: Literals) -> None:
    """The literals among the arguments of ``name``, those of the calls in
    them included."""
    # Of each open call: its first argument is a name's, its bracket, and
    # whether it gets by name.
    stack = [(_looks_up(name), "(", name.startswith("get"))]
    for m in _ARGUMENT.finditer(text, a, b):
        kind = m.lastgroup
        if kind == "open":
            said = m.group()
            called = said[:-1].lower()
            stack.append((_looks_up(called), said[-1], called.startswith("get")))
        elif kind == "close":
            if len(stack) > 1:
                stack.pop()
        elif kind == "comma":
            stack[-1] = (False, *stack[-1][1:])
        else:
            first, opener, gets = stack[-1]
            before = text[max(a, m.start() - 24) : m.start()].rstrip()
            keyword = _KEYWORD.search(before)
            if keyword is not None and keyword.group(1).lower() in SAYINGS:
                continue
            if _CHARSET.fullmatch(text, m.start("q") + 1, m.end("q") - 1):
                continue
            if gets and key_info(m.group("q")[1:-1]) is not None:
                continue
            if before[-1:] in ("{", ",") and _DICT_KEY.match(text, m.end(), b):
                continue
            # A subscript's string is glued after a name: `x["K"]`; a list's
            # is not, and is a value.
            if not first and not (
                opener == "[" and text[m.start() - 2 : m.start() - 1].isalnum()
            ):
                literals.append((m.start("q") + 1, m.end("q") - 1))
