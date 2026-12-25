"""Secrets written with no separator between a key and its value (plan 7, stage
B6). Each form is closed: a fixed word order, or a fixed place on the line,
and what stands in it is judged by the value rule as any value is.

- Said in a sentence (``SAID``): `the token was X`, `secret "X"`, `password
  changed to "X"`, `the password for app is "X"`. In quotes it is read unless it
  is a name (``values.is_name``); bare, only when it is opaque
  (``values.opaque``), or, after a word for a password, when it is composed as
  one (``values.composed``): right after the word (`user app, password X.`) only
  where the clause ends with it. German, Dutch, French, Spanish and Portuguese
  say a password with their own word. A
  `key` is one only as `the key` or by a word before it (`encryption key`,
  never `cache key`).
- In a cookie (``cookies``): `Cookie:`, `Set-Cookie:`, `cookie="…"`, curl's
  `-b`. Every pair with an opaque value, the attributes never.
- A directive (``DIRECTIVES``): `requirepass X`, a device's `username u
  password 0 X`, `.netrc`'s, redis's `user u on >X`, Dockerfile's `ENV K X`.
- A password piped to a client (`echo X | docker login --password-stdin`), a
  setter named for it (`setPassword("X")`), a keystore tool's flag
  (`-storepass X`) and a `.pgpass` line whose port is 5432 or `*`.

``read`` gives ``(start, end, type)``; a table's rows are ``lines``'s, since
they are read by the rule line above them.
"""

from __future__ import annotations

import re
from typing import Collection, Iterator, Optional

from faultmaven.infrastructure.security.secrets import clock, values
from faultmaven.infrastructure.security.secrets.keys import key_info

Found = tuple[int, int, str]

#: What a line must hold, besides the key rule's words, for a form to stand on
#: it: searched for as every trigger is.
QUERIES = ("sig=", "signature=")  # a URL's, that no key word names
TRIGGERS = (
    *("kennwort", "wachtwoord", "contrase", "senha"),
    *("cookie", "snmp-server community", " on >", ":5432:", ":*:"),
    *QUERIES,
)

#: The words a sentence calls a secret by, and the type each says. One
#: expression a word: it starts with the word, so the text is searched for that
#: first, a fraction of a scan for any of them.
SAID: dict[str, str] = {
    "password": "PASSWORD",
    "passwd": "PASSWORD",
    "passphrase": "PASSWORD",
    "passcode": "PASSWORD",
    "pwd": "PASSWORD",
    "pw": "PASSWORD",
    "passwort": "PASSWORD",
    "kennwort": "PASSWORD",
    "wachtwoord": "PASSWORD",
    "mot de passe": "PASSWORD",
    "contraseña": "PASSWORD",
    "senha": "PASSWORD",
    "token": "TOKEN",
    "secret": "SECRET",
    "credential": "SECRET",
    "key": "SECRET",
}
#: What opens a quoted value, and what closes it.
_QUOTES = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’", "«": "»", "„": "“”"}
_OPENS = "[" + "".join(_QUOTES) + "]"
#: The words of another language, and how it says `is`.
FOREIGN = {
    "passwort": "ist|lautet|war",
    "kennwort": "ist|lautet|war",
    "wachtwoord": "is|was",
    "mot de passe": "est|était",
    "contraseña": "es|era",
    "senha": "é|era",
}
#: The words a bare value may follow that is shorter than an opaque one.
_SHORT = frozenset(w for w, kind in SAID.items() if kind == "PASSWORD")


def _sentence(w: str) -> str:
    links = "is|was|to|now|value|from"
    said = w
    if w == "key":
        said += r"(?<![a-z]key)(?:[ \t]\d{1,2}+:)?+"  # `Unseal Key 1: X`
    elif w == "pw" or w in FOREIGN:
        # The word first: a search goes to it, not to every place.
        said = rf"{w}(?<![^\W_]{w})(?!\w)"
    if w in FOREIGN:
        links = FOREIGN[w]
        said += r"(?:[ \t]?:)?+"
    elif w != "token":
        said += r"(?:s(?!\w))?+"
    return (
        said + r"(?:[\"'`](?=[ \t]++(?:is|was|to|now)[ \t]))?+"
        r"(?:[ \t]++(?:for|of|on)(?:[ \t]++[\w.@\\\-]++){1,5}?(?=[ \t]++(?:is|was)[ \t]))?+"
        r"(?:[ \t]++(?:was|is)(?=[ \t]++(?:changed|set|reset|updated|rotated)[ \t]))?+"
        r"(?P<did>[ \t]++(?:changed|set|reset|updated|rotated)(?=[ \t]))?+"
        rf"(?P<links>(?:[ \t]++(?:{links})(?=[ \t])){{0,3}}+)[ \t]++"
        rf"(?={_OPENS}|" + (r"\S{6})" if w in _SHORT else r"[\w+/=.~%\-]{20})")
    )


_SAID = {w: re.compile(_sentence(w)) for w in SAID}
#: What can stand after the word in one of them: a blank, a quote, its plural.
_AFTER = frozenset(" \t\"'`s:")
_QUOTED = {
    q: re.compile(rf"{q}[ \u00a0]?([^{q}{end}\n]{{1,256}}+)[{end}](?![\w=:])")
    for q, end in _QUOTES.items()
}
#: A value of a sentence, bare, and the end of the clause it stands in.
_BARE_SHORT = re.compile(r"[^\s\"'`,;“”«»()<>]{6,64}+(?=[\s,;)]|$)")
_CLAUSE_END = re.compile(
    r"[.!?:]?+[ \t\r]*+$|[.!?:]?(?:[,;)]|[ \t]++(?:[-–—(|]|and |but ))|[.!?:][ \t]"
)
_BARE = re.compile(r"[\w+/=.~%\-]{20,512}+(?=[,;:!?)]?(?:\s|$)|[\"'])")
#: What a rotation calls a secret by, when it shows the secret itself.
_ROTATED = re.compile(r"(?<!\w)(?:old|new)[ \t]\Z")
#: The word before a `key`, and those that let it be a secret's.
_BEFORE = re.compile(r"(?<![a-z])([a-z]++)[ \t_\-]\Z")
_THE = frozenset("the your my our this new old".split())
_THEN = re.compile(r"[ \t]++to[ \t]++")

_COOKIE = re.compile(r"cookies?+[\"']?+[ \t]*+[:=][ \t]*+\[?+[\"']?+")
_COOKIE_FLAG = re.compile(r"(?<=[ \t])(?:-[a-z]{0,6}b|--cookie)[ \t=]*+[\"']?+")
_CRUMB = re.compile(
    r"[ \t]*+(?:([^\s=;,\"']++)=\"?+([^\s;,\"']*+)\"?+|[^\s=;,\"']++)[;,]?+"
)
_ATTRIBUTES = frozenset("path expires domain samesite max-age version".split())

_LAST = r"(?=[ \t\r]*+(?:$|#))"  # the line's last word: no sentence goes on
#: What a device writes after a user's password.
_USER_LAST = (
    r"(?=[ \t\r]*+$|[ \t]++(?:role|encrypted|nt-encrypted|pbkdf2|privilege|level)\b)"
)
_N = r"(?:[05789][ \t]++)?+"  # how a device says the value is kept
DIRECTIVES: dict[str, str] = {
    "redis": r"(?:requirepass|masterauth|rootpw(?:[ \t]++--(?:iscrypted|plaintext))?+)[ \t]++(?P<v>[^\s\-]\S*+)"
    rf"{_LAST}",
    "redis acl": r"(?:acl[ \t]++setuser|user)[ \t]++\S++(?:[ \t]++[^\s>]++)*+[ \t]++>(?P<v>\S++)"
    r"(?=[ \t\r]*+$|[ \t]++(?:[~+\-&%<>#@(]|on\b|off\b|no|all|reset))",
    "device user": (
        r"username[ \t]++\S++(?:[ \t]++privilege[ \t]++\d++)?+[ \t]++(?:password|secret)"
        rf"[ \t]++{_N}(?P<v>\S++){_USER_LAST}"
    ),
    "device enable": (
        rf"enable[ \t]++(?:password|secret)[ \t]++{_N}(?P<v>\S++){_LAST}"
    ),
    # A peer is an address, or a group: its name holds a digit, a sign or a
    # capital, or a digit stands before the value (`neighbor discovery password
    # protected` is a sentence).
    "device neighbor": (
        r"neighbor[ \t]++(?:(?=\S*(?:[0-9.:_\-]|(?-i:[A-Z])))\S++[ \t]++password[ \t]++"
        rf"{_N}|\S++[ \t]++password[ \t]++[05789][ \t]++)(?P<v>\S++){_LAST}"
    ),
    "device server": rf"(?:tacacs|radius)-server[ \t]++key[ \t]++{_N}(?P<v>\S++){_LAST}",
    "snmp": r"snmp-server[ \t]++community[ \t]++(?P<v>\S++)",
    "netrc": r"(?:machine[ \t]++\S++|default)[ \t]++login[ \t]++\S++[ \t]++password[ \t]++(?P<v>\S++)",
    "pgpass": r"[\w.\-*]++:(?:5432|\*):[\w.\-*]++:[\w.\-*]++:(?P<v>(?:[^\s:\\]|\\.)++)[ \t\r]*+$",
}
_DIRECTIVE = re.compile(
    "|".join(re.sub(r"\(\?P<v>", "(", d) for d in DIRECTIVES.values()), re.IGNORECASE
)
_NAMES = tuple(DIRECTIVES)
_ACL_MORE = re.compile(r"(?<=[ \t])>(\S++)")
_GAP = re.compile(r"[ \t]++")
_LEAD = re.compile(r"[ \t]*+")
#: What a line is only under the ones above it (``under``): a netrc's
#: `password X` under its `machine` or `login`, and a row of a table a client
#: prints, its cells set apart by `|` or by blanks, under a rule line.
_NETRC_LINE = re.compile(r"password[ \t]++(\S++)[ \t\r]*+$")
_NETRC_HOST = re.compile(r"[ \t]*+(?:machine|default)(?!\S)")
_NETRC_LOGIN = re.compile(r"[ \t]*+login[ \t]++\S++[ \t\r]*+$")
_BAR_ROW = re.compile(
    r"\|?+[ \t]*+([\w.\-]++)[ \t]*+\|[ \t]*+([^\s|]++)[ \t\r]*+(?:\||$)"
)
_GAP_ROW = re.compile(r"([\w.\-]++)[ \t]{2,}+([^\s|]++)(?=[ \t\r]*+$|[ \t]{2})")
#: A table's rule line, and a header above it whose second column holds values:
#: under another the row is a record (`db-password  rg-1  westeurope`).
_RULE = re.compile(
    r"[ \t]*+(?:\+?+-{2,}+(?:\+-{2,}+)++\+?+|-{2,}+(?:[ \t]++-{2,}+)++)[ \t\r]*+$"
)
_HEADER = re.compile(
    r"[ \t|]*+[^\s|]++(?: [^\s|]++)*+(?:[ \t]*+\|[ \t]*+|[ \t]{2,}+)"
    r"(?:values?|setting|data|secret|password|token)(?=[ \t\r]*+(?:\||$)|[ \t]{2})",
    re.IGNORECASE,
)
#: What every rule line holds, two runs of dashes: where the first stands is
#: asked once. (A run is tried from its first dash only.)
_RULED = re.compile(r"--(?<!-{3})-*+(?:\+-|[ \t]++--)")
#: A cell that is a count, a time or a switch (`token_num_uses  0`), and no
#: secret.
_SETTING = re.compile(r"[0-9]{1,5}+[a-z]?+|on|off|yes|no", re.IGNORECASE)
_ENV = re.compile(r"ENV[ \t]++(\w++)[ \t]++(?=[^\s=])")
_PIPED = re.compile(
    r"(?:echo|printf)(?:[ \t]++-[neE]++|[ \t]++[\"']%s(?:\\n)?[\"'])*+[ \t]++"
    r"(?:\"([^\"\n]{4,}+)\"|'([^'\n]{4,}+)'|([^\s\"'|]{4,}+))[ \t]*+\|[^|;&\n]*?--password-stdin"
)
_SETTER = re.compile(
    r"(?<![A-Za-z])set_?([A-Za-z_]{2,60}+)\([ \t]*+(?:\"([^\"\n]++)\"|'([^'\n]++)')[ \t]*+\)",
)
_KEYSTORE = re.compile(
    r"(?<!\S)-(?:src|dest)?(?:storepass|keypass)[ \t]++"
    r"(?:\"([^\"\n]++)\"|'([^'\n]++)'|([^\s\"']++))"
)


#: The trigger each word of ``SAID`` holds.
_STEMS = {w: "pass" if "pass" in w else w for w in SAID}
_STEMS |= {"pw": "pw", "pwd": "pw", "contraseña": "contrase"}


class Standing:
    """Which forms can stand on a line of a text (``low``: lower-cased), by the
    words none stands without: asked once a text, so a line is searched only
    for those. ``here``: the literal triggers in it, when they are known; most
    forms hold one, and without it are not looked for."""

    __slots__ = ("said", "words", "opens", "netrc", "ruled", "any")

    def __init__(self, low: str, here: Optional[Collection[str]] = None) -> None:
        has = low.__contains__ if here is None else here.__contains__
        passes, secret, key = has("pass"), has("secret"), has("key")
        blank = low.replace("\t", " ") if "\t" in low else low
        self.said: list[str] = []
        self.opens = has(":5432:") or has(":*:")
        #: What only the lines above one say (``Above``): a netrc's host, and a
        #: table's rule line, where the first of them stands (-1: none does).
        self.netrc = (
            passes and "password " in blank and ("machine" in low or "default" in low)
        )
        self.ruled = -1
        if "--" in low and ("|" in low or "  " in blank):
            rule = _RULED.search(low)
            self.ruled = -1 if rule is None else rule.start()
        if " " in blank:  # else one word: a pair's, or a call
            # Its expression, tried over the whole text: none crosses a line.
            for word in SAID:
                stem = _STEMS[word]
                if has(stem) and _SAID[word].search(low):
                    self.said.append(word)
            #: A directive (``DIRECTIVES``), or `ENV`: its first word, and a blank.
            self.opens = (
                self.opens
                or "env " in blank
                or ">" in low
                and "user " in blank  # and `setuser `
                or (passes or secret)
                and ("username " in blank or "enable " in blank)
                or passes
                and (
                    "login " in blank or "neighbor " in blank or "requirepass " in blank
                )
                or key
                and "-server " in blank
                or has("auth")
                and "masterauth " in blank
                or has("pw")
                and "rootpw " in blank
                or "snmp-server " in blank
            )
        #: The rest, each searched for on the line by a word of its own.
        self.words = (
            has("cookie")
            or has("curl")
            or "(" in low
            and "set" in low
            or passes
            and ("--password-stdin" in low or "storepass" in low or "keypass" in low)
        )
        self.any = self.opens or self.words or bool(self.said)


def read(text: str, low: str, lo: int, b: int, may: Standing) -> list[Found]:
    """The secrets on the line whose text is ``[lo, b)``; ``low`` is the text
    lower-cased, ``may`` the forms that can stand in it."""
    out: list[Found] = []
    for word in may.said:
        at = low.find(word, lo, b)
        while at >= 0:
            if low[at + len(word) : at + len(word) + 1] in _AFTER:
                out.extend(said(text, low, word, lo, at, b))
                break
            at = low.find(word, at + 1, b)  # `token=x`, `key_id`: no sentence's
    if may.words:
        out.extend(_worded(text, low, lo, b))
    if may.opens:
        lo = _LEAD.match(text, lo, b).end()  # type: ignore[union-attr]
        m = _DIRECTIVE.match(text, lo, b)
        if m is not None:
            out.extend(directives(text, m, b))
        elif (m := _ENV.match(text, lo, b)) is not None:
            info = key_info(m.group(1))
            if info is not None:
                out.append((m.end(), b, info.type))
    return out


def _worded(text: str, low: str, lo: int, b: int) -> Iterator[Found]:
    """The forms each found by a word of its own."""
    if low.find("cookie", lo, b) >= 0:
        yield from cookies(text, low, lo, b, _COOKIE)
    if low.find("curl", lo, b) >= 0:
        yield from cookies(text, low, lo, b, _COOKIE_FLAG)
    if low.find("set", lo, b) >= 0 and low.find("(", lo, b) >= 0:
        yield from setters(text, lo, b)
    if low.find("--password-stdin", lo, b) >= 0:
        m = _PIPED.search(text, lo, b)
        if m is not None:
            yield *m.span(m.lastindex or 0), "PASSWORD"
    if low.find("storepass", lo, b) >= 0 or low.find("keypass", lo, b) >= 0:
        for m in clock.each(_KEYSTORE.finditer(text, lo, b)):
            yield *m.span(m.lastindex or 0), "PASSWORD"


def directive(text: str) -> bool:
    """Whether ``text`` starts as a directive (`requirepass X`)."""
    return _DIRECTIVE.match(text.lstrip(" \t")) is not None


def directives(text: str, m: "re.Match[str]", b: int) -> Iterator[Found]:
    """What the directive ``m`` holds, and one that follows it on its line."""
    while True:
        clock.check()
        name, end = _NAMES[(m.lastindex or 1) - 1], m.end(m.lastindex or 0)
        if name == "pgpass":  # the whole line, no log's own words before it
            start = text.rfind("\n", 0, m.start()) + 1
            if text[start : m.start()].strip(" \t"):
                return
        yield *m.span(m.lastindex or 0), "PASSWORD"
        if name == "redis acl":  # each `>X` is one more
            for more in _ACL_MORE.finditer(text, end, b):
                yield *more.span(1), "PASSWORD"
            return
        after = _GAP.match(text, end, b)
        if name != "netrc" or after is None:
            return
        again = _DIRECTIVE.match(text, after.end(), b)
        if again is None:
            return
        m = again


class Above:
    """What the lines above say of one, asked in order down the text: a table's
    rule line is looked for once, however many rows it has."""

    def __init__(self, text: str) -> None:
        self.text = text
        #: By how a table's cells are set apart: the row last asked about, and
        #: whether it stands under a rule line. The next goes up no further.
        self.rows = {"| ": (-1, False), "  ": (-1, False)}

    def read(self, start: int, b: int, may: Standing) -> Optional[list[Found]]:
        """What the line ``[start, b)`` holds; None when it is of none of these
        forms. ``may``: which of them can stand in the text."""
        text, lo = self.text, start
        lo = _LEAD.match(text, lo, b).end()  # type: ignore[union-attr]
        if may.netrc:
            m = _NETRC_LINE.match(text, lo, b)
            if m is not None and self._in_netrc(start):
                return [(*m.span(1), "PASSWORD")]
        if not 0 <= may.ruled < start:
            return None  # under no rule line
        bar = _BAR_ROW.match(text, lo, b)
        m = bar or _GAP_ROW.match(text, lo, b)
        if m is None or (info := key_info(m.group(1))) is None:
            return None
        if _SETTING.fullmatch(m.group(2)) or not self._ruled(
            start, "| " if bar else "  "
        ):
            return []
        return [(*m.span(2), info.type)]

    def _in_netrc(self, start: int) -> bool:
        """Whether the line above ``start`` is a netrc's machine, or its login
        under one."""
        text = self.text
        for _ in range(2):
            if not start:
                return False
            above = text.rfind("\n", 0, start - 1) + 1
            if _NETRC_HOST.match(text, above, start - 1) is not None:
                return True
            if _NETRC_LOGIN.match(text, above, start - 1) is None:
                return False
            start = above
        return False

    def _ruled(self, start: int, cells: str) -> bool:
        text, at = self.text, start
        row, ruled = self.rows[cells]
        while at != row:
            clock.check()
            above = text.rfind("\n", 0, at - 1) + 1 if at else 0
            if at and _RULE.match(text, above, at - 1) is not None:
                head = text.rfind("\n", 0, max(above - 1, 0)) + 1
                ruled = _HEADER.match(text, head, max(above - 1, 0)) is not None
                break
            ruled = False
            if not at or text.find(cells, above, at - 1) < 0:
                break
            at = above
        else:
            ruled = self.rows[cells][1]
        self.rows[cells] = start, ruled
        return ruled


def setters(text: str, a: int, b: int) -> Iterator[Found]:
    """What a setter named for a secret is given (`cf.setPassword("X")`)."""
    for m in clock.each(_SETTER.finditer(text, a, b)):
        info = key_info(m.group(1))
        if info is not None:
            yield *m.span(m.lastindex or 0), info.type


def said(text: str, low: str, word: str, a: int, at: int, b: int) -> Iterator[Found]:
    """What a sentence says the secret it calls ``word`` is; the first stands at
    ``at``, on the line ``[a, b)``."""
    kind = SAID[word]
    for m in clock.each(_SAID[word].finditer(low, at, b)):
        links = m.group("links")
        if word == "key" and not _names_a_key(low, a, m.start()):
            continue
        if links.split()[:1] == ["to"] and not m.group("did"):
            continue  # `password to "production"`: where, not what
        told = (
            bool(links)
            or _ROTATED.match(low, max(a, m.start() - 4), m.start()) is not None
        )
        got = _said(text, m.end(), b, kind, told)
        if got is None:
            continue
        yield *got, kind
        if links.endswith("from"):
            after = got[1] + (text[got[1] : got[1] + 1] in ('"', "'", "`"))
            then = _THEN.match(text, after, b)
            if then is not None:
                got = _said(text, then.end(), b, kind, True)
                if got is not None:
                    yield *got, kind


def _names_a_key(low: str, a: int, at: int) -> bool:
    before = _BEFORE.search(low, max(a, at - 20), at)
    if before is None:
        return False
    word = before.group(1)
    return word in _THE or key_info(word + "_key") is not None


#: What a sentence quotes as a token or a key, and not as a sign or a line of
#: code (`Unexpected token '<'`).
_ONE = re.compile(r"[^\s=()<>{}]{6,}+")


def _said(
    text: str, at: int, b: int, kind: str, linked: bool
) -> Optional[tuple[int, int]]:
    """What stands quoted or bare at ``at``. ``linked``: a word says it is the
    secret (`is`, `was`, `to`); with none, `key "X"` most often names a key."""
    quoted = _QUOTED.get(text[at : at + 1])
    if quoted is not None:
        m = quoted.match(text, at, b)
        if m is None:
            return None
        got = m.group(1)
        if values.STANDS.fullmatch(got) is not None:
            return None
        if kind == "PASSWORD":
            if not linked and values.is_name(got):
                return None
        elif kind == "SECRET" and not linked:
            if not values.opaque(got):
                return None
        elif values.is_name(got) or not _ONE.fullmatch(got):
            return None
        return m.span(1)
    m = _BARE.match(text, at, b)
    if m is not None:
        x, y = m.span()
        while y > x and text[y - 1] == ".":
            y -= 1
        if values.opaque(text[x:y]) and not values.STANDS.fullmatch(text, x, y):
            return x, y
    if kind != "PASSWORD" or (m := _BARE_SHORT.match(text, at, b)) is None:
        return None
    x, y = m.span()
    while text[y - 1] in ".:?" or text[y - 1] == "!" and not linked:
        y -= 1
    if not linked and _CLAUSE_END.match(text, y, b) is None:
        return None
    return (x, y) if values.composed(text[x:y]) else None


def cookies(
    text: str, low: str, a: int, b: int, opens: "re.Pattern[str]"
) -> Iterator[Found]:
    while (m := opens.search(low, a, b)) is not None:
        found, a = crumbs(text, m.end(), b)
        yield from found


def crumbs(text: str, a: int, b: int) -> tuple[list[Found], int]:
    """A cookie's pairs from ``a`` on: those that are secrets, and the end."""
    out: list[Found] = []
    while (crumb := _CRUMB.match(text, a, b)) is not None:
        clock.check()
        a = crumb.end()
        name = crumb.group(1)
        if name is None or name.lower() in _ATTRIBUTES:
            continue
        if values.opaque(crumb.group(2)) or values.UUID.fullmatch(crumb.group(2)):
            out.append((*crumb.span(2), "TOKEN"))
    return out, a
