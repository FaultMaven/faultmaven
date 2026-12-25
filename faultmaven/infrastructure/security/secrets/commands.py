"""The command-line reader (plan 7 §3 AV): the secrets a command is given as
words, which no ``key<sep>value`` pair names (``mysql -pX``, ``--password X``,
``curl -u user:X``, ``vault login X``).

One table (``CLIENTS``), one judge (``Judge``) and two callers that hand it
words: ``Shell`` lexes a line, ``Lines._lists`` and ``structure._Walker`` give
it the elements of a list (``["mysql", "-pX"]``).

- A client is a word's basename, lower case (any case with ``.exe``), quoted
  or not, or the value of a ``NAME=``, whatever sign is glued before it
  (`f"mysql`, `$(mysql`, `~#mysql`); never a word it is only a part of
  (``root@mysql``, ``--name=mysql``, ``mysql-client``, ``image:mysql``). It is
  read wherever it stands, prose included, and its flags until the command
  ends or another client follows.
- Fail closed (R12): `the mysql -purge option` is read. Only a command whose
  own arguments they are keeps the words after it from being a client's:
  ``ls``, ``cp``, ``nmap``, ``kubectl`` (up to ``--`` or an ``exec`` target), ``ssh`` (its host),
  and ``docker run``/``create``, whose ``-p`` with a port is a port.
- A value is one word, judged by ``values.exempt`` as a keyed value is (R4);
  one that starts with a written mark is that mark (R13), but what is glued
  after an address or a token this pass found is the value's. The file of a
  ``<`` or ``>`` is none.
- A pair's value is one word, not the rest of the line, on a command line
  (R12): after a flag that is not the line's first word (``x --password=v``),
  a ``$`` or ``%`` prompt, a client, an owner or a path.

Words (``Shell``): one forward scan of a logical line (a line, and the next
while it ends in a ``\\``), one word at a time, in step with the line reader's
pairs: a word a pair's key stands in is judged before the pair is read, and
the words after a pair's value start where it ends, so a byte is the first
value's that holds it. A mark, a value read before and a region's bytes are
each one word character, as the mark written over them is on the next pass.

- A word ends at a blank; a command at ``;``, ``|``, ``&``, the end of its
  string or of its ``$(…)``. One glued inside a value's word (`-pTr0ub4dor&3`,
  as `ps` and a log show a quoted one) may be the value's own: the word is
  hidden to its blank, and a client named after it is one too (``_glue``).
- A quote opens a string where no letter or digit stands before it, and one
  before what may follow a value closes it; in a flag (`-pa'b c'd`) quotes
  pair as a shell pairs them. A quote nothing closes is a character.
- A string that holds a blank, and a ``$(…)`` or back-quoted run, is a command
  line of its own, read when the word is no value. Each is entered once.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Collection, Iterable, Iterator, Optional

from faultmaven.infrastructure.security.secrets import clock, keys, values
from faultmaven.infrastructure.security.secrets.keys import key_info

if TYPE_CHECKING:
    from faultmaven.infrastructure.security.secrets.lines import Lines

#: How a flag gives its secret: glued to it only (``-pX``; ``-p X`` asks),
#: glued or in the next word, or in a part of that word.
GLUED, SPACED, USER_PASS, USER_PERCENT = "glued", "spaced", "user:pass", "user%pass"
#: The next word, after a flag of any command's: none a sentence goes on with.
SAID = "said"
_CURL = {
    "-u": USER_PASS,
    "--user": USER_PASS,
    "-U": USER_PASS,
    "--proxy-user": USER_PASS,
}
#: Each client's flags. A flag is case-sensitive; a long one takes ``=X`` too.
CLIENTS: dict[str, dict[str, str]] = {
    "redis-cli": {"-a": SPACED},
    "sshpass": {"-p": SPACED},
    **dict.fromkeys(
        ("ldapsearch", "ldapadd", "ldapmodify", "ldapdelete", "ldappasswd")
        + ("ldapwhoami",),
        {"-w": SPACED},
    ),
    **dict.fromkeys(
        ("mongo", "mongosh", "mongodump", "mongorestore", "mongoexport")
        + ("mongoimport",),
        {"-p": SPACED},
    ),
    "curl": _CURL,
    "smbclient": {"-U": USER_PERCENT},
    "rpcclient": {"-U": USER_PERCENT},
    "rabbitmqctl": {},
    "htpasswd": {},
    "vault": {},
}
_MYSQL = re.compile(
    r"mysql(?:dump|admin|import|check|show|slap|pump|binlog|sh|_upgrade)?"
    r"|mariadb(?:-(?:dump|admin|import|check|show|slap|binlog|upgrade))?"
)
_MYSQL_FLAGS = {"-p": GLUED}
#: The clients whose ``login`` takes ``-p X``.
_REGISTRIES = frozenset(("docker", "podman", "helm", "oras"))
_LOGIN_FLAGS = {"-p": SPACED}
#: The clients whose words, not flags alone, say which is the secret.
_ORDERED = _REGISTRIES | {"redis-cli", "rabbitmqctl", "htpasswd", "vault"}
#: A subcommand, by client, and which word after it is the secret.
_POSITIONAL = {
    ("rabbitmqctl", "add_user"): 2,
    ("rabbitmqctl", "change_password"): 2,
    ("rabbitmqctl", "authenticate_user"): 2,
    ("vault", "login"): 1,
}
#: The commands whose own arguments a client's name and flags are.
_OWNERS = frozenset(("ls", "cp", "nmap", "kubectl", "ssh"))
#: The first words that make a line a command line (``Shell.stop``), besides
#: the clients and the owners. After those of ``_BEFORE`` a command starts.
_BEFORE = frozenset(("sudo", "env", "exec", "nohup", "time"))
_KNOWN = _BEFORE | _OWNERS | _REGISTRIES | {"export", "psql"}
#: The words that name a client in a text: what the engine's record walk and
#: the readers' gates look for (``sshpass``, ``htpasswd`` and ``AUTH`` hold a
#: word of the key rule's; ``vault`` gives a secret after its ``login`` only).
TRIGGERS = (
    "mysql",
    "mariadb",
    "redis-cli",
    "ldap",
    "mongo",
    "curl",
    "smbclient",
    "rpcclient",
    "rabbitmqctl",
    "login",
    "stats auth",
)
_NAMED = TRIGGERS + ("htpasswd", "sshpass")
_NAMES = "|".join([_MYSQL.pattern, "stats auth", *map(re.escape, CLIENTS)])
#: Past a key block's last line, a mark on the next pass: a word starts there.
_PAST_BLOCK = "(?<=-----)"
#: Past a line break a log or a JSON string writes as text (`\\nmysql -pX`).
_PAST_BREAK = r"(?<=\\[nrt])"
#: A client's name as a whole word, in a lower-cased line.
_CLIENT = re.compile(
    rf"(?:(?<![A-Za-z_.\-])|{_PAST_BLOCK}|{_PAST_BREAK})(?!vault)(?:{_NAMES})(?:\.exe)?(?![\w./:@\-])"
)
#: The same with what follows not asked: a mark may stand there (``spots``).
_CLIENT_START = re.compile(
    rf"(?:(?<![A-Za-z_.\-])|{_PAST_BLOCK}|{_PAST_BREAK})(?:{_NAMES})"
)
_BRACED = re.compile(rf"\{{(?:{_NAMES})(?:\.exe)?[ \t]")
#: What a client's line holds when it gives a secret, by how its name starts
#: (lower-cased): its own flag, alone or in a cluster, or a subcommand.
_GIVES = tuple(
    (name, re.compile(given))
    for name, given in (
        ("mysql", "-p"),
        ("mariadb", "-p"),
        ("mongo", "-p"),
        ("sshpass", "-p"),
        ("ldap", "-w"),
        ("redis-cli", "-a|auth"),
        ("curl", "-[a-z0-9]*u"),
        ("smbclient", "-u"),
        ("rpcclient", "-u"),
        ("htpasswd", r"-\S*[bn]"),
        ("rabbitmqctl", "_user|_password"),
        ("stats auth", ""),
    )
)
#: `login` as a word: what `vault` and the registries give one by.
_LOGIN = re.compile(r"(?<![\w./\-])login(?![\w./:\-])")
_REGISTRY = re.compile(rf"(?<![\w.\-])(?:{'|'.join(sorted(_REGISTRIES))})(?![\w.\-])")
#: A `vault` whose next word is its `login`, or an option, a variable or
#: `NAME=value`: its `login` may come after those.
_VAULT_LOGIN = re.compile(
    r"(?<![\w.\-])vault(?:\.exe)?(?![\w.\-])"
    r"[^\w\-=$]*+(?:login(?![\w./:\-])|[\-=$]|\w++=)"
)
#: vault's options before a subcommand that take the next word.
_VAULT_TAKES = re.compile(
    r"--?(?:address|agent-address|namespace|ns|ca-cert|ca-path|client-cert"
    r"|client-key|tls-server-name|header|mfa)"
)
#: What a log says of a `vault login`: no token.
_LOGIN_SAID = re.compile(
    r"(?:failed|failure|failures|failing|fails|succeeded|success|successful|attempts?"
    r"|denied|error|errors|timeout|timed|refused|rejected|request|requests|command"
    r"|method|page|flow|prompt|again|at|by|as|the|after|before|during"
    r"|for|from|on|in|is|was|has|and|or|to|with|via)[.,:;!?)]*+",
    re.IGNORECASE,
)
_VAULT = re.compile(r"(?<![\w.\-])vault(?:\.exe)?(?![\w.\-])")
#: A quoted `auth`, a word of its own: what a client's line may give one after.
_QUOTED_AUTH = re.compile(r"""(["'])auth\1(?=[ \t,\\]|$)""")
_AUTH = re.compile(rf"(?:(?<![\w.\-])|{_PAST_BLOCK})AUTH(?=[\"']?[ \t,\\])")
#: What matters to a judge at rest (``Judge.resting``) or to the lexer: a word
#: with none of it is passed (``Shell._pass``). A name is one where
#: ``client_name`` can read it: a whole word, or a path's last part.
_MATTERS = re.compile(
    r"[\"'`\\$;|&<>(){\r\n]|--|(?<![^\s\"'`(])-"
    rf"|(?<![\w.\-])(?:auth|{_NAMES}|"
    + "|".join(
        sorted({"run", "create", "exec", *_REGISTRIES, *(w for _, w in _POSITIONAL)})
    )
    + r")(?:\.exe)?(?![^\s\"'`\\$;|&<>(){])"
)
#: An `auth` in lower case that may count: quoted, or typed at a prompt.
_LOWER_AUTH = re.compile(r"(?<=[\"'> \t])auth(?=[\"' \t])")
#: The same typed at redis-cli's prompt, in any case.
_TYPED_AUTH = re.compile(r"(?::\d{1,5}|\bredis)(?:\[\d++\])?>[ \t]*+auth[ \t]")
#: A flag the key rule may read, and what must follow it to give a word.
_FLAG_WORD = re.compile(r"-(?:(?<![\w\-]-)-?|-(?<=\w--))[A-Za-z][\w\-]*+")
_FLAG_ENDS = re.compile(r"[\"']?(?:[ \t\r\n,\\]|$)")
#: A word after a flag that a sentence about the flag goes on with (`the
#: --password flag is deprecated`, `--token expired`): no value.
_SAID = frozenset(
    "flag option argument parameter value expired required missing "
    "is was are has and or to in on for from with via not if when".split()
)
#: A letter and a digit: no user's name, nor a sentence's word.
_MIXED = re.compile(r"[A-Za-z][^\s\d]*+\d|\d[^\sA-Za-z]*+[A-Za-z]")
#: What may make the line a command line. The signs each starts with are asked
#: first: a blank is none, and a line may be a run of them.
_FIRST = re.compile(
    rf"(?=[\w./~$%])(?:(?<![\w.\-])(?:{'|'.join(sorted(_KNOWN))}|{_NAMES})(?:\.exe)?"
    r"(?![\w./:@\-])"
    r"|(?<![^\s;&|(\"'`=])(?:\.{1,2}|~)?/[\w.]"
    r"|[$%][ \t])",
)
#: A flag naming no secret though its words do: it asks for one, or turns one
#: off (``ask-``, ``no-``), or says where one is read from.
_NO_VALUE = re.compile(r"(?:ask|no|skip)-|.*-(?:stdin|prompt|process)$", re.IGNORECASE)
_CLUSTER_U = re.compile("-[A-Za-z0-9]+u")
_FLAG_NAME = re.compile(r"-{1,2}[A-Za-z][\w\-]*+")
_PORTS = re.compile(r"(?:\[[\da-f:]*\]:)?[\d.:\-]*\d(?:/(?:tcp|udp|sctp))?")
#: ssh's options that take a word.
_SSH_TAKES = re.compile(r"-[A-Za-z]*[bcDEeFIiJLlmOopQRSWw]")
#: What may stand before a line's command: a prompt, a cron field, a list
#: item's dash, a trace's `+`, a Dockerfile's word.
_LEADING = re.compile(
    r"[$#%>+@\-]++|(?:[^\s]*+(?<=[$#%>])|\[[^\s]*@[^\s]*+)|[\d*][\d*,/\-]*+|@[a-z]+"
    r"|RUN|CMD|ENTRYPOINT"
)
#: A shell's prompt: what follows is typed into it, whatever its first word. Not
#: a `#`, which may comment out a `.env` line.
_SHELL_PROMPT = re.compile(r"[$%]|(?=[^\s=]*[@~])[^\s=]++(?<=[$%])")
#: redis-cli's prompt, up to its `>`: what follows is typed into it.
_REDIS_PROMPT = re.compile(r"(?:[^\s>]*:\d{1,5}|redis)(?:\[\d++\])?")
#: A path that starts a line is a command, unless it names a place in a text
#: (`/etc/x:12:`, `/etc/x:`).
_PATH = re.compile(r"(?:\.{1,2}|~)?/(?:(?!:\d+:)[^\s:]|:(?!$))++")
_ASSIGN = re.compile(r"[^\s\"'=\-][^\s\"'=]*+=")
_SIGNED = re.compile(r"([A-Za-z_][\w.\-]*+)=|([\w.\-]*+):$")
#: A word that is no password in `redis AUTH failed`: letters of one case.
_WORDLIKE = re.compile(r"[A-Za-z]?[a-z]*+[.,:;)]*+|[A-Z]++[.,:;)]*+")
#: A mark, in a word's content.
MARK = "\0"
_HAS_WORD = re.compile(r"\w")
_MARKED = re.compile(r"\0|[^\0]++")


def names_in(low: str, here: Optional[Collection[str]] = None) -> tuple[str, ...]:
    """The words that name a client in the lower-cased text (``here``: every
    one of the engine's trigger words in it, when they were looked for)."""
    if here is None:
        return tuple(w for w in _NAMED if w in low)
    return tuple(w for w in TRIGGERS if w in here) + tuple(
        w for w in _NAMED[len(TRIGGERS) :] if w in low
    )


def spots(text: str, low: str, names: tuple[str, ...]) -> list[int]:
    """Where a client's word, an ``auth`` or a flag that names a secret
    starts, in order: a line holding none is not ``commanded``, whatever marks
    stand in it."""
    whole = [(0, len(text))]
    # Each from its literal: an expression that opens on a lookbehind is tried
    # at every character.
    asked = [(_CLIENT_START, w, low) for w in names]
    asked += [(_LOGIN, "login", low), (_AUTH, "AUTH", text), (_LOWER_AUTH, "auth", low)]
    found = [m.start() for r, w, s in asked for m in _each(r, w, s, whole)]
    if "-" in text:
        flags = _FLAG_WORD.finditer(text)
        found += [m.start() for m in flags if flag_info(m.group()) is not None]
    return sorted(found)


def commanded(
    text: str, low: str, runs: list[tuple[int, int]], names: tuple[str, ...]
) -> bool:
    """Whether a line, read in ``runs`` around its marks, names a client and
    holds what that one is given a secret by, or a flag that names a secret
    (``low``: the text lower-cased, ``names``: the clients' words in it)."""
    for a, b in runs:
        if flagged(text, a, b) or _asks(text, low, a, b):
            return True
    return bool(names) and _given(low, runs, names)


def _given(low: str, runs: list[tuple[int, int]], names: tuple[str, ...]) -> bool:
    # Every client's name starts with one of those words.
    named = {m.group() for w in names for m in _each(_CLIENT, w, low, runs)}
    for start, given in _GIVES if named else ():
        if any(name.startswith(start) for name in named):
            if any(given.search(low, a, b) is not None for a, b in runs):
                return True
    if named and any(_QUOTED_AUTH.search(low, a, b) for a, b in runs):
        return True
    if "login" not in names:
        return False
    # A registry's takes `-p X`, vault's the word after it.
    found = [
        m.start()
        for a, b in runs
        if low.find("login", a, b) >= 0 and (m := _LOGIN.search(low, a, b))
    ]
    if not found:
        return False
    if any(low.find("-p", a, b) >= 0 for a, b in runs):
        if any(_REGISTRY.search(low, a, b) for a, b in runs):
            return True
    # A mark may stand between the two, or on a record joined to this one a
    # shape not found yet.
    a, b = runs[0]
    whole = len(runs) == 1 and low.find("\n", a, b) < 0
    vault = _VAULT_LOGIN if whole else _VAULT
    return vault.search(low, runs[0][0], runs[-1][1]) is not None


def _each(
    regex: re.Pattern[str], word: str, text: str, runs: list[tuple[int, int]]
) -> Iterator[re.Match[str]]:
    """The matches of ``regex``, which starts with ``word``, in ``runs``."""
    for a, b in runs:
        at = text.find(word, a, b)
        while at >= 0:
            m = regex.match(text, at, b)
            if m is not None:
                yield m
            at = text.find(word, at + 1, b)


def _asks(text: str, low: str, a: int, b: int) -> bool:
    """Whether an ``AUTH`` stands where a secret follows it."""
    if low.find("auth", a, b) < 0:
        return False
    if low.find(">", a, b) >= 0 and _TYPED_AUTH.search(low, a, b) is not None:
        return True
    if low.find('"auth" "', a, b) >= 0:
        return True
    return any(True for _ in _each(_AUTH, "AUTH", text, [(a, b)]))


def flagged(text: str, a: int, b: int) -> bool:
    """Whether the line holds a flag that names a secret and ends a word."""
    if text.find("-", a, b) < 0:
        return False
    # The run is taken whole, then what follows it is asked: a flag glued in it
    # (`--a--a…#`) ends where it does.
    return any(
        _FLAG_ENDS.match(text, m.end(), b) is not None
        and flag_info(m.group()) is not None
        for m in clock.each(_FLAG_WORD.finditer(text, a, b))
    )


def flag_info(flag: str) -> Optional[keys.Key]:
    """What ``flag`` names when the word after it is a secret."""
    name = flag.lstrip("-")
    return None if _NO_VALUE.match(name) else key_info(name)


def may_lead(text: str, a: int, b: int) -> bool:
    """Whether the line may hold a command line's first word, and another
    after it: one plain word is a line no word of which bounds a value."""
    if _ONE_WORD.fullmatch(text, a, b) is not None:
        return False
    return _FIRST.search(text, a, b) is not None


class Word:
    """One word: its raw extent, and its content as pieces of the text in
    order, ``(start, end)``, or a mark (``end`` < 0: it ends at ``-end``)."""

    __slots__ = (
        "text",
        "start",
        "end",
        "pieces",
        "inner",
        "shaped",
        "strings",
        "units",
        "since",
        "seen",
        "stale",
        "quoted",
        "judged",
        "_lead",
        "_content",
        "_at",
    )

    def __init__(self, text: str, start: int) -> None:
        self.text = text
        self.start = self.end = start
        self.pieces: list[tuple[int, int]] = []
        #: The command lines in it: ``(start, end, in an escaped string)``.
        self.inner: list[tuple[int, int, bool]] = []
        #: Where the marks in it stand that are this pass's shapes yet.
        self.shaped: set[int] = set()
        #: Its quoted parts: where the opening quote, the content, the closing
        #: quote and what follows it start.
        self.strings: list[tuple[int, int, int, int]] = []
        #: Its `$(…)`, `$'…'` and `{…}`; how many of the reader's values were
        #: read when it was, and how many were asked of since (``_moved``).
        self.units: list[tuple[int, int]] = []
        self.since = self.seen = 0
        self.stale = len(text) + 1  # from where it is to be read again
        self.quoted = text[start : start + 1] in ('"', "'")
        self.judged = False  # no value, given the words before it
        self._lead: Optional[str] = None
        self._content: Optional[str] = None
        self._at: list[int] = []

    def add(self, a: int, b: int) -> None:
        if self.pieces and self.pieces[-1][1] == a:
            a = self.pieces.pop()[0]
        self.pieces.append((a, b))

    @property
    def lead(self) -> str:
        """The first piece that is no mark, less an unpaired quote: a name or
        a flag right after a mark is one, as at a word's start."""
        if self._lead is None:
            for a, b in self.pieces:
                if b >= 0:
                    self._lead = self.text[a:b].lstrip("\"'`")
                    return self._lead
            return ""  # nothing yet: it may still be read
        return self._lead

    @property
    def marked(self) -> bool:
        """It starts with a mark (or holds nothing)."""
        return not self.pieces or self.pieces[0][1] < 0

    def content(self) -> str:
        """The word as the command is given it, each mark one ``MARK``."""
        if self._content is None:
            parts: list[str] = []
            for a, b in self.pieces:
                parts.append(self.text[a:b] if b >= 0 else MARK)
                self._at.extend(range(a, b) if b >= 0 else (a,))
            self._content = "".join(parts)
        return self._content

    def raw(self, i: int, j: int) -> tuple[int, int]:
        """The text the characters ``[i, j)`` of the content stand in."""
        at = self._at
        if self.strings:
            a, b = at[i], at[j - 1] + 1
            # A value holding one of a string's quotes holds both.
            for opened, x, y, after in self.strings:
                if x <= a <= y < b:
                    a = opened
                elif a <= opened and x <= b <= y:
                    b = after
            return a, b
        # An element's places end with its own end: an escape is several
        # characters of the text.
        return at[i], at[j] if len(at) > len(self.content()) else at[j - 1] + 1


def argument(content: str, at: list[int]) -> Word:
    """A list element as a word: ``content``, the place of each character in
    the text, and of its end, in ``at``."""
    w = Word(content, 0)
    w.quoted = True  # no sentence's word
    for m in _MARKED.finditer(content):
        a, b = m.span()
        w.pieces.append((a, -b) if content[a] == MARK else (a, b))
    w._content, w._at = content, at
    if content.startswith(MARK):
        # An element is whole: what a mark opens (`10.0.0.5mysql`) names
        # nothing, as the text it stands for did not.
        w._lead = content
    return w


def arguments(
    text: str,
    elements: Iterable[tuple[str, list[int]]],
    runs: Callable[[int, int], list[tuple[int, int]]],
) -> list[tuple[int, int, str]]:
    """The secrets among a command's words given as a list's elements;
    ``runs`` cuts a value around the marks in it."""
    judge, out = Judge(), []
    for content, at in elements:
        clock.check()
        w = argument(content, at)
        got = judge.value(w)
        if got is not None:
            a, b = w.raw(got[0], got[1])
            out += [(x, y, got[2]) for x, y in runs(a, b) if text[x:y].strip()]
        judge.take(w, valued=got is not None)
    return out


#: A value found: the part of the word's content it is, and its type.
Value = tuple[int, int, str]


class Judge:
    """What the words of one command so far make of the next one."""

    __slots__ = (
        "first",
        "known",
        "client",
        "flags",
        "want",
        "count",
        "expects",
        "info",
        "closed",
        "target",
        "ports",
        "auth",
        "heard",
        "said",
        "typed",
        "skip",
        "fresh",
        "parens",
    )

    def __init__(self) -> None:
        self.parens = 0  # open `(` of the command's own
        self.reset()

    def reset(self) -> None:
        """A command ended."""
        self.first = True  # its first word is still to come
        self.known: Optional[bool] = None  # it makes a command line
        self.client = ""
        self.flags: dict[str, str] = {}
        self.want = self.count = 0  # the n-th word from here is the secret
        self.expects: Optional[tuple[str, str]] = None  # how, type
        self.info: Optional[keys.Key] = None  # what the flag before it names
        self.closed = False  # an owner's words
        self.target = ""  # the owner whose target word is still to come
        self.ports = False  # `docker run`
        self.auth: Optional[list[Word]] = None  # the words after `AUTH`
        self.heard = False  # a log's `redis AUTH` stands before the word
        self.said = ""  # the word before
        self.typed = False  # at redis-cli's prompt
        self.skip = False  # the next word is an option's
        self.fresh = False  # the word before is a client

    def resting(self) -> bool:
        """Whether a word that is no flag and no name changes nothing here but
        the word before (``said``). `htpasswd` counts its words from the
        first."""
        return not (self.first or self.fresh or self.skip or self.target) and (
            self.idle() and self.client != "htpasswd"
        )

    def idle(self) -> bool:
        """Whether no word is looked for: a line none of whose words matter
        (``_MATTERS``) gives nothing."""
        return not (
            self.expects is not None or self.auth is not None or self.heard or self.want
        )

    def alone(self) -> bool:
        """Whether a comment joined to the words so far starts a command of
        its own: they name no client, and wait for no word."""
        return not (self.client or self.skip) and (self.idle() or bool(self.auth))

    # -- values
    def value(self, w: Word) -> Optional[Value]:
        """The secret ``w`` holds, given the words before it."""
        if self.expects is not None:
            if not w.marked and w.lead.startswith("-"):
                return None
            how, kind = self.expects
            if _paired(w.content()):
                return None
            if how == SAID and not w.quoted:
                if w.content().rstrip(".,;:!?)") in _SAID:
                    return None
            return self._part(w, 0, how, kind)
        lead = w.lead
        if lead.startswith("-"):
            if not self.flags or not w.pieces or len(self._flag(lead)) == 0:
                return None
            flag = self._flag(lead)
            content = w.content()
            i = content.index(flag) + len(flag)
            if i >= len(content):
                return None
            if flag.startswith("--"):
                if content[i] != "=":
                    return None
                i += 1
            return self._part(w, i, self.flags[flag], "PASSWORD")
        if self.heard and not _WORDLIKE.fullmatch(w.content()):
            return self._part(w, 0, SPACED, "PASSWORD")
        if self.want and self._counts(w) and self.count + 1 == self.want:
            if self.client == "vault" and _LOGIN_SAID.fullmatch(w.content()):
                return None  # a log's `vault login failed`
            return self._part(w, 0, SPACED, "PASSWORD")
        return None

    def _flag(self, lead: str) -> str:
        """The client's flag ``lead`` starts with, else ""."""
        if lead.startswith("--"):
            m = _FLAG_NAME.match(lead)
            name = m.group() if m is not None else ""
            return name if name in self.flags else ""
        return lead[:2] if lead[:2] in self.flags else ""

    def _counts(self, w: Word) -> bool:
        """Whether a positional word is one of those counted."""
        if self.skip or w.lead.startswith("-"):
            return False
        if self.client == "vault":
            # Its options may be a variable's, or behind a mark; a `#` starts
            # the next line of a command commented out.
            options = not self.want and (w.marked or w.lead[:1] in ("$", "#"))
            return not (options or "=" in w.lead)
        return True

    def _part(self, w: Word, i: int, how: str, kind: str) -> Optional[Value]:
        content = w.content()
        j = len(content)
        if how in (USER_PASS, USER_PERCENT):
            at = content.find(":" if how == USER_PASS else "%", i)
            if at < 0:
                return None
            if at + 1 < j:
                i = at + 1
            elif how == USER_PASS:
                j, kind = at, "API_KEY"  # `curl -u KEY:`
        while i < j and content[i] in " \t":
            i += 1
        while j > i and content[j - 1] in ",;":
            j -= 1  # as a keyed value's
        if i >= j:
            return None
        if values.after_mark(content[i:j], MARK):
            # R13: a value that starts with a mark is that mark. One this pass
            # is about to write was text, and what is glued to it is the
            # value's (`-p10.0.0.5pw`), as a keyed value's is.
            k = content.index(MARK, i)
            if w._at[k] not in w.shaped or not _HAS_WORD.search(content, k, j):
                return None
        info = self.info if how == SAID else None
        given = content[i:j]
        if given.startswith("$") and "[" not in given:
            given = given.rstrip("]")  # `[mysql, -p$(cat /x)]`: the list's
        if info is not None and info.count:
            info = replace(info, count=0)  # what a flag gives is no count
        if values.exempt(given, info):
            return None
        if self.ports and _PORTS.fullmatch(content, i, j):
            return None
        return i, j, kind

    # -- roles
    def take(self, w: Word, valued: bool = False) -> None:
        """Read ``w`` as a word of the command; ``valued``: it held a secret,
        and is a mark on the next pass."""
        self.fresh, self.heard, lead = False, False, w.lead
        if valued:
            self.expects, self.skip = None, False
            if not lead.startswith("-") or w.pieces[0][1] < 0:
                self.said, self.first = "", False
                self.count += 1
            return
        if self.auth is not None:
            self.auth.append(w)
        if self.expects is not None:
            self.expects = None
            if w.marked or not lead.startswith("-"):
                self.said, self.first = "", False
                self.count += 1
                return
        if self.skip:
            self.skip = False
            return
        if lead.startswith("-"):
            self._option(w, lead)
            return
        name = self._name(w, lead)
        if self.first and self._starts(w, lead, name):
            return
        if self.target:
            # An owner's target: its host, or what `exec` runs in.
            self.closed, self.target = False, ""
            return
        if self.closed:
            self._owned(lead)
            return
        if self._counts(w):
            self.count += 1
        at = lead.rfind("--")
        if at > 0 and len(w.pieces) == 1 and _FLAG_NAME.fullmatch(lead, at):
            info = flag_info(lead[at:])  # `me@example.com--password X`
            self.expects = (SAID, info.type) if info is not None else None
            self.info = info
            return
        if (
            (lead == "AUTH" and self.client == "redis-cli")
            or (self.typed and lead.upper() == "AUTH")
            or (w.quoted and lead in ("AUTH", "auth"))
        ):
            self.auth = []  # `redis-cli AUTH X`; a MONITOR's `"AUTH" "X"`
        elif lead == "AUTH" and self.said == "redis":
            self.heard = True  # `redis AUTH <password> rejected`
        elif name:
            self._client(name)
        elif lead == "auth" and self.said == "stats":
            self.expects = USER_PASS, "PASSWORD"  # HAProxy's `stats auth u:p`
        elif self.client in _REGISTRIES:
            if lead == "login":
                self.flags = _LOGIN_FLAGS
            elif lead in ("run", "create"):
                self.ports = True
        elif (self.client, lead) in _POSITIONAL:
            # vault's `login` is its first word: in `vault refused login for
            # bob` it is no subcommand.
            if self.client != "vault" or self.count == 1:
                self.want, self.count = _POSITIONAL[self.client, lead], 0
        self.said = lead.rstrip(":").lower() if len(lead) < 16 else ""

    def _starts(self, w: Word, lead: str, name: str) -> bool:
        """The command's first word, or what stands before it: whether the
        word says nothing more."""
        if w.text[w.end : w.end + 1] == ">" and _REDIS_PROMPT.fullmatch(w.content()):
            self.first = False
            self._client("redis-cli")
            self.typed = True
            return True
        if _SHELL_PROMPT.fullmatch(w.content()):
            self.known = True
            return True
        if not name and (_LEADING.fullmatch(lead) or lead.endswith(":")):
            return True
        if _ASSIGN.match(lead) is not None:
            return not name and _GLUED_FLAG.search(lead) is None
        if self.known is None:
            self.known = starts_command(w)
        if lead in _BEFORE:
            return True
        self.first = False
        if lead in _OWNERS:
            self.closed = True
            if lead == "ssh":
                self.target = lead
            self.client = lead
            return True
        if lead == "AUTH" and not w.quoted:
            self.auth = []
            return True
        return False

    def _client(self, name: str) -> None:
        self.client, self.fresh = name, True
        self.want = self.count = 0
        self.flags = _MYSQL_FLAGS if _MYSQL.fullmatch(name) else CLIENTS.get(name, {})

    def also(self, w: Word) -> None:
        """``w`` is glued past an operator to a value: the client it names, if
        any, is read beside the one before it, and takes its place unless that
        one's words say what follows (``_ORDERED``)."""
        name = client_name(w.lead)
        if not name:
            return
        was, flags = self.client, self.flags
        if was in _ORDERED:
            self.flags = (
                _MYSQL_FLAGS if _MYSQL.fullmatch(name) else CLIENTS.get(name, {})
            )
        else:
            self._client(name)
        self.fresh = False
        kept = {k: how for k, how in flags.items() if self.flags.get(k, GLUED) == GLUED}
        self.flags = {**self.flags, **kept}

    def _owned(self, lead: str) -> None:
        if self.client == "kubectl" and lead == "exec":
            self.target = lead

    def _option(self, w: Word, lead: str) -> None:
        if lead == "--":
            if self.client == "kubectl":
                self.reset()
            return
        if self.target == "ssh":
            self.skip = _SSH_TAKES.fullmatch(lead) is not None
            return
        if self.client == "htpasswd" and not lead.startswith("--"):
            if "b" in lead:
                self.want = 2 if "n" in lead else 3
            elif "n" in lead and self.want:
                self.want = 2
            self.skip = lead.endswith("C")
            return
        if len(w.pieces) != 1:
            return
        how = self.flags.get(lead)
        if how is None and self.client == "curl" and _CLUSTER_U.fullmatch(lead):
            how = USER_PASS  # `-sSu`
        if how is not None:
            if how != GLUED:
                self.expects = how, "PASSWORD"
            return
        if _FLAG_NAME.fullmatch(lead):
            info = flag_info(lead)
            if info is not None:
                self.expects, self.info = (SAID, info.type), info
                return
        # A name given to a thing is no client (`docker run --name mysql`).
        self.skip = lead == "--name" or (
            self.client == "vault"
            and not self.want
            and _VAULT_TAKES.fullmatch(lead) is not None
        )

    def _name(self, w: Word, lead: str) -> str:
        """The client or registry tool ``w`` names, else ""."""
        if len(w.pieces) > 1:
            (_, before), (a, b) = w.pieces[-2:]
            if b < 0:
                return ""  # a word a mark is in
            if before >= 0:  # a cut `{"cmd":"mysql`; else a part of a word
                last = w.text[a:b]
                return client_name(last) if _GLUED.match(last).end() else ""
            lead = self._after(w)  # `[10.0.0.5]mysql`
        m = _ASSIGN.match(lead)
        if m is not None:
            lead = lead[m.end() :]
        return client_name(lead)

    @staticmethod
    def _after(w: Word) -> str:
        """What stands after the last mark in ``w``, its first piece aside."""
        a, b = w.pieces[-1]
        return w.text[a:b] if len(w.pieces) > 2 or not w.marked else w.lead

    def end(self) -> list[tuple[Word, Value]]:
        """The command ends: what `AUTH` was given. Of one or two words the
        last is the password (`AUTH default pw`); and the first is one too when
        it reads as no name, whatever follows it (`AUTH x9Kq2 # prod`)."""
        out = []
        given = self.auth or []
        for i, w in enumerate(given[:2]):
            last = len(given) <= 2 and i == len(given) - 1
            if not last and (i or _MIXED.search(w.content()) is None):
                continue
            got = self._part(w, 0, SPACED, "PASSWORD")
            # One with a mark in it (`-p"<mark>"`) was another flag's word, and
            # a sentence goes on after a `:` (`AUTH failed: …`).
            said = MARK in w.content() or w.content().endswith(":")
            if got is not None and not said:
                out.append((w, got))
        self.reset()
        return out


#: Up to a word's last character that no name holds, nor a word a name is a part
#: of (`root@mysql`, `image:mysql`, `--name=mysql`).
_GLUED = re.compile(r"(?:.*[^\w.\-@:=\0])?+", re.DOTALL)


#: A flag glued to what a log writes before a list of them (`args=[--password`).
_GLUED_FLAG = re.compile(r"[=\[(]--[A-Za-z][\w\-]*+\Z")


def _paired(word: str) -> bool:
    """Whether ``word`` is a pair of a secret's key and its value, or that key
    and its `:`: the pair is read, not the word (`--token PASSWORD=x`)."""
    m = _SIGNED.match(word)
    name = (m.group(1) or m.group(2)) if m is not None else None
    return name == "" or key_info(name) is not None


def client_name(word: str) -> str:
    """The client ``word`` runs, by its basename, else ""."""
    word = word.lstrip("@").rstrip("\"',")
    if len(word) > 256:
        return ""
    # What is glued before it is no part of it: a path, a prompt, a label, an
    # f-string's opening, an open `$(` (`f"mysql`, `x=$(mysql`, `~#mysql`).
    base = word[_GLUED.match(word).end() :]  # type: ignore[union-attr]
    if base[:1] in ("n", "r", "t") and word.endswith("\\" + base):
        return client_name(base[1:]) or _named(base)  # `\nmysql`
    return _named(base)


def _named(base: str) -> str:
    if base[-4:].lower() == ".exe":
        base = base[:-4].lower()
    if _MYSQL.fullmatch(base.lower()):
        return base.lower()  # `MySQL -pX`: some systems fold a file's case
    if base in CLIENTS or base in _REGISTRIES:
        return base
    return ""


def names(element: str) -> bool:
    """Whether a list's element is a client's name, or ``logs_in``."""
    return bool(client_name(element.strip("\"'"))) or logs_in(element)


def logs_in(element: str) -> bool:
    """Whether a list's element is the `login` a client takes a secret after."""
    return element.strip("\"'") == "login"


def starts_command(w: Word) -> bool:
    """Whether a line whose first word is ``w`` is a command line."""
    lead = w.lead
    if lead in _KNOWN or client_name(lead):
        return True
    return len(w.pieces) == 1 and _PATH.fullmatch(lead) is not None


#: A `\` that ends a record joins the next to it; one that ends the text (a
#: record read as a text of its own) is a delimiter alike.
JOIN = re.compile(r"\\[ \r]?(?:\n|\Z)")
_BLANK = re.compile(rf"(?:[ \t\r]|{JOIN.pattern})++")
#: The sign of a comment that opens a command line: no part of its first
#: word (`#mysql -pX`), nor is the one on a record joined to it a word.
_NOTE = re.compile(r"[ \t]*+(#|//)")
_SIGNS = re.compile(r"#++|//")
#: Characters of a word that mean nothing but themselves, a `\\` before one
#: too (`\\n`).
_PLAIN = re.compile(r"(?:[^\s\"'`\\$;|&<>(){]++|\\(?=[^\s\"'`\\$;|&<>(){]))++")
#: What may follow a string's closing quote: what may follow a value, and what
#: ends a shell word; a compact JSON key's `:` among them (`"cmd":"mysql …"`).
FOLLOW = re.compile(r"""[ \t,;)\]}"'`<>|&\\]|:(?=[ \t"\[{]|$)|$""", re.MULTILINE)
#: A line of one such word.
_ONE_WORD = re.compile(rf"[ \t]*+{_PLAIN.pattern}")
_PLACEHOLDER = re.compile(r"<[A-Za-z][\w\-]*+>")
_ENDS = frozenset(";|&\n")
#: A run of them: one end (`&>` and `&&>` keep their redirection).
_RUN = re.compile(r"[;|\n]++|&++(?!>)|&")
#: The rest of a word past an operator glued in it, but for a tag's
#: (`-pX</code>`) and a pair's (`Pwd=x;Database=y`), each a text of its own.
_GLUED_ON = re.compile(
    r"(?!</?[A-Za-z][\w:\-]*+[ /]*+>|[;&]++[\w.\-]++=)[;|&<>]"
    rf"(?:{_PLAIN.pattern}|[;|&<>{{()]|\$(?!\())++"
)
#: Escaped backslashes.
_ESCAPED = re.compile(r"(?:\\\\)++")


def continues(text: str, at: int) -> bool:
    """Whether the line break right before ``at`` joins two records (it
    follows a ``\\``)."""
    if at < 2 or text[at - 1 : at] != "\n":
        return False
    k = at - 2 - (text[at - 2] in " \r")
    return k >= 0 and text[k] == "\\"


class _Frame:
    """A command line being read: a line, a string or a ``$(…)`` in one."""

    __slots__ = ("at", "end", "escaped", "judge", "word", "passed")

    def __init__(self, at: int, end: int, escaped: bool, judge: Judge) -> None:
        self.at, self.end, self.escaped = at, end, escaped
        self.judge = judge
        self.word: Optional[Word] = None  # read, not yet taken
        self.passed = -1  # where ``Shell._pass`` was last tried


class Shell:
    """The words of the logical line ``[a, b)`` (``a`` past its prefix), read
    up to where the line reader is (``advance``)."""

    def __init__(
        self, lines: "Lines", a: int, b: int, emit: Callable[[int, int, str], None]
    ) -> None:
        self.lines, self.text, self.b = lines, lines.text, b
        self.start = a
        note = _NOTE.match(self.text, a, b)
        self.note = note.group(1) if note is not None else ""
        self.emit = emit
        self.frames = [_Frame(a, b, False, Judge())]
        #: What is one word character, besides what the line reader read.
        self.held: list[tuple[int, int]] = []
        self.held_starts: list[int] = []
        #: A stretch with none of those in it, and the spans read when it was
        #: found.
        self._open = (0, 0, -1)
        #: Where ``_MATTERS`` was last looked for, and found.
        self._matters = (0, -1)
        #: Where the rest of the last word read past an operator ends
        #: (``_glue``), and each such rest, with its type.
        self.glued = 0
        self.rests: list[tuple[int, int, str]] = []
        #: ``_closes``: since where, and at what quote, it last stopped.
        self._closers: dict[tuple[str, int, bool], tuple[int, int]] = {}
        if note is not None:  # `#mysql -pX`: the sign is no part of the word
            self.frames[0].at = self._signed(note.start(1))

    def hold(self, spans: list[tuple[int, int]]) -> None:
        """A record is read next: the shapes' spans on it, and the values
        read on the records before it. They are added where they stand: one
        word can run over every record, and all it holds stays."""
        at = self.frames[-1].at if self.frames else self.b
        held, starts = self.held, self.held_starts
        i = bisect.bisect_right(starts, at)
        if i and held[i - 1][1] > at:
            i -= 1
        del held[:i], starts[:i]
        for x, y in spans:
            i = bisect.bisect_right(starts, x)
            if i and held[i - 1][1] >= x:
                i -= 1
            j = i
            while j < len(held) and held[j][0] <= y:
                x, y = min(x, held[j][0]), max(y, held[j][1])
                j += 1
            held[i:j], starts[i:j] = [(x, y)], [x]
        self._open = (0, 0, -1)
        for f in self.frames:
            if f.word is not None:
                self._learn(f, f.word, spans)

    def _learn(self, f: _Frame, w: Word, spans: list[tuple[int, int]]) -> None:
        """``w`` was read before ``spans`` were known. From the first of them
        it does not hold yet as a mark it is to be read again: now when one
        may move its end, else once it is needed (``_waits``). A command line
        joined over many records is one word, and each record brings some."""
        moved = False
        for x, y in spans:
            if y <= w.start or x > w.end:
                continue
            i = bisect.bisect_left(w.pieces, (x, -y))  # in order, none twice
            if i == len(w.pieces) or w.pieces[i] != (x, -y):
                w.stale = min(w.stale, x)
                moved = moved or self._moves(w, x, y)
            elif self.lines._block_after(x) > x:
                w.shaped.add(x)
        if moved:
            f.word = self._again(f, w)

    # -- opaque bytes
    def _clear(self, at: int) -> int:
        """Where the first mark, region, shape or value at or after ``at``
        starts; ``at`` when one holds it."""
        lo, hi, read = self._open
        if lo <= at < hi and read == len(self.lines.spans):
            return hi
        if self._past(at) > at:
            return at
        hi = self._next_held(at, self.b)
        self._open = (at, hi, len(self.lines.spans))
        return hi

    def _past(self, at: int) -> int:
        """Where the mark, region, shape or value holding ``at`` ends; ``at``
        when none does."""
        lines, end = self.lines, at
        i = bisect.bisect_right(lines.starts, at) - 1
        if i >= 0:
            end = max(end, lines.blocked[i][1])
        if lines._read_here(at):
            i = bisect.bisect_right(lines._read_starts, at) - 1
            end = max(end, lines._read_ends[i])
        i = bisect.bisect_right(self.held_starts, at) - 1
        if i >= 0:
            end = max(end, self.held[i][1])
        return end

    def _next_held(self, at: int, end: int) -> int:
        """Where the first of those starts at or after ``at``, up to ``end``."""
        lines = self.lines
        end = min(end, lines._block_after(at))
        lines._read_here(at)  # merges the spans read since
        for starts in (lines._read_starts, self.held_starts):
            i = bisect.bisect_left(starts, at)
            if i < len(starts):
                end = min(end, starts[i])
        return end

    # -- words
    def _word(self, f: _Frame) -> Optional[Word]:
        """The next word of ``f``, its cursor left at the word's start; None
        at the end. The ends of commands before it are read."""
        text, at = self.text, f.at
        while True:
            m = _BLANK.match(text, at, f.end)
            if m is not None:
                at = m.end()
                if self.note and "\n" in m.group():
                    past = self._signed(at)
                    if past > at:
                        if f.judge.alone():
                            self._ended(f)
                        at = past
                        continue
            if at >= f.end:
                f.at = f.end
                return None
            c = text[at]
            if c not in ";|&\n<>()" or self._clear(at) <= at:
                break
            if c in "<>" and _PLACEHOLDER.match(text, at, f.end) is not None:
                break
            if at < self.glued or self._auth_goes_on(f, at):
                at += 1  # the command may go on (``_glue``)
                continue
            if c in _ENDS and not (c == "&" and self._redirects(at)):
                self._ended(f)
                run = _RUN.match(text, at, min(f.end, self._clear(at)))
                at = run.end()  # type: ignore[union-attr]
                continue
            elif c == "(":
                self._ended(f)
                f.judge.parens += 1
            elif c == ")":
                self._ended(f)
                f.judge.parens = max(f.judge.parens - 1, 0)
            at += 1
        f.at = at
        w = Word(text, at)
        w.since = w.seen = len(self.lines.spans)
        w.stale = len(text) + 1
        self._lex(f, w, at)
        w.judged = self._redirected(at)
        return w

    def _glue(self, f: _Frame, a: int, at: int, kind: str) -> None:
        """A value ending at ``a`` ends its word, at ``at``: with an operator
        glued there and more of the word after it, both readings stand. The rest
        is the value's too, and the command goes on past it, as it does past the
        mark; a client the rest names starts another."""
        end = self._rest(f, at) if self.text[a:at].strip(",") == "" else at
        if end > at:
            self.glued = end
            # From the value's last character on: one span with it.
            self.rests.append((a - 1, end, kind))

    def _rest(self, f: _Frame, at: int) -> int:
        """Where what an operator at ``at`` glues to the word before ends;
        ``at`` when it glues nothing."""
        text = self.text
        if at >= f.end or text[at] not in ";|&<>" or text[at - 1] in "\"'`":
            return at
        i = bisect.bisect_left(self.held_starts, at) - 1
        if self.lines._block_after(at - 1) < at or i >= 0 and self.held[i][1] >= at:
            return at  # a mark, or a shape that will be one, says no value ends
        clear = self._clear(at)
        m = _GLUED_ON.match(text, at, min(f.end, clear)) if clear > at else None
        if m is None:
            return at
        end = m.end()
        if f.judge.parens and (closer := text.find(")", at, end)) >= 0:
            end = closer
        end = at + len(text[at:end].rstrip(";|&<>,"))
        return end if _HAS_WORD.search(text, at, end) else at

    def _auth_goes_on(self, f: _Frame, at: int) -> bool:
        """The same for the last word an `AUTH` was given, which is judged when
        its command ends."""
        given = f.judge.auth
        if not given or given[-1].end != at:
            return False
        self.glued = max(self.glued, self._rest(f, at))
        return at < self.glued

    def _signed(self, at: int) -> int:
        """Past the sign at ``at``, where a joined record's first word is, of
        a command commented out (``_NOTE``)."""
        if not self.note or not self.text.startswith(self.note, at):
            return at
        if self._clear(at) <= at:
            return at
        return _SIGNS.match(self.text, at).end()  # type: ignore[union-attr]

    def _redirected(self, at: int) -> bool:
        """Whether the word at ``at`` is the file of a `<` or a `>`: no value.
        An arrow (`=>`, `->`) and a mark's `>` redirect nothing."""
        text = self.text
        k = at - 1
        while k >= 0 and text[k] in " \t":
            k -= 1
        if k < 1 or text[k] not in "<>" or self._past(k) > k:
            return False
        if text[k - 1] in " \t<>&":
            return True
        return text[k - 1].isdigit() and self._past(k - 1) < k  # `2>`, no mark

    def _redirects(self, at: int) -> bool:
        """`>&`, `<&` and `&>`: no end of a command. A mark's `>` is none."""
        if self.text[at + 1 : at + 2] == ">":
            return True
        return self.text[at - 1 : at] in (">", "<") and self._past(at - 1) < at

    def _lex(self, f: _Frame, w: Word, at: int) -> None:
        """Read ``w`` from ``at`` to its end."""
        text, end = self.text, f.end
        shell = False  # a flag: its quotes pair as a shell's
        while at < end:
            clear = self._clear(at)
            if clear <= at:
                at = self._mark(w, at, self._past(at))
                continue
            m = _PLAIN.match(text, at, min(end, clear))
            if m is not None:
                w.add(at, m.end())
                at = m.end()
                continue
            c = text[at]
            if c in " \t\r\n":
                break
            if c == "\\":
                join = JOIN.match(text, at, end)
                if join is not None:
                    at = self._signed(join.end())
                    continue
                if not (f.escaped and text.startswith('\\"', at)):
                    run = _ESCAPED.match(text, at, min(end, clear))
                    if run is not None:
                        w.add(at, run.end())
                        at = run.end()
                        continue
                    two = at + 1 < end and text[at + 1] in " \t\"'`;|&$\\"
                    if two and self._past(at + 1) > at + 1:
                        two = False
                    w.add(at, at + 1 + two)  # what it escapes is a character
                    at += 1 + two
                    continue
            if c in "\"'`\\":
                shell = shell or w.lead.startswith("-")
                got = self._string(f, w, at, shell)
                if got is not None:
                    at = got
                    continue
                size = 2 if c == "\\" else 1
                w.add(at, at + size)  # nothing closes it: a character
                at += size
                continue
            if c == "$":
                if text.startswith("$'", at) and "'" in text[at + 2 : at + 3] + "'":
                    close = self._closes("'", at + 2, end, True)
                    if close is not None:
                        w.units.append((at, close + 1))
                        w.add(at, close + 1)  # `$'a b'`: whole
                        at = close + 1
                        continue
                stop = self.lines._unit_end(at, end)
                if stop > at and self._past(stop - 1) < stop:
                    # A mark in it is one character of it, as in a string.
                    if text.startswith("$(", at):
                        w.inner.append((at + 2, stop - 1, f.escaped))
                    w.units.append((at, stop))
                    self._around(w, at, stop)
                    at = stop
                    continue
            elif c == "{":
                stop = self.lines._unit_end(at, end)
                if _BRACED.match(text, at, end) is not None:
                    stop = at  # `{mysql -pX}`
                if stop > at and self._next_held(at, stop) == stop:
                    w.units.append((at, stop))
                    w.add(at, stop)
                    at = stop
                    continue
            elif c == "<":
                m = _PLACEHOLDER.match(text, at, end)
                if m is None:
                    break
                w.add(at, m.end())
                at = m.end()
                continue
            elif c in ">;|" or (c == "&" and not self._redirects(at)):
                break
            elif c == ")" and f.judge.parens:
                break
            w.add(at, at + 1)
            at += 1
        w.end = at
        w._lead = None  # asked for above, of a part of the word

    def _closes(self, quote: str, at: int, end: int, shell: bool) -> Optional[int]:
        """Where the ``quote`` opened before ``at`` closes, by ``end``. The
        last answer is kept: a quote a mark or a value holds closes nothing,
        and those are only added to, so none before it is asked again."""
        lines, asked = self.lines, (quote, end, shell)
        since, known = self._closers.get(asked, (0, -1))
        if not since <= at <= known:
            since, known = at, -1
        while True:
            if known >= 0:
                hit, known = known, -1
            elif len(quote) == 2:
                hit = lines._find(quote, at)
            else:
                hit = lines._close_quote(quote, at, None if shell else FOLLOW)
            self._closers[asked] = since, hit
            if hit >= end:
                return None
            past = self._past(hit)
            if past <= hit:
                after = hit + len(quote)
                if shell or after >= end or self._past(after) <= after:
                    return hit
                past = after  # a mark follows it: it closes nothing
            at = past

    def _mark(self, w: Word, at: int, past: int) -> int:
        """The mark ``[at, past)``, or what will be one, joins ``w``."""
        w.pieces.append((at, -past))
        if self.lines._block_after(at) > at and not self.lines._read_here(at):
            w.shaped.add(at)
        return past

    def _around(self, w: Word, x: int, close: int) -> None:
        """``[x, close)`` joins ``w``, around the marks in it."""
        while x < close:
            past = self._past(x)
            if past > x:
                x = self._mark(w, x, past)
                continue
            stop = self._next_held(x, close)
            w.add(x, stop)
            x = stop

    def _string(self, f: _Frame, w: Word, at: int, shell: bool) -> Optional[int]:
        """The string or back-quoted run opening at ``at`` joins ``w``: where
        it ends, or None when nothing opens or closes it."""
        text = self.text
        quote = '\\"' if text[at] == "\\" else text[at]
        if at > w.start and not shell and (text[at - 1].isalnum()):
            return None
        body = at + len(quote)
        close = self._closes(quote, body, f.end, shell or quote == "`")
        if close is None:
            return None
        if quote == "`":
            w.inner.append((body, close, f.escaped))
            w.units.append((at, close + 1))
            w.add(at, close + 1)
            return close + 1
        w.strings.append((at, body, close, close + len(quote)))
        escaped = f.escaped or quote == '"'
        self._around(w, body, close)
        if (
            quote != "'"
            and text.find("$(", body, close) >= 0
            or _blank(text, body, close)
        ):
            w.inner.append((body, close, escaped))
        return close + len(quote)

    # -- in step with the line reader
    def advance(self, upto: int, to: int) -> None:
        """Read the words before ``upto``, and the word ``upto`` stands in as
        far as it is a value; no word reaching past ``to`` (the end of the
        record read) is a value yet."""
        while self.frames:
            clock.check()
            f = self.frames[-1]
            if f.at >= upto:
                return
            w = f.word
            if w is not None and (w.stale <= w.end or self._changed(w)):
                if self._waits(w, upto, to):
                    return
                w = f.word = self._again(f, w)  # a pair's value was read in it
            if w is None:
                if (
                    len(self.frames) > 1
                    and f.end <= min(upto, to)
                    and f.judge.idle()
                    and self._matter(f.at) >= f.end
                ):
                    self.frames.pop()  # a string that gives nothing
                    g = self.frames[-1]
                    g.at = max(g.at, f.end)
                    continue
                if f.judge.resting():
                    self._pass(f, min(upto, to))
                w = self._word(f)
                if w is None:
                    if f.end >= self.b and len(self.frames) == 1 and to < self.b:
                        return
                    self._ended(f)
                    self.frames.pop()
                    if self.frames:
                        g = self.frames[-1]
                        g.at = max(g.at, f.at)
                    continue
                f.word = w
            if w.start >= upto or (w.end > to and to < self.b):
                return
            if w.start < self.glued:
                w.judged = True  # a part of a value
            if not w.judged:
                w.judged, got = True, f.judge.value(w)
                if got is not None:
                    self._found(w, got, f)
                    f.judge.take(w, valued=True)
                    f.at, f.word = w.end, None
                    continue
            if w.end > upto:
                i = bisect.bisect_right(w.inner, (upto, w.end + 1, True)) - 1
                if i < 0 or upto >= w.inner[i][1]:
                    return  # the pair in it is read first
            self._taken(f, w, w.inner)

    def _matter(self, at: int) -> int:
        """Where what matters next (``_MATTERS``) from ``at`` on starts."""
        since, hit = self._matters
        if not since <= at <= hit:
            m = _MATTERS.search(self.lines._low(), at, self.b)
            hit = self.b if m is None else m.start()
            self._matters = at, hit
        return hit

    def _pass(self, f: _Frame, limit: int) -> None:
        """Pass the words before the next that matters (``_MATTERS``), whole
        ones only: the judge at rest keeps the last. Tried once at a place."""
        at, text = f.at, self.text
        if f.passed == at:
            return
        f.passed = at
        stop = min(self._matter(at), limit, f.end)
        if stop - at < 2 or (stop := min(stop, self._clear(at))) <= at:
            return
        blank = max(text.rfind(" ", at, stop), text.rfind("\t", at, stop))
        words = text[at:blank].rstrip(" \t") if blank > at else ""
        if not words.strip(" \t"):
            return
        last = words[max(words.rfind(" "), words.rfind("\t")) + 1 :]
        f.at = blank
        f.judge.said = last.rstrip(":").lower() if len(last) < 16 else ""

    def _changed(self, w: Word) -> bool:
        """Whether a value was read in ``w`` since it was."""
        lines = self.lines
        lines._read_here(w.start)
        i = bisect.bisect_left(lines._read_ends, w.start + 1)
        if i >= len(lines._read_starts) or lines._read_starts[i] > w.end:
            return False
        x, y = lines._read_starts[i], lines._read_ends[i]
        i = bisect.bisect_left(w.pieces, (x, -y))  # in order, none twice
        return i == len(w.pieces) or w.pieces[i] != (x, -y)

    def _moved(self, w: Word) -> bool:
        """Whether a value read in ``w`` since it was may move its end: one
        of characters that mean only themselves does not, nor one inside one
        of its strings. Each value is asked of once, so a word that holds many
        is not read again for each."""
        spans = self.lines.spans
        while w.seen < len(spans):
            x, y, _ = spans[w.seen]
            if y > w.start and x < w.end and self._moves(w, x, y):
                return True
            w.seen += 1
        return False

    def _moves(self, w: Word, x: int, y: int) -> bool:
        """Whether ``[x, y)`` becoming a mark may move the end of ``w``."""
        i = bisect.bisect_right(w.strings, (x, x, x, x)) - 1
        _, body, close, after = w.strings[i] if i >= 0 else (0, 0, 0, 0)
        u = bisect.bisect_left(w.units, (y, 0)) - 1
        if (u >= 0 and w.units[u][1] > x) or x == after or x <= w.start:
            return True
        return self.text[x - 1] == "\\" or not (
            body <= x and y <= close or _PLAIN.fullmatch(self.text, x, y)
        )

    def _again(self, f: _Frame, w: Word) -> Optional[Word]:
        """``w`` as the values read in it since leave it."""
        spans, x = self.lines.spans, min(w.stale, w.end)
        w.stale = len(self.text) + 1
        for a, b, _ in spans[w.since :]:
            if b > w.start:
                x = min(x, a)
                w.shaped.discard(a)
        return self._reread(f, w, x)

    def _reread(self, f: _Frame, w: Word, x: int) -> Optional[Word]:
        """``w`` read again from ``x``, or from where the string or unit holding
        ``x`` opens. What is before that is as it was."""
        text, spans = self.text, self.lines.spans
        was = -1
        while x != was and x > w.start:
            was = x
            i = bisect.bisect_left(w.strings, (x,)) - 1
            if i >= 0 and w.strings[i][3] >= x:
                x = w.strings[i][0]
            u = bisect.bisect_left(w.units, (x,)) - 1
            if u >= 0 and w.units[u][1] > x:
                x = w.units[u][0]
            while x > w.start and text[x - 1] in "\\$":
                x -= 1
        first = next((b for _, b in w.pieces if b >= 0), w.end)
        if x <= max(first, w.start):
            return self._word(f)
        while w.pieces and w.pieces[-1][0] >= x:
            w.pieces.pop()
        a, b = w.pieces[-1]
        if b > x:
            w.pieces[-1] = a, x
        elif -b > x:
            return self._word(f)  # a mark reaches over it
        for held in (w.strings, w.units, w.inner):
            while held and held[-1][0] >= x:
                held.pop()
        w._content, w._at = None, []
        w.judged = self._redirected(w.start)
        w.since = w.seen = len(spans)
        self._lex(f, w, x)
        return w

    def _waits(self, w: Word, upto: int, to: int) -> bool:
        """Whether ``w``, a value read in it since, is still not needed: its
        end is where it was, and past ``upto``."""
        if self._moved(w):
            return False
        if w.end > to and to < self.b:
            return True
        i = bisect.bisect_right(w.inner, (upto, w.end + 1, True)) - 1
        return w.judged and w.end > upto and (i < 0 or upto >= w.inner[i][1])

    def _taken(self, f: _Frame, w: Word, inner: list) -> None:
        after_client = f.judge.fresh
        was = f.judge.client, f.judge.flags
        if w.start < self.glued:
            f.judge.also(w)
        else:
            f.judge.take(w)
        f.at, f.word = w.end, None
        named = after_client and _ASSIGN.match(w.lead) is not None
        for a, b, escaped in reversed(inner):
            judge = Judge()
            if named:  # `bin=mysql args="-uroot -pX"`: the client's words
                judge.first = False
                judge.client, judge.flags = was
            self.frames.append(_Frame(a, b, escaped, judge))
        if named and not inner:
            f.judge.client, f.judge.flags = was

    def _ended(self, f: _Frame) -> None:
        for w, got in f.judge.end():
            self._found(w, got, f)

    def _found(self, w: Word, got: Value, f: _Frame) -> None:
        a, b = w.raw(got[0], got[1])
        self._glue(f, b, w.end, got[2])
        # A line joined to the next in it is no part of the value.
        for m in JOIN.finditer(self.text, a, b):
            self.emit(a, m.start(), got[2])
            a = m.end()
        self.emit(a, b, got[2])

    def stop(self, k: int, assigns: bool, flag: bool = False) -> Optional[int]:
        """Where a value whose key starts at ``k`` ends at the latest: with
        the word holding it when it is a command line's (``assigns``: a
        `NAME=value` there is one word, R12) or a flag, else with the string it
        is in;
        None when nothing bounds it."""
        f = self.frames[-1] if self.frames else None
        if f is None:
            return None
        string = f.end if len(self.frames) > 1 and f.at <= k < f.end else None
        if not assigns:
            return string
        if f.word is None or (self._changed(f.word) and self._moved(f.word)):
            f.word = self._word(f) if f.word is None else self._again(f, f.word)
        if f.word is None or not f.word.start <= k < f.word.end:
            return string
        if flag:
            return f.word.end
        judge = f.judge
        if judge.known is None:
            judge.known = self._leads(f)
        return f.word.end if judge.known else string

    def valued(self, b: int, kind: str) -> None:
        """The line reader read a value ending at ``b`` in the word read."""
        f = self.frames[-1] if self.frames else None
        if f is not None and f.word is not None and b <= f.word.end:
            self._glue(f, b, f.word.end, kind)

    def _leads(self, f: _Frame) -> bool:
        """Whether the first word after the assignments ``f`` stands at makes
        it a command line. Asked once a command."""
        ahead = _Frame(f.at, f.end, f.escaped, Judge())
        while True:
            before = ahead.judge
            before.known = True  # an end of the command resets it
            w = self._word(ahead)
            if w is None:
                return False
            if before.known is None:
                # Assignments, then a command of its own (`T=x && curl …`):
                # a client after a blank. `password=a;b c` is one value.
                return self.text[w.start - 1] in " \t" and (
                    client_name(w.lead) or w.lead in _KNOWN
                )
            ahead.at = w.end
            lead = w.lead
            pair = _ASSIGN.match(lead)
            if pair is not None and key_info(pair.group()[:-1]) is not None:
                ahead.at = self._rest(ahead, w.end)  # its value's
            if pair is None and not _LEADING.fullmatch(lead):
                return starts_command(w)


def _blank(text: str, a: int, b: int) -> bool:
    return text.find(" ", a, b) >= 0 or text.find("\t", a, b) >= 0
