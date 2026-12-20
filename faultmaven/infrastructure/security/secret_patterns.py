"""The secret-detection pattern sets and the span machinery every redaction
uses (#1980). Standard library only: the document preparation worker imports
it without the sanitizer's HTTP client and settings (#2622)."""

import bisect
import contextlib
import dataclasses
import functools
import itertools
import json
import re
import string
import threading
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

# =============================================================================
# The regex half of detection (#1980)
# =============================================================================
#
# ONE secret-detection set, `SECRET_PATTERNS`, and every redaction path detects
# secrets with it: the sanitizer's regex half (case redaction, the router's
# pass, case titles) and the knowledge module's document preprocessor. The
# sanitizer adds `NETWORK_ADDRESS_PATTERNS` (internal IPs, MACs), which are
# identifiers, not secrets: the preprocessor's unconditional scrub leaves them
# to the model-boundary redaction, which `SANITIZE_PII` governs (#1901).
#
# Detection runs on the RAW text, once per pattern, and the matches are merged
# into non-overlapping spans before anything is substituted
# (`find_redaction_spans`). So what is detected never depends on what a caller
# substitutes, and no pattern ever reads another's placeholder.
#
# A pattern's entity type names its placeholder (`<PASSWORD_digest>`) and the
# knowledge marker (`[REDACTED:password]`). The match is the span replaced,
# except where a pattern names a `secret` group, which then is the span: a
# keyed secret's value (`password=<…>`, the key in clear), a bearer or basic
# credential. A value that is a provider token takes the token's own type, so
# one secret has one placeholder however it is written. A keyed value is read
# by one extent rule (a quoted value or a list, its content the span when its
# tail delimits it, else a run to the first blank) and judged whole, after the
# match, by one exemption rule (#3272): a word from a closed list each of
# whose entries a negative line needs, or a reference (`${VAR}`, a placeholder,
# a mark a pass wrote). A value that only starts with one is a secret.
#
# Every pattern runs in time linear in the text: no quantifier can re-split
# what it read (possessive or atomic where it could), no attempt reads past
# the next place another attempt would start (`(?!://)`, `(?!-----)`), and
# the masked rounds are capped (`_MAX_MASKED_ROUNDS`). The growth tests in
# `tests/unit/infrastructure/security/test_secret_patterns_1980.py` pin each
# hostile shape found by review.


@dataclass(frozen=True)
class RedactionPattern:
    """One detector: the entity type its matches are recorded under, and the
    compiled expression. ``secret``, when the expression names that group, is
    the span replaced; otherwise the whole match is.

    The rest only lets ``find_redaction_spans`` skip text where no match can
    be, and never changes what it finds:

    - ``triggers`` are lower-case literals, and ``hint`` a pattern over the
      lower-cased text; every match contains a trigger or a hint match. With
      neither, nothing is known and the whole text is scanned.
    - ``scope`` says where a match can lie. ``"token"``: inside one run of
      non-whitespace, which is scanned whole. ``"keyed"``: starting where a
      trigger starts, and ending on that line or the next. ``"line"``: an
      empty match at the start of a line holding a trigger, its span read
      from there to the end of the next line. ``"block"``: a match starting
      at the start of a line holding a trigger and ending in a YAML block
      indicator, its span the block's lines below it, however many
      (``_keyed_block_scalar``). ``"text"``: anywhere, across lines too.

    A token pattern's lookarounds read at most three characters past its
    run; the masked rounds rely on it (``_detect``).

    ``names_a_value`` marks a ``key <separator> value`` family: its span is a
    value a key names, and when that value is a provider token (a JWT, an
    ``sk-`` key) the token's own pattern types it, so one secret has one
    placeholder however it is spelled.

    ``then``, when set, reads on from each match's end, match after match
    (``_chained``), each a span too, while the run stays on the match's two
    lines: a client's later ``-p`` values (#3175).

    ``suffix`` marks a keyed family's suffix read (#3201, ``_keyed``):
    ``find_redaction_spans`` adds it once the rest have settled. Its
    expression is compiled at its first use (``_Deferred``).

    ``added`` marks a family the word table adds (``TextFamily.added``,
    #3276): no reading of the rest scans it, and ``find_redaction_spans``
    joins what it reads last (``_added``). Compiled at its first use too.
    It is the family's place in the table (``text_families``, from 1; 0 for
    none), so each added family is joined in turn, in table order (#3494).

    ``prefix`` and ``parts`` state where a shape's credential lies in its
    span, for the runbook gate (#3296 G2a), which judges only that part:
    ``prefix`` is a fixed-prefix token's prefix (regex source, read
    case-blind with every other one: ``TOKEN_PREFIX_RE``), its credential the
    text after it; ``parts`` is a regex whose named groups, over the span with
    its JSON escapes decoded, are the credential: ``user`` and ``password``
    for a URL, ``portion`` otherwise. A span it does not read is judged
    whole. Neither changes what is found or redacted.

    ``keyless`` marks a pattern whose triggers start no key, so the swallowed
    view does not cut a value at them (``_KEY_TRIGGERS``): a vendor token's,
    read on raw text without a key (#3174: `sg.` sits in `dmesg.` inside a
    value), and a SQL statement word's (#3495: `set` sits in `reset`). A
    keyed run may still cover its match, harmlessly.

    ``last`` marks a pattern no other reading sees (#3495): no main reading,
    view or masked round scans it or is shown its spans. It is read on its
    own, after every other reading, and its spans are joined last.
    """

    entity_type: str
    regex: "re.Pattern[str]"
    triggers: Tuple[str, ...] = ()
    scope: str = "text"
    hint: Optional["re.Pattern[str]"] = None
    names_a_value: bool = False
    then: Optional["re.Pattern[str]"] = None
    suffix: bool = False
    keyless: bool = False
    added: int = 0
    prefix: Optional[str] = None
    parts: Optional["re.Pattern[str]"] = None
    last: bool = False

    #: The group whose span is replaced: ``secret`` when named, else the
    #: whole match. Derived from ``regex``'s source, once, so a deferred
    #: expression is not compiled for it.
    span_group: int | str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        group = "secret" if "(?P<secret>" in self.regex.pattern else 0
        object.__setattr__(self, "span_group", group)


#: Every ``_Deferred``, as each is made: ``prepare`` compiles them all.
_DEFERRED: List["_Deferred"] = []


class _Deferred:
    """An expression compiled at its first use, standing in for its
    ``re.Pattern`` (#3201). The suffix patterns cost about as much to compile
    as the rest of the keyed families, and the runbook gate's worker imports
    this module within its start bound and never runs a keyed family
    (``_SHAPE_PATTERNS``, ``runbook_validator.py``): at import they cost it
    that start. Once compiled, its methods are the compiled expression's.
    Each joins ``_DEFERRED`` as it is made, so ``prepare`` compiles it."""

    def __init__(self, pattern: str, flags: int) -> None:
        self.pattern, self.flags = pattern, flags
        _DEFERRED.append(self)

    def __getattr__(self, name: str) -> Any:
        compiled = re.compile(self.pattern, self.flags)
        for attr in ("match", "search", "finditer", "sub", "groupindex", "groups"):
            setattr(self, attr, getattr(compiled, attr))
        return getattr(compiled, name)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Deferred) and (self.pattern, self.flags) == (
            other.pattern,
            other.flags,
        )

    def __hash__(self) -> int:
        return hash((self.pattern, self.flags))


#: Slots: a secret-dense upload holds hundreds of thousands of these, under
#: the preparation worker's memory limit (#3325).
@dataclass(frozen=True, slots=True)
class RedactionSpan:
    """A detected span of the raw text, ``text[start:end]``."""

    start: int
    end: int
    entity_type: str


# --- one mark grammar: what a pass writes (#3272) ---------------------------

#: The words a case title's scrub writes in brackets for a value it cut
#: (``_sanitize_title_content`` writes them from here).
TITLE_MARKS = ("email", "phone", "ip", "url", "path")
#: The types a placeholder carries (``<TYPE_digest>``, ``redaction.py``):
#: every type this module's patterns give a span, and the default entity
#: list's (``Settings.entities_to_protect``). A title's scrub writes each
#: lower-cased in brackets (``<API_KEY_…>`` → ``[api_key]``, ``_type_marker``).
#: A type configured beyond the default list is a named limit: its title mark
#: is text. ``test_every_placeholder_type_is_a_mark`` pins both sources.
PLACEHOLDER_TYPES = (
    "API_KEY", "AWS_ACCESS_KEY", "AWS_SECRET_KEY", "BASIC_AUTH", "BEARER_TOKEN",
    "CREDENTIAL_URL", "DATABASE_URL", "GITHUB_TOKEN", "GITLAB_TOKEN",
    "IP_ADDRESS", "JWT_TOKEN", "MAC_ADDRESS", "PASSWORD", "PRIVATE_KEY",
    "K8S_SECRET", "SECRET", "SLACK_TOKEN", "TOKEN",
    "CREDIT_CARD", "CRYPTO", "EMAIL_ADDRESS", "IBAN_CODE", "PHONE_NUMBER",
    "MEDICAL_LICENSE", "US_BANK_NUMBER", "US_DRIVER_LICENSE", "US_ITIN",
    "US_PASSPORT", "US_SSN",
)  # fmt: skip
_MARK_WORDS = "|".join(TITLE_MARKS + tuple(t.lower() for t in PLACEHOLDER_TYPES))
#: What a pass writes, one grammar for every reader (the keyed judge, the
#: reference rule, the suffix's index refusal, the MySQL and list readers,
#: the block exemption): `[REDACTED]`, `[REDACTED:type]`, `[TYPE_REDACTED]`
#: and a title's `[mark]` (``TITLE_MARKS`` and ``PLACEHOLDER_TYPES``
#: lower-cased), case-sensitive, as written. Any other bracketed word is text:
#: `password: [hunter2]` and `password: [info]` are secrets.
_BRACKET_MARK = (
    rf"(?-i:\[(?:REDACTED(?::[a-z][a-z0-9_]*)?|[A-Z][A-Z0-9_]*_REDACTED"
    rf"|(?:{_MARK_WORDS}))\])"
)
#: A mark, or a placeholder (``<PASSWORD_ab12>``) and a raw `<password>`: the
#: MySQL and list readers' (a keyed value's is ``_REFERENCE``'s, ASCII).
_PLACEHOLDER = rf"(?:<[A-Za-z][\w-]*>|{_BRACKET_MARK})"


# --- value grammar for `key <separator> value` secrets -----------------------

#: Where a quoted argument's closing quote must stand for the quotes to
#: delimit it, in the MySQL reader (``_COMMAND_VALUE``): before closing
#: punctuation and whitespace or the end of the text, or before closing
#: punctuation and the next item.
_QUOTED_END = r"""(?=[,;)\]}]*+(?:\s|\Z)|[,;)\]}]++["'{\[(])"""
#: Closing punctuation and quotes: what ``_merge`` leaves after a provider
#: token (``_TRAILING_PUNCTUATION``), so a block of a placeholder and it is
#: what a pass wrote (``_keyed_block_scalar``).
_CLOSING = r"""[,;.)\]}'"]"""
_VALUE_END = rf"{_CLOSING}*(?:\s|\Z)"


def _spaced(part: str) -> str:
    """One spaced expression of ``part`` characters, its opener paired with
    its own closer (`$(cat /x)`, `{{ .Values.pw }}`, `${{ secrets.PW }}`)."""
    return (
        rf"(?:\$\((?:(?!\))(?:{part}))*+\)"
        rf"|\$?\{{\{{(?:(?!\}}\}})(?:{part}))*+\}}\}})"
    )


def _not_the_whole_value(shape: str, end: str = _VALUE_END) -> str:
    """The MySQL reader's exemption (``_COMMAND_VALUE``), its own and not
    the keyed judge's: a lookahead, which reading past a placeholder needs
    to fail inside the regex (#3355): not a value that IS ``shape``, quoted
    whole, or a run to ``end`` from an optional quote."""
    return (
        rf"""(?!"(?:{shape})"{_QUOTED_END}|'(?:{shape})'{_QUOTED_END}"""
        rf"""|["']?(?:{shape}){end})"""
    )


#: A value that REFERS to a secret instead of holding one: a shell or GitHub
#: Actions variable (`${VAR}`, `${{ secrets.X }}`), a command substitution
#: (`$(vault read …)`), a template expression (`{{ .Values.x }}`), a
#: documentation placeholder (`<your-password>`), a placeholder or mark a
#: redaction pass wrote (``_BRACKET_MARK``, so a second pass over redacted
#: text changes nothing), or a SQL bind parameter (`?`, `$2`, `:pwd`, `%s`).
#: A spaced expression's value is its opening (`${{`, `{{`, `$(vault`). Marks
#: and bind names are matched case-sensitively, as written. A bare `$NAME` is
#: not on the list: a real secret can start with `$`.
_REFERENCE = (
    r"(?:\$\{\{(?:[^\s{}]*\}\})?|\{\{(?:[^\s{}]*\}\})?|\$\{[A-Za-z_][A-Za-z0-9_]*\}"
    r"|\$\((?:(?-i:[a-z][a-z0-9_.-]*)|[^\s()]*\))|<[A-Za-z][A-Za-z0-9_ -]*>"
    rf"|{_BRACKET_MARK}"
    r"|\?|\$[0-9]{1,4}|(?-i::[a-z_][a-z0-9_]*|:[A-Z_][A-Z0-9_]*)|%s"
    r"|%\([A-Za-z_][A-Za-z0-9_]*\)s)"
)
#: Quoted, a value that is, whole, one spaced expression is a reference too,
#: when its opening word is one as main read it, then a blank (`"$(cat /x)"`,
#: not `"$(/bin/echo x)"`). Only these ``_REFERENCE`` openings can begin one.
_OPENS = r"(?=(?:\$?\{\{|\$\((?-i:[a-z][a-z0-9_.-]*))\s)"
_NOT_A_REFERENCE = _not_the_whole_value(_REFERENCE)
_WHOLE_REFERENCE = re.compile(_REFERENCE, re.IGNORECASE)


def is_reference(value: str) -> bool:
    """Whether ``value``, whole, refers to a secret instead of holding one
    (``_REFERENCE``, read as the keyed patterns read it): what a keyed value
    may be and not be redacted. The runbook validator reads a detected
    secret's value with it too (#2012)."""
    return _WHOLE_REFERENCE.fullmatch(value) is not None


#: Values that say a key's state, not its secret: the closed list a keyed
#: value is never read as (#1980 review rulings). Each entry is there for a
#: line of the negative corpora that needs it (`test_secret_patterns_1980`'s
#: and the review's), and costs the rockyou hits the PR lists: `(using
#: password: YES)`/`NO`, `token: false`, `apiKey: true`, `secret: null`,
#: `Password: required`, `password: expired`, `password: n/a`, `password:
#: incorrect`, `token: invalid_grant`, `password: changed 2 days ago`,
#: `secret: rotated last week`, `api_key: missing.`, `apikey: not provided`,
#: `password: str)` and `password: Optional[str]` in code, `Password:
#: ********`, `password: ""`. Every other value is read as a secret, a
#: dictionary word included: `password: changeme` is.
_NON_SECRET_WORDS = (
    r"yes|no|true|false|null|required|expired|n/a|incorrect|invalid_grant"
    r"|changed|rotated|missing|not|str|optional\[str\]"
)
_STATUS = rf"{_NON_SECRET_WORDS}|\*{{3,}}"
_NOT_A_STATUS = (
    _not_the_whole_value(_STATUS, r"""["']?[.,;:!?)\]}]*(?:\s|\Z)""")
    + rf"""(?!""{_QUOTED_END})"""
)
#: The MySQL reader's value (``_COMMAND_VALUE`` rewrites it), its own
#: extent and not the keyed one (#3355): quoted, the text
#: between the quotes when the closing quote ends the value; else the whole
#: run up to whitespace, through a quoted part that has more after it.
_VALUE_BODY = (
    r"""(?P<quote>["'])?(?P<secret>(?(quote)"""
    r"""(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n])++"""
    r"""|(?:(?P<run_quote>["'])(?:\\[^\r\n]|(?!(?P=run_quote))[^\\\r\n])*+"""
    r"""(?P=run_quote)\S*+|\S++)))"""
    rf"(?(quote)(?P=quote){_QUOTED_END})"
)

#: A key on its line, then a value: the next line's first token after `=`
#: with nothing after it on its own line, as main read it (`password=` then
#: the value) — unless that line starts a key of its own (`USER=bob`, but not
#: a `scheme://` URL) or a list item. After `:` see ``_keyed_on_next_line``.
_NOT_A_KEY_OR_ITEM = r"(?![\w.-]+[ \t]*[:=](?!//)|-(?:[ \t]|\Z))"
_NEXT_LINE = rf"(?:\r?\n[ \t]*+{_NOT_A_KEY_OR_ITEM})?"
#: The same for a YAML block, as YAML reads one: a key is `name:` before
#: whitespace (`secretKeyRef:`), a list item `- `; `john3:16`, `a=b` and
#: `redis://…` are scalars, so values.
_NOT_A_YAML_KEY_OR_ITEM = r"(?![\w.-]+[ \t]*:(?:\s|\Z)|-(?:\s|\Z))"
#: A word as prose writes one: lower case, Capitalised, or a short ALL-CAPS
#: word, joined by `-`, `_`, `'` or `[`, or short ones joined by `/`
#: (`n/a`, `and/or`), in optional parentheses, with optional trailing
#: punctuation; or a number of at most three digits. Only a command-line flag
#: (`--password value`) reads it: "use --token for the cli" is prose, and
#: main never read a flag at all.
_WORD = r"(?:[a-z]+|[A-Z][a-z]+|[A-Z]{1,8})"
_SHORT = r"(?:[a-z]{1,3}|[A-Z][a-z]{0,2}|[A-Z]{2,3})"
_WORD_RUN = rf"(?:{_WORD}(?:[-_'\[]{_WORD})*|{_SHORT}(?:/{_SHORT}){{1,2}})"
_PROSE_VALUE = rf"\(?(?:{_WORD_RUN}|[0-9]{{1,3}})[.,;:!?)\]]*(?=\s|\Z)"
# --- the keyed value: one extent, judged whole (#3272) ----------------------

#: A delimiting tail after a closing quote or `]` (the extent rule's tail):
#: closing quotes and punctuation (`,;.)]}'"` and a backtick) to a blank or
#: the end; or `,;)]}` then the next item's opener `"'{[(` (`"hunter2","user":
#: "b"`, and a mark a pass wrote: `"a b"}[REDACTED:ip_address]`). Not a tail
#: that starts with one quote character quoted in the other, as a shell
#: writes it inside a word (`'p@ss'"'"''`, ``shlex.quote``'s `'`).
_DELIMITING_TAIL = (
    r"""(?!"'"|'"')""" r"""(?:[,;.)\]}'"`]*+(?=\s|\Z)|[,;)\]}]++(?=["'{\[(]))"""
)
#: An opened string's delimiting tail: the same, but `[` opens no next item.
#: A pass writes a mark there (`"pwd:no "}[REDACTED:ip_address]`) over text
#: that was no tail (`"}10.0.0.5`), so a second pass would open a string the
#: first read as a run.
_OPENED_TAIL = (
    r"""(?!"'"|'"')""" r"""(?:[,;.)\]}'"`]*+(?=\s|\Z)|[,;)\]}]++(?=["'{(]))"""
)
#: A JSON-escaped quote (`\"`), by escape depth: a deeper `\\\"` is content,
#: a bare `"` leaves it unclosed; `\'` is not a quote.
_ESCAPED_QUOTED = r"""\\"(?P<escaped>(?:\\\\\\[^\r\n]|\\[^"\r\n]|[^\\"\r\n])*+)\\\""""


def _no_mark_before(quote: str) -> str:
    """An opened string's rest is one mark or placeholder (``_PLACEHOLDER``),
    what a pass wrote for it, or holds none: one holding a mark beside other
    text is not opened and is read as a run, so a pass that read its pieces
    finds the same pieces again."""
    char = rf"(?:\\[^{quote}\r\n]|[^{quote}\\\r\n])"
    return (
        rf"(?:(?={_PLACEHOLDER}{quote})"
        rf"|(?!(?:(?!{_PLACEHOLDER}){char})*+{_PLACEHOLDER}))"
    )


#: A quoted value: `"` or `'`, a backslash escaping the next character;
#: shell ANSI-C `$'…'`, the same; typographic `“…”` or `‘…’`, no escapes,
#: an opener ending the attempt, as an escaped quote ends an opened string's.
#: Or, after a key whose word opens a string (``_opens_a_string``:
#: `"PASSWORD=no way out"`), the rest of that string, a backslash escaping
#: the next character but the quote, closed by the opening quote where a
#: delimiting tail follows it (``_OPENED_TAIL``); else the value is a run. An escaped quote
#: ends the attempt, so each opener reads only to the next one, and a string
#: holding a mark opens none (``_no_mark_before``). A quoted key
#: (`"password": x`) opens none. Each form is an empty group the body and the
#: close test.
_QUOTED = (
    r"""(?:(?P<vq>["'])|\$'(?P<ansi>)|\u201c(?P<curly>)|\u2018(?P<curly1>)"""
    r"""|(?(dq)|(?(dqc)|(?(sq)|(?(sqc)|(?!)))))(?=[^"'\\\r\n])(?P<opened>)"""
    rf"""(?(sq){_no_mark_before("'")}|(?(sqc){_no_mark_before("'")}"""
    rf"""|{_no_mark_before('"')})))"""
    r"""(?P<quoted>(?(vq)(?:\\[^\r\n]|(?!(?P=vq))[^\\\r\n])*+"""
    r"""|(?(ansi)(?:\\[^\r\n]|[^\\'\r\n])*+|(?(curly)[^\u201c\u201d\r\n]*+"""
    r"""|(?(curly1)[^\u2018\u2019\r\n]*+|(?(dq)(?:\\[^"\r\n]|[^"\\\r\n])++"""
    r"""|(?(dqc)(?:\\[^"\r\n]|[^"\\\r\n])++|(?:\\[^'\r\n]|[^'\\\r\n])++)))))))"""
    r"""(?(vq)(?P=vq)|(?(ansi)'|(?(curly)\u201d|(?(curly1)\u2019"""
    r"""|(?(dq)"|(?(dqc)"|'))))))"""
    rf"""(?(opened)(?={_OPENED_TAIL}))"""
)
#: A bracketed one-line list: marks, quoted elements and other characters
#: up to the first `]` outside them. A quote that does not close on the line,
#: or a `[` that is not a mark, inside a quoted element too, ends the list
#: form (an unclosed list is a run; nesting is not tracked): an attempt reads
#: no further than the next `[`, where the next key's list would start, so
#: keys that each open a list cost a line once, not once each.
_LIST = (
    rf"""\[(?P<listed>(?:{_BRACKET_MARK}"""
    rf"""|"(?:\\[^\r\n\[]|{_BRACKET_MARK}|[^"\\\r\n\[])*+(?:"|(?![^\r\n]))"""
    rf"""|'(?:{_BRACKET_MARK}|[^'\r\n\[])*+(?:'|(?![^\r\n]))|[^\]\["'\r\n])*+)\]"""
)
#: The value's extent (the extent rule): a member literal first; else a
#: quoted value or a list, its content the span when its tail delimits it
#: (``delimited``), else with the rest of its run; or a run to the first
#: blank. A block is ``_keyed_block_scalar``'s. What it reads is judged after
#: the match (``_exempt``), never by a lookahead.
#: A JSON member's literal (`true`, `false`, `null`, a number), a
#: placeholder, or ``_masked``'s stand-in, after a quoted key's `":` and
#: ending at the member (`,"` or a closing `}`/`]` then a blank, `,` or the
#: end): `{"password_set":true,"token":null}` is two literals, not a run.
#: Read before the list form, so a pass's own mark there (`[REDACTED]},<p`)
#: is the value alone, as the literal it replaced was (#3473); a quoted key
#: opens no string, so no quoted form starts where it does.
_MEMBER_LITERAL = (
    r"""(?:(?<=":)|(?<=": ))(?-i:true|false|null|-?+\d++(?:\.\d++)?+(?:[eE][-+]?+\d++)?+"""
    rf"""|{_PLACEHOLDER}|<>|X)"""
    r"""(?=[ \t]*+(?:,[ \t]*+"|[}\]]++(?:[\s,]|\Z)))"""
)
_EXTENT = (
    rf"(?P<secret>{_MEMBER_LITERAL}|(?:{_ESCAPED_QUOTED}|{_QUOTED}|{_LIST})"
    rf"(?:(?={_DELIMITING_TAIL})(?P<delimited>)|\S*+)|\S++)"
)
#: The exempt shapes a value is judged whole against (the exemption rule):
#: what every key exempts (a mark or placeholder, a reference, a status word),
#: and the shapes only some keys or a quoted value exempt.
_WHOLE_EXEMPT = re.compile(rf"(?:{_REFERENCE}|{_STATUS})", re.IGNORECASE)
_WHOLE_BRACKET_MARK = re.compile(_BRACKET_MARK)
_WHOLE_COUNT = re.compile(r"\d{1,5}")
#: `namespace/name`, each part two or more DNS-label characters (`n/a` is a
#: status, not a namespace).
_WHOLE_K8S_REF = re.compile(r"[a-z0-9][-a-z0-9]+/[a-z0-9][-.a-z0-9]+")
_ANY_CHAR = r"[^\r\n]"
_WHOLE_SPACED = re.compile(rf"{_OPENS}{_spaced(_ANY_CHAR)}", re.IGNORECASE)
_RUN_PUNCTUATION = ",;.)]}'\"`"
#: How many closers an exempt shape can end with (`${{ x }}`, `[REDACTED]`).
_SHAPE_CLOSERS = 2
#: A reader's value guard, as an empty group the judge reads.
_PATH_GUARD, _K8S_GUARD = "(?P<path_guard>)", "(?P<k8s_guard>)"
#: `=`, or `=>` before whitespace (`"password" => "x"`; a `>` glued to what
#: follows is the value's: `password=>x9` is the password `>x9`). A spaced
#: `==` is a comparison (`if password == "":`), not an assignment; a tight
#: `password==x` is a value that starts with `=`. Possessive, so `pwd =>
#: ${VAR}` cannot give back the `>` and read it as a value.
_ASSIGN = r"(?:=|[ \t]++=(?!=))(?:>(?=\s))?+[ \t]*+"
_COLON = r"[ \t]*+:[ \t]*+"
#: A quoted key's closing quote (`"password": x`, `'pwd' => x`).
_KEY_QUOTE = r"""["']?+"""
#: An escaped newline, tab or return (`"line one\npassword: …"` in a JSON log
#: field), or a percent-encoded byte (`%3Dsk-…`), before a token: a boundary,
#: as the character it encodes would be. Case-sensitive: `\N` escapes
#: nothing. Public: the log-line redactor's header names share it
#: (`infrastructure/logging/url_redaction.py`, #2865).
ESCAPED_CONTROL = r"(?-i:\\[ntr])"
ESCAPE_BOUNDARY = rf"(?<={ESCAPED_CONTROL})|(?<=%[0-9A-Fa-f]{{2}})"
#: A YAML block-scalar indicator (`|`, `>`, a chomping `-`/`+` and an
#: indentation digit, in either order), and what may end its line: a comment
#: (YAML's ` #`, whatever follows it) or the line's end. Read only after
#: `key:` (#2025): `--password | tee` and `token=>` are not blocks.
_BLOCK_INDICATOR = r"[|>](?:[-+][1-9]?|[1-9][-+]?)?"
#: Up to two node properties before the indicator, a tag or an anchor
#: (`password: !!binary |`, `password: &pw |`, `db_password: !vault |`),
#: each ended by blanks. A property is read to the next blank or `:`, so a
#: scan that tries every `:` reads each character once (`: !` glued to `:`
#: again and again would be re-read to the end of the run per `:`).
_NODE_PROPERTIES = r"(?:[!&][^\s:]*+[ \t]++){0,2}+"
_BLOCK_START = rf"{_NODE_PROPERTIES}{_BLOCK_INDICATOR}"
_BLOCK_LINE_REST = r"(?:[ \t]++#|[ \t]*+(?![^\r\n]))"
#: After `key:`, a block indicator is not the value (``_keyed_block_scalar``
#: reads the block), so `password: |` keeps its indicator and stays YAML.
_NOT_A_BLOCK_INDICATOR = rf"(?!{_BLOCK_START}{_BLOCK_LINE_REST})"


#: Where a suffix segment after a secret word starts (#3201): a run of `_`,
#: `-`, `#` (`__`, `_#`), then `[` or not; `.` before a digit; a digit; or a
#: lower-to-upper camel step, read case-sensitively. A glued same-case letter
#: starts another word (`tokenizer`, `imagePullSecrets`), and `.` before a
#: letter a path (`TokenService.java`). The refusal reads the run's last
#: character as its boundary.
_CAMEL_STEP = r"(?-i:(?<=[a-z])(?=[A-Z]))"
_SUFFIX_BOUNDARY = rf"(?:[_#-]|\[|\.(?=[0-9])|(?=[0-9])|{_CAMEL_STEP})"
#: A segment's body: letters and digits up to the next camel step, so each
#: hump of `ForTheProduction` is a segment.
_HUMP = r"(?=[A-Za-z0-9])(?-i:(?:[A-Z0-9]|[a-z](?![A-Z]))*+[a-z]?+)"
_SUFFIX_CHAR = r"(?:[A-Za-z0-9_#\[\]-]|\.(?=[0-9]))"
#: The longest suffix read; a key with a longer one is not read.
SUFFIX_CAP = 80
#: Each family's descriptive last segments: a key whose suffix ends in one
#: names something about the secret, not the secret (`secret_id_ttl`,
#: `secretKeyRef`). Closed lists, each entry needed by a negative line
#: (`test_every_closed_list_entry_is_needed_by_a_negative_line`). `id` only
#: for a token and `key` only for a password, never either for a secret or an
#: API key: Vault's `secretId` is a credential.
API_KEY_DESCRIPTIVE = "(?!)"  # none
PASSWORD_DESCRIPTIVE = "key|mode"
SECRET_DESCRIPTIVE = "ttl|ref|accessor|name|arn"
TOKEN_DESCRIPTIVE = "ttl|policies|type|file|id|count|limit|budget"
#: The lists of the words text does not read (``SECRET_KEY_WORDS``), each
#: entry needed by a negative key
#: (`test_every_extractor_list_entry_is_needed_by_a_negative_key`).
CREDENTIALS_DESCRIPTIVE = "file|path"
KEY_DESCRIPTIVE = "ref|name|arn|path|file"
#: A title's mark (``_BRACKET_MARK``'s words): a suffix's `[…]` holds no `_`,
#: so of the types only the one-word ones can stand there. A placeholder of
#: another one-word type (`<Person_…>`, `<user_1>`) glued after a secret word
#: becomes an index a second scrub reads: a named limit, which the disclosure
#: gate covers.
_MARK = rf"(?-i:(?:{_MARK_WORDS})\])"


def key_suffix(descriptive: str) -> str:
    """A suffix after a secret word that keeps the key a secret's (#3201):
    segments, each starting at a boundary and holding a camel hump
    (``_HUMP``), or letters and digits between `[` and `]` that are not a
    mark a title's scrub writes (``TITLE_MARKS``: `[path]`, `[password]`),
    unless the last is one of ``descriptive``; then any run of `_`/`-`, or
    that run alone (``PASSWORD__=``). Any number of segments is read, six
    and past (closed), up to ``SUFFIX_CAP`` characters; a longer suffix is
    not read, so neither is its key. The refusal reads ahead whatever the
    segments, then the body is read once (possessive), so a scan stays
    linear. The one key predicate: the grammar's suffix patterns, the
    sanitizer's dict keys and the config extractor's key rule all compose
    it, optional in the last two (the word alone is a key too)."""
    seg = (
        rf"(?:[_#-]*+\[(?!{_MARK})[A-Za-z0-9]++\]"
        rf"|(?:[_#-]++|\.(?=[0-9])|(?=[0-9])|{_CAMEL_STEP}){_HUMP})"
    )
    end = r"(?![A-Za-z0-9_#\[-])(?!\.[0-9])"
    return (
        rf"(?:(?!{_SUFFIX_CHAR}{{{SUFFIX_CAP + 1}}})"
        rf"(?![A-Za-z0-9_#.\[\]-]{{0,{SUFFIX_CAP}}}?{_SUFFIX_BOUNDARY}"
        rf"(?:{descriptive})\]?{end})(?>(?:{seg})++)[_-]*+|[_-]++)"
    )


def key_rule(words: Dict[str, Optional[str]]) -> "re.Pattern[str]":
    """One expression over a whole key: a word of ``words`` wherever it
    starts, then its suffix (``key_suffix`` with that word's descriptive
    list) or none, then the key's end; a word with no list (None) ends the
    key, or one `_`/`-` does, as text reads it. Case-insensitive but for the
    suffix's camel step; no words, no key. The config extractor's key rule
    and the sanitizer's dict keys (#3201)."""
    tails = {
        w: "[_-]?" if d is None else f"(?:{key_suffix(d)})?" for w, d in words.items()
    }
    return re.compile(
        "|".join(rf"(?:{word}){tails[word]}$" for word in words) or "(?!)",
        re.IGNORECASE,
    )


def _keys(keywords: str, after: str = r"[_-]?") -> Tuple[str, str, str]:
    """A family's keyword, as a bare key and as a compound key (see
    ``_keyed_secret``), then ``after``: main's optional `_`/`-`, or nothing
    for a suffix pattern's (``_suffixed_key``)."""
    key = rf"(?:{keywords})"
    bare = (
        rf"(?:(?={key})(?<![A-Za-z0-9_])"
        rf"{_opens_a_string('dq', 'sq', range(_OPENED_WORD + 1))}|(?<![A-Za-z0-9_])"
        rf"|{ESCAPE_BOUNDARY}){key}{after}"
    )
    compound = (
        rf"(?<=[A-Za-z0-9_])(?<!{ESCAPED_CONTROL})(?<!%[0-9A-Fa-f]{{2}})"
        rf"(?:(?={key}){_opens_a_string('dqc', 'sqc', range(1, _OPENED_WORD + 1))}|)"
        rf"{key}{after}"
    )
    return key, bare, compound


#: The longest word before a compound key that ``_opens_a_string`` reads
#: back to its quote (`"MYSQL_ROOT_PASSWORD=`), as ``_PLAIN_KEY`` bounds a key.
_OPENED_WORD = 32


def _opens_a_string(double: str, single: str, widths: range) -> str:
    """Empty group ``double`` (or ``single``) where the key's word starts
    right after `"` (or `'`), ``widths`` characters back, and is not closed
    by a quote: the key opens a string, whose rest is its value (``_QUOTED``).
    Else nothing matches."""

    def behind(quote: str) -> str:
        return "|".join(rf"(?<={quote}[\w.-]{{{n}}})" for n in widths)

    word = r"""(?=[^\s"'=:]*+(?!["']))"""
    return rf"""(?:(?:{behind('"')}){word}(?P<{double}>)|(?:{behind("'")}){word}(?P<{single}>))"""


def _suffixed_key(keywords: str, descriptive: str) -> str:
    """A suffix pattern's key (#3201): a bare or compound keyword, then its
    suffix (``key_suffix``, a run of `_`/`-` alone included: ``PASSWORD__=``).
    The empty ``numbered`` group marks a bare key whose
    suffix holds no letter (``password2``, ``password[0]``): it reads as the
    bare key does, a count included; any other takes the count guard
    (``_exempt_content``), as a compound key does (``token_count: 5123``)."""
    _key, bare, compound = _keys(keywords, after="")
    numbered = r"(?:(?![_#.\[\]0-9-]*+[A-Za-z])(?P<numbered>))?+"
    return rf"(?:{bare}{numbered}|{compound}){key_suffix(descriptive)}"


#: The groups the judge reads; a pattern's indices are read once
#: (``_judge_index``), a group it lacks as 0.
_JUDGE_GROUPS = ("delimited", "escaped", "quoted", "listed", "secret",
                 "counted", "numbered", "path_guard", "k8s_guard",
                 "opened")  # fmt: skip


#: ``_judge_index``'s reading of each pattern, by identity: a pattern's hash
#: reads its whole compiled program, on every call. The pattern is held, so
#: its id is not reused.
_JUDGE_INDEX: Dict[int, Tuple["re.Pattern[str]", Optional[Tuple[int, ...]]]] = {}


def _judge_index(pattern: "re.Pattern[str]") -> Optional[Tuple[int, ...]]:
    """``pattern``'s ``_JUDGE_GROUPS`` indices, or None when it holds no
    ``_EXTENT``. Each match is judged by index, not by name (#3272's cost)."""
    entry = _JUDGE_INDEX.get(id(pattern))
    if entry is not None and entry[0] is pattern:
        return entry[1]
    index = pattern.groupindex
    found = (
        tuple(index.get(name, 0) for name in _JUDGE_GROUPS)
        if "delimited" in index
        else None
    )
    _JUDGE_INDEX[id(pattern)] = (pattern, found)
    return found


def _span_of(match: "re.Match[str]", index: Tuple[int, ...]) -> Tuple[int, int]:
    """``_value_span`` by ``_judge_index``."""
    if match.start(index[0]) != -1:
        for group in index[1:4]:
            if group and match.start(group) != -1:
                return match.span(group)
    return match.span(index[4])


def _value_span(match: "re.Match[str]") -> Tuple[int, int]:
    """A keyed match's value (``_EXTENT``): a delimited quoted value's or
    list's content, else the whole extent, delimiters and run included."""
    index = _judge_index(match.re)
    return _span_of(match, index) if index else match.span("secret")


def _exempt_content(
    value: str, match: "re.Match[str]", quoted: bool, index: Tuple[int, ...]
) -> bool:
    """Whether ``value`` is, whole, an exempt shape (the exemption rule): a
    reference, a mark included, or a status word (``_WHOLE_EXEMPT``); empty
    (`""`, `''`, `[]`: nothing to read); quoted, one spaced expression; a
    count, for a compound key or a suffix holding a letter; a path under
    ``path_guard``; a `namespace/name` under ``k8s_guard``."""
    if not value:
        return True
    if _WHOLE_EXEMPT.fullmatch(value) or (quoted and _WHOLE_SPACED.fullmatch(value)):
        return True
    counted, numbered, path_guard, k8s_guard = index[5:9]
    if _WHOLE_COUNT.fullmatch(value):
        return bool(counted and match.start(counted) != -1) or bool(
            numbered and match.start(numbered) == -1
        )
    if path_guard and match.start(path_guard) != -1:
        return is_path(value)
    return bool(
        k8s_guard and match.start(k8s_guard) != -1 and _WHOLE_K8S_REF.fullmatch(value)
    )


def _elements(listed: str) -> List[Tuple[str, bool]]:
    """A list's elements, split at each `,` outside a quoted element, blanks
    stripped; a whole quoted one as its content, marked quoted. One read."""
    elements, start, quote, index = [], 0, "", 0
    while index < len(listed):
        char = listed[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ",":
            elements.append(listed[start:index])
            start = index + 1
        index += 1
    elements.append(listed[start:])
    read = []
    for element in (e.strip() for e in elements):
        whole = len(element) > 1 and element[0] == element[-1] and element[0] in "\"'"
        read.append((element[1:-1], True) if whole else (element, False))
    return read


def _exempt(match: "re.Match[str]", index: Optional[Tuple[int, ...]] = None) -> bool:
    """Whether a keyed match's value is exempt, judged on its whole content
    (the exemption rule, #3272): a delimited quoted value's content; a
    delimited list that is empty, a mark, or whose every element is exempt;
    else the extent, or the run without its trailing punctuation
    (``_RUN_PUNCTUATION``; `:`, `!` and `?` are not, so `no!` is read): the
    run less any trailing punctuation, or up to ``_SHAPE_CLOSERS`` of it when
    each is a `)`, `]` or `}` a shape ends with (`[REDACTED]"}`, `${X}],`)."""
    index = index or _judge_index(match.re)
    assert index is not None, "a pattern without _EXTENT is never judged"
    start, end = _span_of(match, index)
    value = match.string[start:end]
    if match.start(index[0]) == -1:
        return _exempt_run(value, match, False, index)
    if index[3] and match.start(index[3]) != -1:
        if not value.strip() or _WHOLE_BRACKET_MARK.fullmatch(
            match.string[start - 1 : end + 1]
        ):
            return True
        return all(
            _exempt_content(element, match, quoted, index)
            for element, quoted in _elements(value)
            if element or quoted
        )
    if index[9] and match.start(index[9]) != -1:
        return _exempt_run(value, match, True, index)
    return _exempt_content(value, match, True, index)


def _exempt_run(
    value: str, match: "re.Match[str]", quoted: bool, index: Tuple[int, ...]
) -> bool:
    """Whether a run is exempt: whole, or less its trailing punctuation
    (``_RUN_PUNCTUATION``), or with up to ``_SHAPE_CLOSERS`` of it when each
    is a `)`, `]` or `}` a shape ends with. An opened string's rest is judged
    so too, ``quoted``: it ends a sentence (`"api_key: missing."`)."""
    bare = value.rstrip(_RUN_PUNCTUATION)
    if bare == value:
        return bool(value) and _exempt_content(value, match, quoted, index)
    tail = value[len(bare) :]
    for take in range(_SHAPE_CLOSERS + 1):
        if take and tail[take - 1 : take] not in (")", "]", "}"):
            break
        if (bare or take) and _exempt_content(bare + tail[:take], match, quoted, index):
            return True
    return _exempt_content(value, match, quoted, index)


def _keyed_secret(
    keywords: str, value_guard: str = "", descriptive: Optional[str] = None
) -> str:
    """``key <separator> value``, for one family of secret-naming keys.

    The span is the VALUE (``_EXTENT``, ``_value_span``): the key stays in
    clear. A match whose value is exempt, judged whole after the match
    (``_exempt``), is no match. The spellings:

    1. A bare key with ``=``/``=>``, ``:`` (``key:value``, ``key : value``,
       ``key: value``), as a quoted key too (``"key": value``), optionally
       after `_`/`-` (``password_=``, main's spelling): any value but a
       status word or a reference, on the same line — or,
       after ``=`` with nothing after it, on the next (``_NEXT_LINE``; after
       ``:`` that is ``_keyed_on_next_line``'s).
    2. A compound key — ``db_password``, ``clientSecret``, ``PGPASSWORD``,
       ``xpassword``, a keyword glued to whatever precedes it — with the same
       separators (the empty ``counted`` group), and a value that is not a
       count either: that is how event counts print (``failed_password: 520`` survives,
       #654).
    3. A command-line flag (``--password value``): a value not shaped like a
       word (``_PROSE_VALUE``), and not a separator (`` : `` is spelling 1's).
       The empty ``flag`` group marks it: a match that took it stands only
       when the word holding the key starts with ``-`` (``_flag_in_a_word``,
       #2025), so ``--db-password x`` is a flag and the command names
       ``get-login-password`` and ``rotate-secret`` are not.

    After ``:`` a YAML block indicator is not a value (``password: |``):
    ``_keyed_block_scalar`` reads the block.

    "Bare" means not preceded by a letter, digit or underscore — or preceded
    by an escaped newline/tab/return or a percent-encoded byte — so
    ``X-Auth-Token``,
    ``spring.datasource.password`` and ``"…\\npassword: …"`` hold bare keys
    and ``failed_password`` a compound one.

    Given ``descriptive``, the suffix pattern's (#3201): spellings 1 and 2
    with a suffixed key (``_suffixed_key``); a flag takes no suffix.
    """
    key, bare, compound = _keys(keywords)
    separator = (
        rf"{_KEY_QUOTE}(?:{_ASSIGN}{_NEXT_LINE}|{_COLON}{_NOT_A_BLOCK_INDICATOR})"
    )
    if descriptive is not None:
        suffixed = _suffixed_key(keywords, descriptive)
        return rf"{suffixed}{separator}{value_guard}{_EXTENT}"
    return (
        rf"(?:{bare}{separator}|{compound}{separator}(?P<counted>)"
        rf"|(?<=-){key}(?P<flag>)[ \t]++(?![:=])(?-i:(?!{_PROSE_VALUE})))"
        rf"{value_guard}{_EXTENT}"
    )


def _keyed_on_next_line(
    keywords: str, value_guard: str = "", descriptive: Optional[str] = None
) -> str:
    """``key:`` ending its line, and the value starting the next — only when
    that line is indented deeper than the key's line, as a YAML block writes
    a value it continues (``password:`` then ``    hunter2``), and is not a
    comment, a key of its own or a list item. ``Enter password:`` then a log
    line, a status line or ``# filled in by CI``, is a prompt or an empty
    key, not a value.

    It matches, empty, at the start of the key's line, so the line's
    indentation is read; the value is the ``secret`` group, read inside the
    lookahead. Same keys, guards and value as ``_keyed_secret``, a suffixed
    key's given ``descriptive``.
    """
    _key, bare, compound = _keys(keywords)
    key = rf"(?:{bare}|{compound}(?P<counted>))"
    if descriptive is not None:
        key = _suffixed_key(keywords, descriptive)
    return (
        r"(?<![^\n])(?=(?P<indent>[ \t]*+)[^\r\n]*?"
        rf"{key}{_KEY_QUOTE}{_COLON}"
        rf"\r?\n(?P=indent)[ \t]++(?!#){_NOT_A_YAML_KEY_OR_ITEM}"
        rf"{value_guard}{_EXTENT})"
    )


#: Lines of only blanks, each followed by another line; a block body's
#: indentation: deeper than the key's line (``indent``), and for a list item's
#: key (`- password: |`, ``item``) deeper than the key itself, so the item's
#: sibling keys (`  user: bob`) are not its body; and a body line, not blank.
_BLANK_LINES = r"(?:\r?\n[ \t]*+(?=\r?\n))*+"
_DEEPER = r"(?P=indent)(?(item)[ \t]{2})[ \t]++"
_BODY_LINE = rf"\r?\n{_DEEPER}[^ \t\r\n][^\r\n]*+"


#: What a pass writes in a value's place: a placeholder (``<TYPE_digest>``)
#: or a mark (``_BRACKET_MARK``). Read by shape, so raw text of that shape is
#: one too (`<A_0>,`).
_WRITTEN = rf"(?:(?-i:<[A-Z][A-Z0-9_]*_[0-9a-f]+>)|{_BRACKET_MARK})"


def _keyed_block_scalar(keywords: str, descriptive: Optional[str] = None) -> str:
    """``key: |`` (or ``>``, with a chomping ``-``/``+`` and an indentation
    digit, after up to two node properties, a tag or an anchor, and with an
    optional comment): the value is the YAML block below it (#2025). The body
    is every following line indented deeper than the key's line — for a
    ``- key: |`` list item, deeper than the key itself; a run of blank lines
    belongs to it only when a deeper line follows the run, and it ends at the
    first other line or at the end of the text.
    An empty block (the indicator, then a sibling or the end) reads nothing.

    The span runs from the first body line's first non-blank character to the
    end of the last body line, so one placeholder stands at the first line's
    indentation, the text stays YAML, and a second pass reads a block whose
    whole body is a reference (``_REFERENCE``), or what a pass wrote
    followed by closing punctuation (``_WRITTEN``, by shape, as ``_merge``
    leaves a provider token's `"}`, #3224): exempt, so one pass is
    idempotent. Same keys as ``_keyed_secret``, after ``:`` only.

    Linear: the key line is matched atomically, committing to the first key
    whose indicator ends the line (after a ``#`` everything is comment), and
    every quantifier over the body is possessive. Whether the key is a list
    item's is decided there too, by the first body line's indentation (a body
    at the dash's own depth is read as the dash's), and never revisited: a
    second pass reading a placeholder body must not fall back to the dash's
    depth and take the item's siblings. The match consumes the body,
    so a scan resumes after it, and a key line inside a body (whose own block
    lies inside the outer one) is not read again. A suffixed key's, given
    ``descriptive`` (#3201).
    """
    _key, bare, compound = _keys(keywords)
    key = rf"(?:{bare}|{compound})"
    if descriptive is not None:
        key = _suffixed_key(keywords, descriptive)
    return (
        r"(?<![^\n])(?P<indent>[ \t]*+)"
        rf"(?>(?P<item>-[ \t](?=[^ \t]))?"
        rf"(?>[^\r\n]*?{key}{_KEY_QUOTE}{_COLON}"
        rf"{_BLOCK_START}{_BLOCK_LINE_REST})[^\r\n]*+"
        rf"{_BLANK_LINES}\r?\n{_DEEPER})"
        rf"(?!(?:{_REFERENCE}|{_WRITTEN}{_CLOSING}++)[ \t]*+(?![^\r\n])"
        rf"(?!{_BLANK_LINES}\r?\n{_DEEPER}[^ \t\r\n]))"
        rf"(?P<secret>[^ \t\r\n][^\r\n]*+(?:{_BLANK_LINES}{_BODY_LINE})*+)"
    )


# --- private keys ------------------------------------------------------------

_PEM_BEGIN = r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
_PEM_END = r"-----END[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
#: A whole block: its body never holds `-----`, so a BEGIN with no END ahead
#: costs only the run to the next `-----`, not the rest of the text.
_PEM_BLOCK = _PEM_BEGIN + r"(?:(?!-----)[\s\S])*+" + _PEM_END
#: A key block with no END line (a truncated paste): the BEGIN line and every
#: line after it that is still key material — a base64 line, a PEM header
#: (`Proc-Type:`/`DEK-Info:`), a blank line, the same run flattened onto one
#: line, or JSON-escaped `\n`s. It stops at the first line that is not, so the
#: log lines after a truncated key survive; bounding it by end of text would
#: redact every one of them. Possessive throughout: a line of spaces is read
#: once, never re-split between two `[ \t]*`.
_PEM_TRUNCATED_BODY = (
    r"(?:[ \t]++[A-Za-z0-9+/=]{16,}+"
    r"|(?:\\r)?\\n[A-Za-z0-9+/=]*+"
    r"|\r?\n[ \t]*+(?:(?:[A-Za-z0-9+/=]++|(?:Proc-Type|DEK-Info|Comment):[^\r\n]*+)"
    r"[ \t]*+)?(?=\r?\n|\Z))*+"
)

# --- the set -----------------------------------------------------------------

_I = re.IGNORECASE
#: A path, the whole value (`PWD=/home/app`, `pwd: ~/src`): the working
#: directory, not a password — as a title's scrub writes it too, its parts
#: marked (`PWD=[path][email]`, ``_sanitize_title_content``), so a scrubbed
#: title stays as it is. `pwd=/x$Q9!` is a password.
_PATH = r"(?:[/~]|~?(?-i:\[path\]))(?:[\w./@+-]|(?-i:\[[a-z][a-z0-9_]*\]))*+"
_WHOLE_PATH = re.compile(_PATH)


def is_path(value: str) -> bool:
    """Whether ``value``, whole, is a path as ``pwd``'s guard reads one: the
    config extractor and the sanitizer's dict keys spare `PWD=/home/app` too."""
    return _WHOLE_PATH.fullmatch(value) is not None


#: The spellings of a URL's `://` the URL shapes read (#3291, #3303): literal,
#: with both `/` escaped as JSON and a sed or regex write them (`:\/\/`), and
#: with the first escaped (`:\//`). They are the shapes' triggers too, so a
#: shape reads only a URL that triggered it, never one by another URL in the
#: text; the escaped ones start no key (``_KEY_TRIGGERS``). Not read on raw
#: text: `\u003a`, `\u002f`, `:/\/` and a nested `:\\/\\/` (the decoded
#: reading reads them in a literal it decodes). The URL rule:
#: ``docs/architecture/security/case-scoped-pii-redaction.md``, "URLs".
URL_SEPARATORS = ("://", ":\\/\\/", ":\\//")
#: What may be glued before a URL's scheme and stay in clear (`-https://`,
#: #3291): `CREDENTIAL_URL` reads past it, and the runbook gate's masking rule
#: finds the raw match from it.
URL_GLUE = "+.-"
#: A URL span's credential (``RedactionPattern.parts``), its escapes decoded:
#: after its first `//`, the userinfo to the last `@`, the user to its first
#: `:` and the password after it (none without a `:`).
_URL_PARTS = r"(?:.*?//)?(?P<user>[^:]*)(?::(?P<password>.*))?@(?!.*@)"
_URL_SEPARATOR = "(?:" + "|".join(map(re.escape, URL_SEPARATORS)) + ")"
_CREDENTIAL_SCHEMES = r"(?:postgres(?:ql)?|mysql|mariadb|mongodb|redis|rediss|amqps?)"
#: A userinfo character: not `@` or a blank, and not where a separator starts,
#: so a userinfo ends where the next URL begins and each start reads only to
#: the next (linear).
_USERINFO_CHAR = rf"(?:(?!{_URL_SEPARATOR})[^@\s])"
#: A URL's whole userinfo after its separator, to its last `@`: how
#: `DATABASE_URL` reads one, and how the runbook gate reads a masking regex's,
#: whose class can hold an `@` (`[^@/]`) another shape stops at (#3303).
URL_USERINFO = rf"(?:{_USERINFO_CHAR}*+@)++"
#: A `/` of a URL, as its separator spells one.
_URL_SLASH = r"\\?/"
#: What a runbook writes as a port: digits, or a reference (`${PORT}`,
#: `${PORT:-3000}`, `$PORT`, `$port`, `{port}`, `{{port}}`, `<port>`,
#: `%PORT%`), then a `/` or the `,` of a host list. A password never starts
#: with one; `$uperS3cret`, mixed case, is no reference.
_URL_PORT = (
    r"(?:[0-9]*+|\$\{[^\s{}]++\}|\$(?-i:[A-Z_][A-Z0-9_]*+|[a-z_][a-z0-9_]*+)"
    r"|\{\{[^\s{}]++\}\}|\{\w+\}|<\w+>|%\w+%)"
)
#: A MySQL-family client (#3175), as a command word's basename (`/usr/bin/mysql`,
#: `\nmysql` in a JSON string, a recipe's `@mysql`, `CMD=mysql`; not
#: `root@mysql`, `--name=mysql`, `mysql-client` or `/var/lib/mysql/x`).
#: Lower case, as commands are typed, except with `.exe` (`MYSQL.EXE`). A key
#: before `=` is a plain word, up to 32 characters (no fixed-width lookbehind
#: reads further).
_MYSQL_NAMES = (
    r"(?:mysql(?:dump|admin|import|check|show|slap|pump|binlog|sh|_upgrade)?"
    r"|mariadb(?:-?(?:dump|admin|import|check|show|slap|binlog|upgrade))?)"
)
_PLAIN_KEY = "|".join(rf"(?<=(?<![\w.-])[A-Za-z_]\w{{{n}}}=)" for n in range(32))
_MYSQL_CLIENT = (
    rf"(?=[mM])(?:(?<![\w.@=:-])|{ESCAPE_BOUNDARY}|(?<=(?<!\S)@)|(?<==)(?:{_PLAIN_KEY}))"
    rf"(?:{_MYSQL_NAMES}(?!\.)|(?i:{_MYSQL_NAMES}\.exe))(?![\w./-])"
)
#: Not where the next attempt starts (a client, an optional closing quote, a
#: blank or `\`-newline): no attempt reads past it, anywhere in a word.
_N = rf"""(?!{_MYSQL_CLIENT}["']?+(?=[ \t]|\\\r?\n))"""
_READ_VALUE = rf"""["']?+{_PLACEHOLDER}["']?+[,;.)\]}}]*+(?=\s|\\\r?\n|\Z)"""
#: One word of the command: a quoted argument, read whole, or a run to a
#: blank, a quote or `|`, `;`, `&` (not `2>&1`); `\` escapes the next character
#: (`\"` is no quote). Never a glued `-p…` unless placeholder-shaped: that
#: is the value, or, exempt, where the read ends. A quoted one is read past.
_COMMAND_WORD = (
    rf"""(?!-p(?!{_READ_VALUE}|\\\r?\n)\S)(?:"(?:\\{_N}[^\r\n]|{_N}[^"\\\r\n])*+"|'"""
    rf"""(?:{_N}[^'\r\n])*+'|{_N}(?:[^\s|;&"'\\]|\\{_N}[^\r\n]|(?<=>)&|&(?=>)))++"""
)
#: A `-p` value that is, whole, a port or a port mapping (`-p3306:3306/tcp`,
#: `-p127.0.0.1:80:80`, `-p1-1000`), as `docker run` and `nmap` write one.
_PORT = (
    r"(?:(?:\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:.]{2,45}\]):)?"
    r"\d{1,5}(?:[-,]\d{1,5})*(?::\d{1,5}(?:[-,]\d{1,5})*)?(?:/(?:tcp|udp))?"
)
_NOT_A_PORT = _not_the_whole_value(_PORT)


def _exempt_to(end: str, part: str) -> str:
    """A value that is, whole up to ``end`` (a quoted argument's or a list
    element's end, #3180), a port, a status word, a reference, or one spaced
    expression of ``part`` characters, its opener paired with its own closer
    (`$(cat /x)`, `{{ .Values.pw }}`, `${{ secrets.PW }}`)."""
    return rf"(?:{_PORT}|{_STATUS}|{_REFERENCE}|{_spaced(part)}){end}"


#: The value as ``_VALUE_BODY`` reads it, but its run is a shell word
#: (``_WORD_PART``): bare characters and whole quoted parts (`-pab'c d'e`,
#: `\"` ones in a JSON string, #3180), `\` read as a pair, so only an
#: unescaped `\` before a newline ends it (the continuation: `-pS3cret\`, then
#: `-pOther`), ending before `;`, `|` or `&` and a client. A quoted value or
#: argument (``argq``: `"-pS3cret"`, `\"-pS3cret\"` in a JSON string; `\` is
#: literal inside `'`) ends at its closing quote, and is exempt to there, only
#: where that quote and punctuation glued to it (`,;)]}`) end the word
#: (``_CLOSED``): a blank, a continuation or the end (`"-p3306"; mysql -pB`
#: keeps `3306`), `|` or `&` glued to a client's bare name (`"-pA"|mysql`),
#: and after a quoted argument a redirection that is not a placeholder
#: (`"-p${PW}"<dump.sql`, but `"-p${PW}"<x>` reads `${PW}"<x>`). Otherwise its
#: value runs on to the word's, `;` glued to anything included (`"-p3306";echo`
#: reads `3306";echo`, `"-ptrue";mysql` reads `true"`). Inside closed quotes
#: the blank-ended exemptions do not apply: `"-p3306 S3cret"` is read.
_CLOSED = rf"[,;)\]}}]*+(?=(?(argq)(?!{_PLACEHOLDER})[<>]|(?!))|(?:\s|\Z))"
_DQ, _SQ = r'\\[^\r\n]|[^"\\\r\n]', r"''|[^'\r\n]"
_ARGQ_PART = r"(?!(?P=argq))(?(argsq)[^\r\n]|(?:\\[^\r\n]|[^\\\r\n]))"
_Q = "(?(argq)(?P=argq)|(?P=quote))"
_QUOTED_PART = _ARGQ_PART.replace("(?P=argq)", _Q)
_WORD_PART = (
    rf"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*+"|'[^'\r\n]*+'"""
    r'|\\"(?:(?!\\")(?:\\[^\r\n]|[^\\\r\n]))*+\\"'
    rf"|(?![;|&](?!{_N}))[^\s\\]|\\(?:\S|(?!\r?\n)))"
)
_CLOSED_QUOTE = rf"""(?:"(?:{_DQ})*+"|'(?:\\[^\r\n]|[^'\\\r\n])*+')"""
_BARE_JUDGE = f"{_NOT_A_PORT}{_NOT_A_STATUS}{_NOT_A_REFERENCE}"
#: A word end, as the command reader reads one: at a continuation, or at `;`,
#: `|` or `&` before a client too.
_WORD_ENDS = (r"(?:\s|\Z)", rf"(?:\s|\\\r?\n|[;|&](?!{_N})|\Z)")


def _quoted_exempt(closed: str) -> str:
    """A quoted value exempt whole, its closing quote then ``closed``."""
    return rf"""(?:"{_exempt_to(f'"{closed}', _DQ)}|'{_exempt_to(f"'{closed}", _SQ)})"""


_COMMAND_VALUE = (
    (
        rf"(?!(?(argq){_exempt_to(f'(?P=argq){_CLOSED}', _ARGQ_PART)}"
        rf"|{_quoted_exempt(_CLOSED)}))"
        rf"(?:(?=(?(argq)(?:{_ARGQ_PART})*+(?P=argq)|{_CLOSED_QUOTE}))|{_BARE_JUDGE})"
        rf"{_VALUE_BODY}"
    )
    .replace(r"""(?P<quote>["'])?""", r"""(?P<quote>(?(argq)|["']))?""")
    .replace("(?P=quote)", _Q)
    .replace(r"\S", _WORD_PART)
    .replace(
        rf"(?:\\[^\r\n]|(?!{_Q})[^\\\r\n])++",
        rf"(?:{_QUOTED_PART})++(?:(?={_Q}{_CLOSED})|{_Q}{_WORD_PART}*+)",
    )
    .replace(f"(?(quote){_Q}{_QUOTED_END})", f"(?(quote)(?:{_Q}{_CLOSED})?)")
    .replace(*_WORD_ENDS)
)
#: The next glued `-p<password>`, after the command's other words: on its
#: line, or after one `\`-newline (between words or after `-p`), so a match
#: ends on the line after; a quoted `"-p…"` (a redirection glued to its
#: closing quote, or to punctuation after it, is read past), or `"-p"` glued to its value. The
#: first follows the client; each later one is read on from the last
#: (``_chained``), so every value is one span.
_REDIRECT_WORD = rf"""(?<=["',;)\]}}])(?=[<>]){_COMMAND_WORD}"""
_NEXT_WORD = rf"[ \t]++{_COMMAND_WORD}"
_FLAG_AFTER_WORDS = (
    rf"(?:[ \t]*+\\\r?\n[ \t]*+"
    rf"(?:{_COMMAND_WORD}(?:[ \t]++{_COMMAND_WORD})*?[ \t]++)??(?P<cont>)|[ \t]++)"
    rf"""(?:(?P<argq>\\?+(?:"|(?P<argsq>')))-p(?!(?P=argq))"""
    rf"""|(?P<cq>\\?+["'])-p(?P=cq)(?=\S)"""
    rf"|-p(?(cont)(?!\\\r?\n)|(?:\\\r?\n[ \t]*+(?!-)|(?!\\\r?\n)))){_COMMAND_VALUE}"
)
_MYSQL_NEXT_FLAG = rf"(?:{_REDIRECT_WORD})?(?:{_NEXT_WORD})*?{_FLAG_AFTER_WORDS}"
_MYSQL_PASSWORD_FLAG = rf"""{_MYSQL_CLIENT}["']?+{_MYSQL_NEXT_FLAG}"""
#: The pieces ``_reads_on`` steps, the reader's client, and a start ``_N``
#: does not stop at (a client, a quote, `<` or `>`): compiled at first use.
_REDIRECT_RE, _NEXT_WORD_RE, _AFTER_WORDS_RE, _CLIENT_HEAD_RE, _UNSTOPPED_RE = (
    _Deferred(piece, 0)
    for piece in (_REDIRECT_WORD, _NEXT_WORD, _FLAG_AFTER_WORDS)
    + (rf"""{_MYSQL_CLIENT}["']?+""", rf"""{_MYSQL_CLIENT}["'](?=[<>])""")
)
_Dead = Optional[Set[int]]


def _reads_on(text: str, at: int, end: int, dead: Set[int]) -> bool:
    """False only where ``_MYSQL_NEXT_FLAG`` cannot match at ``at``, to ``end``.
    Its words are possessive: from a boundary the walk is one fixed run of
    boundaries, and whether the flag follows one depends on the text alone. A
    failed walk adds those it passed to ``dead``, where a later walk stops, so
    no start ``_N`` lets through re-reads the line (#3355). True is a maybe."""
    redirect = _REDIRECT_RE.match(text, at, end)
    for start in (redirect.end(), at) if redirect else (at,):
        path = []
        while start not in dead:
            if _AFTER_WORDS_RE.match(text, start, end):
                return True
            path.append(start)
            word = _NEXT_WORD_RE.match(text, start, end)
            if word is None:
                break
            start = word.end()
        dead.update(path)
    return False


def _walk_memo(pattern: RedactionPattern, text: str, hits: List[int]) -> _Dead:
    """A ``dead`` set for ``_reads_on``, when ``pattern`` chains the client
    reader and one of ``hits`` is a start ``_N`` does not stop at."""
    reader = pattern.then is not None and pattern.then.pattern == _MYSQL_NEXT_FLAG
    if reader and any(_UNSTOPPED_RE.match(text, h) for h in hits):
        return set()
    return None


#: The same client's `-p<password>` in a one-line argument list (#3180): a JSON
#: or single-quoted array, or a YAML flow sequence (`["mysql", "-pS3cret"]`,
#: `[mysql, -pS3cret]`). Its elements are `"` strings (`\` escapes), `'`
#: strings (`''` is a quote) or flow scalars, joined by ``_LIST_SEPARATOR``;
#: an element holding a client before a separator is where the next attempt
#: starts (``_LN``). The value is the element's content after `-p`, blanks
#: included, and its exemptions end at the element's end.
_LIST_SEPARATOR = r"[ \t]*+,[ \t]*+"
_BARE_END = r"[ \t]*+(?:[,\[\]{}]|(?![^\r\n]))"
_LIST_END = rf"""["']?+{_BARE_END}"""
_LN = rf"""(?!{_MYSQL_CLIENT}["']?+{_LIST_SEPARATOR})"""
_BARE = r"[^\s,\[\]{}]++"
#: A bare value's exemption reads a mark whole (#3355): a pass's mark in
#: `-p$(mysql -p'[REDACTED]')` is not the list's bracket.
_BARE_PART = rf"(?:{_BRACKET_MARK}|[^,\[\]\r\n])"
#: The flag's judges of a `-p` element's value, per quote kind: the value
#: exempt whole to its element's end (#3480).
_LIST_EXEMPT_DQ, _LIST_EXEMPT_SQ, _LIST_EXEMPT_BARE = (
    _exempt_to('"', _DQ),
    _exempt_to("'(?!')", _SQ),
    _exempt_to(_BARE_END, _BARE_PART),
)
#: An element the walk steps over: not a `-p` value the flag reads (#3480).
_LIST_ELEMENT = (
    rf"""(?!(?:"-p(?!{_PLACEHOLDER}{_LIST_END}|{_LIST_EXEMPT_DQ})"""
    rf"""|'-p(?!{_PLACEHOLDER}{_LIST_END}|{_LIST_EXEMPT_SQ})"""
    rf"""|-p(?!{_PLACEHOLDER}{_LIST_END}|{_LIST_EXEMPT_BARE}))[^\s"',\]])"""
    rf"""(?:"(?:{_LN}(?:{_DQ}))*+"|'(?:{_LN}(?:{_SQ}))*+'"""
    rf"""|{_LN}[^\s,"'\[\]{{}}](?:{_LN}[^,\[\]{{}}\r\n])*+)"""
)
_LIST_NEXT_FLAG = (
    rf"""(?:{_LIST_SEPARATOR}{_LIST_ELEMENT})*?{_LIST_SEPARATOR}"""
    rf"""(?:(?P<dq>")|(?P<sq>'))?+-p(?!(?(dq){_LIST_EXEMPT_DQ}"""
    rf"""|(?(sq){_LIST_EXEMPT_SQ}|{_LIST_EXEMPT_BARE})))"""
    rf"(?P<secret>(?(dq)(?:{_DQ})++|(?(sq)(?:{_SQ})++"
    rf"""|[ \t]*+{_BARE}(?:[ \t]++{_BARE})*+)))(?(dq)"|(?(sq)'))"""
)
#: The open readers (#3355), each its strict reader's source with swaps
#: made (``_swapped``). A line with an unpaired quote, or a redirect glued to
#: a quote, has two parses, and the strict readers take one. The open ones
#: end a word at every attempt start (a client's quote glued to `<` or `>`
#: too: `mysql"<dump.sql`), read an unpaired quote as a run character
#: (`mysql "x -pS3cret`), step over a glued `-p` whose value the judge
#: exempts (`mysql -p3306 -pS3cret`), and read a list element opening with an
#: unpaired quote as a bare one (`[mysql, -u, "root, -pS3cret]`).
_N_OPEN = rf"""(?!{_MYSQL_CLIENT}(?:["']?+(?=[ \t]|\\\r?\n)|["'](?=[<>])))"""
_UNPAIRED_QUOTE = rf"""(?:"(?!(?:{_DQ})*+")|'(?![^'\r\n]*+'))"""
_BARE_CLOSED = r"[,;)\]}]*+(?=(?:\s|\Z))"  # ``_CLOSED`` with no ``argq``
_BARE_GUARD = (
    rf"(?!{_quoted_exempt(_BARE_CLOSED)})(?:(?={_CLOSED_QUOTE})|{_BARE_JUDGE})"
)
#: A bare `-p` value that is one spaced expression and a glued tail
#: (`-p$(cat /x)S3cret`), read by the open reader where reading it cannot move
#: its walk: no quote, `\` or second opening in it, its expression on one line,
#: and its word ending as a value's does. The judge exempts `-p$(cat /x)` whole.
_SPACED_TAIL = (
    _OPENS
    + _spaced(rf"""{_N}(?!\$\(|\{{\{{)[^\r\n"'\\]""")
    + rf"(?!{_CLOSING}*+{_WORD_ENDS[1]})"
    + rf"""(?:(?![;|&](?!{_N}))(?!\$\(|\{{\{{)[^\s"'\\])++(?={_WORD_ENDS[1]})"""
)
_OPEN_COMMAND = (
    (
        rf"(?!-p(?!{_READ_VALUE}|\\\r?\n)\S)",
        rf"(?!-p(?!{_READ_VALUE}|\\\r?\n|(?!{_BARE_GUARD.replace(*_WORD_ENDS)}))\S)",
    ),
    (rf"""|{_N}(?:[^\s|;&"'\\]""", rf"""|{_UNPAIRED_QUOTE}|{_N}(?:[^\s|;&"'\\]"""),
    # the value's judge (the step-over guard's reads `)|`), no closed list in it
    (_CLOSED_QUOTE + "))|", _CLOSED_QUOTE + rf"))|(?={_SPACED_TAIL})|"),
    ("|" + _WORD_PART + "++)))", rf"|{_SPACED_TAIL}|" + _WORD_PART + "++)))"),
    (_N, _N_OPEN),
)
_OPEN_LIST = (
    (
        rf"""|{_LN}[^\s,"'\[\]{{}}]""",
        rf"""|{_LN}(?:[^\s,"'\[\]{{}}]|"(?!(?:{_DQ})*+")|'(?!(?:{_SQ})*+'))""",
    ),
)


def _swapped(expression: str, swaps: Tuple[Tuple[str, str], ...]) -> str:
    """``expression``, a strict reader's, with each of ``swaps`` made, so no
    reader's source is written twice."""
    for strict, opened in swaps:
        if strict not in expression:
            raise ValueError(f"an open reader's swap reads nothing: {strict[:40]!r}")
        expression = expression.replace(strict, opened)
    return expression


def _pattern(
    entity_type: str,
    expression: str,
    flags: int,
    triggers: Tuple[str, ...],
    scope: str = "token",
    hint: Optional[str] = None,
    names_a_value: bool = False,
    then: Optional[str] = None,
    suffix: bool = False,
    keyless: bool = False,
    added: int = 0,
    prefix: Optional[str] = None,
    parts: Optional[str] = None,
    last: bool = False,
) -> RedactionPattern:
    return RedactionPattern(
        entity_type,
        (_Deferred if suffix or added else re.compile)(expression, flags),
        triggers,
        scope,
        re.compile(hint) if hint else None,
        names_a_value,
        re.compile(then, flags) if then else None,
        suffix,
        keyless,
        added,
        prefix,
        re.compile(parts, re.DOTALL) if parts else None,
        last,
    )


def _keyed(
    entity_type: str,
    keywords: str,
    triggers: Tuple[str, ...],
    value_guard: str = "",
    descriptive: Optional[str] = "(?!)",
    added: int = 0,
) -> Tuple[RedactionPattern, ...]:
    """A family of secret-naming keys, case-insensitive: its value on the
    key's line (``_keyed_secret``), its value on the next line after ``key:``
    (``_keyed_on_next_line``), and the YAML block after ``key: |``
    (``_keyed_block_scalar``). ``triggers`` must each be the start of a
    keyword (every keyword starts with one): the first starts at a trigger,
    the other two at the start of a line holding one.

    Then the same three for a key with a suffix (#3201), unless its last
    segment is one of ``descriptive``: separate patterns, after main's (which
    win a tie), so what main's read is never narrowed (``suffix``,
    ``find_redaction_spans``). With ``descriptive`` None the key ends at its
    word: no suffix is read. An ``added`` family's patterns are marked with
    its place in the table (``RedactionPattern.added``)."""
    return tuple(
        _pattern(
            entity_type,
            expression,
            _I,
            triggers,
            scope=scope,
            names_a_value=True,
            suffix=suffixed is not None,
            added=added,
        )
        for suffixed in ((None,) if descriptive is None else (None, descriptive))
        for expression, scope in (
            (_keyed_secret(keywords, value_guard, suffixed), "keyed"),
            (_keyed_on_next_line(keywords, value_guard, suffixed), "line"),
            (_keyed_block_scalar(keywords, suffixed), "block"),
        )
    )


class TextFamily(NamedTuple):
    """A text family (``_keyed``): its entity type, triggers and value guard,
    and whether the word table ``added`` it to main's reading (#3276): its
    patterns are read last (``RedactionPattern.added``)."""

    entity_type: str
    triggers: Tuple[str, ...]
    guard: str
    added: bool = False


#: A reader's value guard: any value, not a path (``is_path``), or (text
#: only) not a Kubernetes `namespace/name`.
ANY, NOT_A_PATH, NOT_A_K8S_REF = "any", "path", "k8s-ref"
_TEXT_GUARDS = {ANY: "", NOT_A_PATH: _PATH_GUARD, NOT_A_K8S_REF: _K8S_GUARD}


class KeyWord(NamedTuple):
    """A secret key word and main's policy for it in each reader (#3276);
    None where a reader does not read it. ``word`` and its ``descriptive``
    last segments, as every reader that reads it reads them (``key_rule``);
    its ``text`` family; the config ``extractor``'s value guard; the dict
    keys' ``placeholder``, their key rule's value guard (``rule``) and the
    whole ``tokens`` they read whatever the value (#654). A word with no
    ``descriptive`` list takes no suffix in any reader: its key ends at it."""

    word: Optional[str]
    descriptive: Optional[str]
    text: Optional[TextFamily]
    extractor: Optional[str]
    placeholder: str
    rule: Optional[str]
    tokens: Tuple[str, ...] = ()


_PW, _SEC, _TOK, _KEY = PLACEHOLDERS = (
    "[PASSWORD_REDACTED]", "[SECRET_REDACTED]", "[TOKEN_REDACTED]", "[KEY_REDACTED]"
)  # fmt: skip
#: The variables named `*AUTH` whose value is documented as a password
#: (#3494): redis-cli's, Hyperf's, and Consul's and Nomad's `user:password`.
#: A list, not the suffix: `PG_AUTH=md5` names a method.
_AUTH_VARIABLES = ("REDISCLI_AUTH", "REDIS_AUTH", "CONSUL_HTTP_AUTH", "NOMAD_HTTP_AUTH")
#: Every word of the keyed text families, the config extractor's key rule
#: and the dict keys, with each reader's entry (the token shapes, `Basic`,
#: `Bearer` and the AWS pattern read on their own). `pwd`
#: is also the working directory (`PWD=/home/app`): a path is not its
#: password, though the dict keys read the whole token `pwd` whatever its
#: value. A secret or a token named `namespace/name` is a Kubernetes object,
#: not its value (`Secret: monitoring/grafana-admin not found`). The dict
#: keys read every key holding the token `key` (#654).
SECRET_KEY_WORDS: Tuple[KeyWord, ...] = (
    KeyWord(r"api[_-]?key", API_KEY_DESCRIPTIVE, TextFamily("API_KEY", ("api",), ANY),
            ANY, _KEY, ANY, ("apikey",)),
    KeyWord("password|passwd|passphrase", PASSWORD_DESCRIPTIVE,
            TextFamily("PASSWORD", ("pass",), ANY), ANY, _PW, ANY, ("password", "passwd")),
    KeyWord("(?-i:(?<=[A-Z0-9]_)PASS)|passcode", None,
            TextFamily("PASSWORD", ("pass",), ANY, added=True), ANY, _PW, ANY),
    KeyWord("(?-i:" + "|".join(_AUTH_VARIABLES) + ")", None,
            TextFamily("PASSWORD", tuple(map(str.lower, _AUTH_VARIABLES)), ANY, added=True),
            ANY, _PW, ANY),
    KeyWord("pwd", PASSWORD_DESCRIPTIVE, TextFamily("PASSWORD", ("pwd",), NOT_A_PATH),
            NOT_A_PATH, _PW, NOT_A_PATH, ("pwd",)),
    KeyWord(r"secret(?:[_-]?key)?", SECRET_DESCRIPTIVE,
            TextFamily("SECRET", ("secret",), NOT_A_K8S_REF), ANY, _SEC, ANY,
            ("secret", "apisecret", "secretkey", "secretaccesskey")),
    KeyWord("token", TOKEN_DESCRIPTIVE, TextFamily("TOKEN", ("token",), NOT_A_K8S_REF),
            ANY, _TOK, ANY, ("token", "accesstoken", "authtoken")),
    KeyWord("credentials?", CREDENTIALS_DESCRIPTIVE, None, ANY, _KEY, ANY),
    KeyWord(r"(?:access|private|signing|encryption)[_-]?key", KEY_DESCRIPTIVE, None,
            ANY, _KEY, ANY, ("accesskey", "privatekey")),
    KeyWord(None, None, None, None, _KEY, None, ("key",)),
)  # fmt: skip
if any(
    (w.text and w.text.guard not in _TEXT_GUARDS)
    or {w.extractor, w.rule} - {None, ANY, NOT_A_PATH}
    for w in SECRET_KEY_WORDS
):
    raise ValueError("SECRET_KEY_WORDS: a value guard its reader does not read")


def key_words(
    guard: str, placeholder: Optional[str] = None, added: Optional[bool] = None
) -> Dict[str, Optional[str]]:
    """The words a key rule reads under the value ``guard``, each with its
    descriptive list: the config extractor's rule, or the dict keys' rule
    under ``placeholder``; with ``added``, only the words the table adds
    (True) or only the others (False). A word the table adds decides only a
    key no other word reads (#3276)."""
    return {
        w.word: w.descriptive
        for w in SECRET_KEY_WORDS
        if (w.extractor if placeholder is None else w.rule) == guard
        and placeholder in (None, w.placeholder)
        and added in (None, bool(w.text and w.text.added))
    }


def key_tokens(placeholder: str) -> FrozenSet[str]:
    """The whole tokens the dict keys read under ``placeholder``."""
    return frozenset(
        t for w in SECRET_KEY_WORDS if w.placeholder == placeholder for t in w.tokens
    )


def text_families() -> Dict[Tuple[TextFamily, Optional[str]], Tuple[str, ...]]:
    """Each family text reads and its descriptive list, in table order: its
    words."""
    families: Dict[Tuple[TextFamily, Optional[str]], List[str]] = {}
    for w in SECRET_KEY_WORDS:
        if w.text:
            families.setdefault((w.text, w.descriptive), []).append(w.word)
    return {f: tuple(words) for f, words in families.items()}


_EMITTED: List[Tuple[TextFamily, Optional[str]]] = []


def _keyed_families(
    *entity_types: str, added: bool = False
) -> Iterator[RedactionPattern]:
    """The keyed families of ``entity_types`` the table ``added`` or not, in
    table order (``_keyed``)."""
    for n, ((family, descriptive), words) in enumerate(text_families().items(), 1):
        if family.entity_type in entity_types and family.added == added:
            _EMITTED.append((family, descriptive))
            yield from _keyed(
                family.entity_type,
                "|".join(words),
                family.triggers,
                _TEXT_GUARDS[family.guard],
                descriptive,
                n if family.added else 0,
            )


#: A SQL user statement's password literal (#3495). Each word starts at a
#: boundary (``_SQL_B``). A statement runs from its head to its password
#: clause on one line, over at most ``_SQL_REACH`` characters or whole quoted
#: names (``_SQL_GAP``: `'db-password'@'%'` and `'a;b'` are names, never a
#: clause or the statement's end), so a line of heads costs its length times
#: the reach, never its square. The literal (``_SQL_LITERAL``) is `'…'` (`''`
#: a pair, `\'` one when a quote follows on the line; an `E` or `N` prefix,
#: either case), `$tag$…$tag$` holding no `$` (``_SQL_DOLLAR``: the next
#: head's `$` ends a body, so an unclosed one never scans past it), or, after
#: `BY`, `AS`, `REPLACE` or `=`, `"…"` (MySQL, Oracle), exempt whole by the
#: keyed judge's rule for a quoted value: a reference, a mark, a status word
#: or one spaced expression whose opening is a reference's (``_OPENS``). No
#: port: `'12345'` is a password.
_SQL_B = rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})"
_SQL_REACH = 400
_SQL_NAME = r"""(?:'[^'\r\n]*+'|"[^"\r\n]*+"|`[^`\r\n]*+`)"""
_SQL_GAP = (
    rf"""(?![A-Za-z0-9_])(?:[^;'"`\r\n]|{_SQL_NAME}){{0,{_SQL_REACH}}}?{_SQL_B}"""
)
_SQL_USER_HEAD = (
    r"(?:alter|create)[ \t]++(?:or[ \t]++replace[ \t]++)?(?:user|role|login|group)"
)
_SQL_ACCOUNT = rf"""(?:{_SQL_NAME}|[^\s=;'"`@]++)"""
#: A plugin whose `AS` or `USING` string is a hash, never a DN or a service.
_SQL_HASHED = (
    r"""['"`]?+(?:mysql_native_password|caching_sha2_password|sha256_password"""
    r"""|ed25519)['"`]?+"""
)
_SQL_BY = r"by(?:[ \t]++(?:password|values))?"
#: `IDENTIFIED BY [PASSWORD|VALUES]` or `AS`; `IDENTIFIED WITH <plugin> BY`,
#: the plugin bare or quoted; `IDENTIFIED WITH <hash plugin> AS`; and
#: MariaDB's `IDENTIFIED VIA <hash plugin> USING` or `VIA … USING PASSWORD(`.
_SQL_IDENTIFIED = (
    rf"""identified[ \t]++(?:{_SQL_BY}|as|with[ \t]++(?:{_SQL_HASHED}[ \t]++as"""
    rf"""|(?:\w++|'\w++'|"\w++"|`\w++`)[ \t]++{_SQL_BY})"""
    rf"|via[ \t]++(?:{_SQL_HASHED}[ \t]++using"
    r"|\w++[ \t]++using[ \t]++password[ \t]*+\())"
)
#: Where a statement can be: its first word and a blank, or `identified` and
#: one (`GRANT` needs it). A stand-in holds no blank, so the raw text holds
#: one wherever a view of it does (``_last_read``); a key such as `offset`,
#: `dataset` or `created_at` holds none.
_SQL_WORDS = ("alter", "create", "identified", "set")
_SQL_TRIGGERS = tuple(word + blank for word in _SQL_WORDS for blank in " \t")
#: Where the runbook gate reads a statement (``sql_shaped``): its head in
#: capitals, right after a backtick or a double quote, or first on its line
#: (up to eight blanks in) when the line ends with `;`.
_SQL_SHAPED = (
    r"(?=(?:alter|create|grant|set)[ \t])"
    r'(?:(?=(?-i:ALTER|CREATE|GRANT|SET)[ \t])|(?<=[`"])|(?:(?<![^\n])'
    + "".join(rf"|(?<=\n[ \t]{{{k}}})" for k in range(1, 9))
    + r")(?=[^\r\n]*?;[ \t]*+(?:\r?\n|\Z)))"
)


_SQL_TAG = r"\$(?P=tag)\$"  # a dollar-quoted literal's closing tag
_SQL_DOLLAR = r"[^$\r\n]"  # a character of its body
#: A template's slot: `{name}`, `{}`, `@@NAME@@`, `%NAME%`.
_SQL_TEMPLATE = r"(?:\{\w*+\}|@@\w++@@|%\w++%)"


def _sql_exempt(quote: str, part: str) -> str:
    spaced = _OPENS + _spaced(part)
    return rf"(?:{_STATUS}|{_REFERENCE}|{_PLACEHOLDER}|{_SQL_TEMPLATE}|{spaced}){quote}"


_SQL_LITERAL = (
    rf"""[ \t]*+(?:(?P<dq>")(?!{_sql_exempt('"', _DQ)})"""
    rf"""|(?P<dl>\$(?P<tag>[A-Za-z_]*+)\$)(?!{_sql_exempt(_SQL_TAG, _SQL_DOLLAR)})"""
    rf"""|[EeNn]?+'(?!{_sql_exempt("'", _SQ)}))"""
    rf"""(?P<secret>(?(dq)(?:{_DQ})++|(?(dl){_SQL_DOLLAR}++"""
    r"""|(?:''|\\'(?=[^'\r\n]*+')|[^'\r\n])++)))"""
    rf"""(?(dq)"|(?(dl){_SQL_TAG}|'))"""
)


def _sql_patterns(shaped: str) -> Tuple[RedactionPattern, ...]:
    """A SQL user statement's password, its literal or Oracle's identifier,
    its head where ``shaped`` holds: read ``last`` and ``keyless``, so a
    statement word starts no key and no other reading sees a span of it."""
    return (
        # `ALTER|CREATE USER|ROLE|LOGIN|GROUP … [ENCRYPTED] PASSWORD [=] '<pw>'`,
        # `… IDENTIFIED … BY|AS '<pw>' [REPLACE '<old>']`, `GRANT …
        # IDENTIFIED … BY '<pw>'`, and `SET PASSWORD FOR <user> = '<pw>'` or
        # `= PASSWORD('<pw>')`; the literal's content is the span. A hash is
        # read too (`md5…`, a SCRAM verifier, `AS '<hash>'`, `BY VALUES`, `BY
        # PASSWORD '*…'`): each authenticates or is open to offline guessing.
        _pattern(
            "PASSWORD",
            rf"{_SQL_B}{shaped}(?:{_SQL_USER_HEAD}{_SQL_GAP}"
            r"(?:(?:(?:un)?encrypted[ \t]++)?password(?:[ \t]*+=)?(?![ \t]*+\")"
            rf"|{_SQL_IDENTIFIED}|replace)"
            rf"|grant{_SQL_GAP}{_SQL_IDENTIFIED}"
            rf"|set[ \t]++password[ \t]++for[ \t]++{_SQL_ACCOUNT}(?:@{_SQL_ACCOUNT})?+"
            r"[ \t]*+=(?:[ \t]*+password[ \t]*+\()?)"
            rf"{_SQL_LITERAL}",
            _I,
            _SQL_TRIGGERS,
            scope="text",
            keyless=True,
            last=True,
        ),
        # Oracle's unquoted form, `ALTER|CREATE USER|ROLE … IDENTIFIED BY
        # <pw>`: an identifier, so a reference or a mark (`&pw`, `:pw`,
        # `<password>`, `[REDACTED]`) never starts one.
        _pattern(
            "PASSWORD",
            rf"{_SQL_B}{shaped}(?:alter|create)[ \t]++(?:user|role){_SQL_GAP}"
            r"identified[ \t]++by[ \t]++(?!(?:values|password)(?![A-Za-z0-9_$#]))"
            r"(?P<secret>[A-Za-z][A-Za-z0-9_$#]*+)",
            _I,
            _SQL_TRIGGERS,
            scope="text",
            keyless=True,
            last=True,
        ),
    )


_SQL_PATTERNS = _sql_patterns("")
_SQL_SHAPED_PATTERNS = dict(zip(map(id, _SQL_PATTERNS), _sql_patterns(_SQL_SHAPED)))


def sql_shaped(pattern: RedactionPattern) -> RedactionPattern:
    """``pattern`` as the runbook gate reads it: a SQL statement's password
    only where its statement is written as SQL (``_SQL_SHAPED``), so prose
    naming accounts `identified by` something is no credential (#3495)."""
    return _SQL_SHAPED_PATTERNS.get(id(pattern), pattern)


#: The secret-detection pattern set. Order is the tie-break when two patterns
#: claim the same span (see ``find_redaction_spans``), so the more specific
#: come first.
SECRET_PATTERNS: Tuple[RedactionPattern, ...] = (
    # Private keys: a whole block, else a truncated one (no END line).
    _pattern(
        "PRIVATE_KEY",
        _PEM_BLOCK,
        _I,
        ("private key",),
        scope="text",
    ),
    _pattern(
        "PRIVATE_KEY",
        _PEM_BEGIN + _PEM_TRUNCATED_BODY,
        _I,
        ("private key",),
        scope="text",
    ),
    # A connection URL's scheme, separator and userinfo, to its LAST `@`
    # before a blank or the next URL: a password holding a raw `@` and `/`
    # (`p@ss/w0rd`) is read whole, and the host after it stays in clear
    # (#3303), so an empty host (a socket) is read too.
    _pattern(
        "DATABASE_URL",
        rf"{_CREDENTIAL_SCHEMES}(?:\+[A-Za-z0-9]+)?{_URL_SEPARATOR}" + URL_USERINFO,
        _I,
        URL_SEPARATORS,
        parts=_URL_PARTS,
    ),
    # Any other URL that carries `user:password@`. (A former "docker registry
    # credentials" pattern `email@host.tld:token` was removed in #654 — it
    # false-matched any `user@host.tld:port` in logs/connection strings. This
    # one needs the `scheme://` and the `:password`.)
    # A scheme starts a run of scheme characters, or follows a glued run of
    # `+`, `.` and `-` (`-https://`, #3291) that stays in clear (the `secret`
    # group): one start per run, so linear. Not after a digit (`1https://`,
    # `1-https://`): skipping digits would cut a `%0A` before the scheme.
    # Its userinfo (#3303): a user, which may be empty, and `:` and a password
    # to the last `@` of a run with no `/`, `?` or `#`; or a password holding
    # `/`, read to the first `@`, which neither starts with a port and a `/`
    # (`localhost:3000/@vite`) nor follows a user opening a bracket: an IPv6
    # literal (`[::1]:3000/@vite`) or a mark a pass writes, whose `:` is no
    # password's (`[REDACTED:AWS_ACCESS_KEY]:123/x@h`), so a second pass
    # reads nothing new. The host after it stays in clear.
    _pattern(
        "CREDENTIAL_URL",
        rf"(?:(?<![A-Za-z0-9{URL_GLUE}])|{ESCAPE_BOUNDARY})[{URL_GLUE}]*+"
        rf"(?P<secret>[A-Za-z][A-Za-z0-9+.-]*+{_URL_SEPARATOR}"
        r"(?:[^\s:/?#@]*+:[^\s/?#@]++@(?:[^\s/?#@]*+@)*+"
        rf"|(?!\[)[^\s:/?#@]*+:(?!{_URL_PORT}(?:{_URL_SLASH}|,))"
        rf"(?:(?!{_URL_SEPARATOR})[^\s?#@])+@))",
        _I,
        URL_SEPARATORS,
        parts=_URL_PARTS,
    ),
    # Provider tokens with a fixed prefix.
    _pattern(
        "GITHUB_TOKEN",
        rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})"
        r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
        0,
        ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
        prefix=r"gh[pousr]_|github_pat_",
    ),
    _pattern(
        "SLACK_TOKEN",
        rf"(?:(?<![A-Za-z0-9_-])|{ESCAPE_BOUNDARY})"
        r"(?:xox[a-z]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Za-z0-9-]{10,})",
        0,
        ("xox", "xapp-"),
        prefix=r"xox[a-z]-|xapp-",
    ),
    # GitLab personal, impersonation, project and group access tokens: the
    # `glpat-` prefix (docs.gitlab.com/security/tokens/#token-prefixes), and
    # a 20-character token (docs.gitlab.com/user/profile/personal_access_tokens/),
    # longer when routable. GitLab's other prefixes document no shape.
    _pattern(
        "GITLAB_TOKEN",
        rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})glpat-[0-9A-Za-z_-]{{20,}}+",
        0,
        ("glpat-",),
        prefix="glpat-",
    ),
    # Vendor tokens (#3174), typed as API keys, ``keyless``. Where a vendor
    # documents no length, 20 or more characters keep a stub (`sk_test_123`) out.
    # Stripe secret, restricted (docs.stripe.com/keys) and webhook signing
    # keys (docs.stripe.com/webhooks; base64 too, as Svix writes them); not
    # after a letter: `risk_live_…`.
    _pattern(
        "API_KEY",
        rf"(?:(?<![A-Za-z0-9])|{ESCAPE_BOUNDARY})(?:[rs]k_(?:live|test)_"
        r"[A-Za-z0-9]{20,}+|whsec_(?:[A-Za-z0-9]|[+/](?!whsec_)){20,}+={0,2})",
        0,
        ("rk_live_", "rk_test_", "sk_live_", "sk_test_", "whsec_"),
        keyless=True,
        prefix=r"[rs]k_(?:live|test)_|whsec_",
    ),
    # SendGrid: `SG.`, 22 and 43 characters, 69 in all
    # (twilio.com/docs/sendgrid/ui/account-and-settings/api-keys).
    _pattern(
        "API_KEY",
        rf"(?:(?<![A-Za-z0-9_.-])|{ESCAPE_BOUNDARY})"
        r"SG\.[\w-]{22}\.[\w-]{43}(?![\w-])",
        re.ASCII,
        ("sg.",),
        keyless=True,
        prefix=r"SG\.",
    ),
    # Square `sq0atp-` access tokens (developer.squareup.com/blog/oauth-with-
    # php-part-two-refreshing-revoking-tokens) and `sq0csp-` application
    # secrets (developer.squareup.com/reference/square/oauth-api/obtain-token).
    _pattern(
        "API_KEY",
        rf"(?:(?<![A-Za-z0-9])|{ESCAPE_BOUNDARY})sq0(?:atp|csp)-[\w-]{{20,}}+",
        re.ASCII,
        ("sq0atp-", "sq0csp-"),
        keyless=True,
        prefix="sq0(?:atp|csp)-",
    ),
    # Azure keys in a connection string, base64 to the `;`: a storage
    # `AccountKey=`, 512 bits (learn.microsoft.com/azure/storage/common/
    # storage-account-keys-manage), and a `SharedAccessKey=`, 256 bits
    # (learn.microsoft.com/azure/service-bus-messaging/service-bus-sas).
    _pattern(
        "API_KEY",
        r"(?:accountkey=(?=[A-Za-z0-9+/]{86}==(?![\w+/=]))"
        r"|sharedaccesskey=(?=[A-Za-z0-9+/]{43}=(?![\w+/=])))(?P<secret>[\w+/=]++)",
        _I | re.ASCII,
        ("accountkey", "sharedaccesskey"),
        keyless=True,
    ),
    # A Discord webhook URL's token (docs.discord.com/developers/resources/
    # webhook; the base URL: docs.discord.com/developers/reference), on the
    # legacy `discordapp.com` host too.
    _pattern(
        "API_KEY",
        r"discord(?:app)?\.com/api(?:/v[0-9]++)?/webhooks/[0-9]++/"
        r"(?P<secret>[\w-]{20,}+)",
        _I | re.ASCII,
        ("discord.com/api", "discordapp.com/api"),
        keyless=True,
    ),
    # OpenAI-style keys, `sk-proj-…`/`sk-ant-…` included, and `pk-` keys.
    # Not after a letter: `task-0123…abcdef` is a task id, not a key (a
    # listed trade: main read `xsk-…`). The digit a dashed key must hold is
    # looked for in its first 64 characters, so `sk-sk-sk-…` costs no rescan.
    _pattern(
        "API_KEY",
        rf"(?:(?<![A-Za-z])|{ESCAPE_BOUNDARY})sk-(?:[A-Za-z0-9]{{32,}}"
        r"|(?=[A-Za-z_-]{0,64}+[0-9])[A-Za-z0-9_-]{20,})",
        _I,
        ("sk-",),
        prefix="sk-",
    ),
    _pattern(
        "API_KEY",
        rf"(?:(?<![A-Za-z])|{ESCAPE_BOUNDARY})pk-[A-Za-z0-9]{{32,}}",
        _I,
        ("pk-",),
        prefix="pk-",
    ),
    # AWS access key ids (long-term AKIA, temporary ASIA). Case-sensitive: a
    # real id is upper case, and "asia" + 16 letters is prose (a listed
    # trade: main also read lower-case `akia…`). No boundary, as on main: an
    # id glued to anything is still one.
    _pattern(
        "AWS_ACCESS_KEY",
        r"(?:AKIA|ASIA)[0-9A-Z]{16}",
        0,
        ("akia", "asia"),
        prefix="AKIA|ASIA",
    ),
    # AWS secret access keys — CONTEXT-ANCHORED. An AWS secret is 40 base64
    # chars, indistinguishable from any hash/SHA/base64 blob, so it MUST be
    # gated on an adjacent `aws...secret...key =` context. A bare
    # `[0-9a-zA-Z/+]{40}` pattern here previously corrupted opaque data (e.g.
    # Gemini thought_signature base64) — see #654.
    _pattern(
        "AWS_SECRET_KEY",
        r"aws[_-]?secret[_-]?access[_-]?key['\"]?\s*+[=:]\s*+['\"]?[0-9a-zA-Z/+]{40}",
        _I,
        ("secret",),
        scope="text",
        parts=r"[^=:]*[=:]\s*['\"]*(?P<portion>.*?)['\"]*\s*",
    ),
    # JWTs. (The former `[A-Za-z0-9-_=]` was a `9-_` RANGE, which also took
    # `:;<=>?@[\]^`.) A JWT glued to what precedes it is one, as on main
    # (`x{jwt}`, `"…\n{jwt}"`): each run of its characters is tried ONCE,
    # from its start, committed to its first `eyJ` — the header runs to the
    # first `.`, so a later `eyJ` in the same run could only match the same
    # way — and the span starts at the `eyJ`. Read at every `eyJ`, a run of
    # them with no `.` rescanned itself per occurrence.
    _pattern(
        "JWT_TOKEN",
        r"(?<![A-Za-z0-9_=-])(?>[A-Za-z0-9_=-]*?(?=eyJ))"
        r"(?P<secret>eyJ[A-Za-z0-9_=-]++\.[A-Za-z0-9_=-]++\.?[A-Za-z0-9_.+/=-]*+)",
        _I,
        ("eyj",),
    ),
    # `Bearer <token>`: the token is the span, so a JWT keeps its own type and
    # placeholder here as anywhere else. Eight or more token characters with
    # a digit, an inner `.`/`_`/`~`/`+`/`/`, or a capital after a lower-case
    # letter — never "the bearer of bad news", "Bearer authentication", a
    # `$TOKEN` variable or a `<token>` placeholder.
    _pattern(
        "BEARER_TOKEN",
        rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})bearer[ \t]++(?P<secret>"
        r"(?=[A-Za-z0-9._~+/-]*"
        r"(?:[0-9]|[._~+/](?=[A-Za-z0-9])|(?-i:[a-z][A-Z])))"
        r"[A-Za-z0-9._~+/-]{8,}=*)",
        _I,
        ("bearer",),
        scope="keyed",
    ),
    # `Authorization: Basic <base64 user:password>`: the credential is the
    # span.
    _pattern(
        "BASIC_AUTH",
        rf"(?:(?<![A-Za-z0-9_-])|{ESCAPE_BOUNDARY})(?:proxy-)?authorization[\"']?[ \t]*+[:=]"
        r"[ \t]*+[\"']?basic[ \t]++(?P<secret>"
        r"(?=[A-Za-z0-9+/]*(?:[0-9+/]|(?-i:[a-z][A-Z])))"
        r"[A-Za-z0-9+/]{8,}={0,2})",
        _I,
        ("authorization", "proxy-authorization"),
        scope="keyed",
    ),
    _pattern(
        "K8S_SECRET",
        r"k8s[_-]?secret[_-]?[0-9a-fA-F]{32,}",
        _I,
        ("k8s",),
        prefix="k8s[_-]?secret[_-]?",
    ),
    # `apikey<hex>` with no separator, then the keyed spellings.
    _pattern(
        "API_KEY",
        r"api[_-]?key[_-]?[0-9a-fA-F]{32,}",
        _I,
        ("api",),
        prefix="api[_-]?key[_-]?",
    ),
    *_keyed_families("API_KEY", "PASSWORD"),
    # A MySQL-family client's `-p<password>`, glued as its docs write it: on
    # other tools `-p` is a port, a path or a flag (`ssh -p 22`, `mkdir -p`).
    _pattern(
        "PASSWORD",
        _MYSQL_PASSWORD_FLAG,
        0,
        ("mysql", "mariadb"),
        scope="keyed",
        names_a_value=True,
        then=_MYSQL_NEXT_FLAG,
    ),
    _pattern(
        "PASSWORD",
        rf"""{_MYSQL_CLIENT}["']?+{_LIST_NEXT_FLAG}""",
        0,
        ("mysql", "mariadb"),
        scope="keyed",
        names_a_value=True,
        then=_LIST_NEXT_FLAG,
    ),
    *_SQL_PATTERNS,  # #3495: read last, apart from every other reading
    *_keyed_families("SECRET", "TOKEN"),
    *_keyed_families("PASSWORD", added=True),
)
if sorted(map(repr, _EMITTED)) != sorted(map(repr, text_families())):
    raise ValueError("SECRET_KEY_WORDS: a text family SECRET_PATTERNS does not emit")

#: Network identifiers the sanitizer also redacts: internal addresses and
#: hardware addresses. Not secrets — see the section comment.
NETWORK_ADDRESS_PATTERNS: Tuple[RedactionPattern, ...] = (
    # IP addresses (internal ranges). Two things this spelling fixes.
    #
    # Each alternative must leave EXACTLY two octets for the shared tail:
    # 10/8 has three octets after its prefix, 172.16/12 and 192.168/16 have
    # two. The former `(10\.|...)` spelling gave 10/8 the same two-octet tail
    # as the others, so `10.1.2.3` matched only `10.1.2` — the final octet
    # survived redaction in the clear, and every host on a /24 shared one
    # placeholder in the registry.
    #
    # The bounds are lookarounds rather than `\b`, because `\b` only holds
    # against a non-word character. Fixing the octet count while keeping `\b`
    # would have made an abutting address WORSE: `10.1.2.3_backup` (a
    # filename, a log field) matches nothing at all under a `\b`-bounded
    # four-octet pattern and leaks in full, where the old three-octet pattern
    # at least caught `10.1.2`.
    #
    # They exclude an adjacent DIGIT, and separately a dot that is part of a
    # longer dotted run — not any adjacent dot. A blanket
    # `(?<![\d.])`/`(?![\d.])` looks equivalent and is not: it refuses to
    # match an address ending a sentence, so `refused from 192.168.1.10.`
    # leaked the whole address that the pattern it replaced had redacted.
    # `(?!\d)(?!\.\d)` accepts the full stop and still refuses the
    # continuation, so `10.1.2.34567`, `10.1.2.3.4`, `110.1.2.3` and
    # `1.10.1.2.3` stay unmatched.
    _pattern(
        "IP_ADDRESS",
        r"(?<!\d)(?<!\d\.)"
        r"(?:10\.\d{1,3}|172\.(?:1[6-9]|2[0-9]|3[01])|192\.168)"
        r"\.\d{1,3}\.\d{1,3}(?!\d)(?!\.\d)",
        _I,
        ("10.", "172.", "192.168"),
    ),
    # MAC addresses — except six dash-joined pairs of decimal digits, which
    # are a timestamp or a release id (`24-01-02-03-04-05`), not a MAC.
    _pattern(
        "MAC_ADDRESS",
        r"[0-9A-F]{2}(?:[:-][0-9A-F]{2}){5}"
        r"(?<![0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2})",
        _I,
        (),
        hint=r"[:-][0-9a-f]{2}[:-]",
    ),
)

#: The argument-list rule alone (#3180), for a reader that writes a parsed list
#: as one list text: no other rule then reads across its items.
ARGUMENT_LIST_PATTERNS: Tuple[RedactionPattern, ...] = tuple(
    p
    for p in SECRET_PATTERNS
    if p.then is not None and p.then.pattern == _LIST_NEXT_FLAG
)
#: Each strict MySQL reader's swaps (#3355), by the reader it reads on with.
_OPEN_SWAPS = {_MYSQL_NEXT_FLAG: _OPEN_COMMAND, _LIST_NEXT_FLAG: _OPEN_LIST}


#: Each pattern's open twin, by the pattern's identity: made once (``prepare``).
_TWINS: Dict[int, Tuple[RedactionPattern, Optional[RedactionPattern]]] = {}


def _open_twin(pattern: RedactionPattern) -> Optional[RedactionPattern]:
    """A strict MySQL reader's open twin, all else kept; None for another."""
    cached = _TWINS.get(id(pattern))
    if cached is None or cached[0] is not pattern:
        swaps = _OPEN_SWAPS.get(pattern.then.pattern) if pattern.then else None
        twin = None
        if swaps is not None:
            twin = dataclasses.replace(
                pattern,
                regex=re.compile(_swapped(pattern.regex.pattern, swaps)),
                then=re.compile(_swapped(pattern.then.pattern, swaps)),
            )
        cached = _TWINS[id(pattern)] = (pattern, twin)
    return cached[1]


#: Each pattern set's scans (#3355), by the set's identity: each pattern at
#: its priority, and those with each strict MySQL reader's open twin after it.
_SCANS: Dict[int, Any] = {}


def _scans(patterns: Sequence[RedactionPattern]) -> Any:
    """Each of ``patterns`` as ``(priority, pattern, False)``. While a strict
    reading has not parted (``find_redaction_spans``), each strict reader's
    open twin follows it, marked: ``_detect`` tries it as it tried the reader."""
    cached = _SCANS.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        plain = [(i, p, False) for i, p in enumerate(patterns)]
        twins = [(i, _open_twin(p), True) for i, p in enumerate(patterns)]
        both = [s for pair in zip(plain, twins) for s in pair if s[1]]
        cached = _SCANS[id(patterns)] = (patterns, plain, both)
    return cached[2 if getattr(_KEPT, "parted", None) is False else 1]


#: Every fixed-prefix token's prefix (``RedactionPattern.prefix``), read
#: case-blind: the runbook gate judges what follows the one a span starts with.
TOKEN_PREFIX_RE = re.compile(
    "|".join(dict.fromkeys(p.prefix for p in SECRET_PATTERNS if p.prefix)),
    re.IGNORECASE,
)


def _parts_by_type(
    patterns: Sequence[RedactionPattern],
) -> Dict[str, "re.Pattern[str]"]:
    """Each type's one ``parts`` reading, for a span known only by its type (a
    merged span's head). Refused where a type's patterns state two, or state
    one on some patterns only: a span of one would be read by the other's.
    Refused too where a reading's groups are not the ones the runbook gate
    reads: a ``*_URL`` type's ``user`` and ``password``, another's ``portion``;
    and where a ``*_URL`` type states none, since the gate reads every URL's
    user and password."""
    readings: Dict[str, Set[Any]] = {}
    for pattern in patterns:
        if pattern.parts is None and pattern.entity_type.endswith("_URL"):
            raise ValueError(f"{pattern.entity_type}: a URL type states no parts")
        if pattern.parts is not None:
            groups = set(pattern.parts.groupindex)
            url = pattern.entity_type.endswith("_URL")
            if groups != ({"user", "password"} if url else {"portion"}):
                raise ValueError(f"{pattern.entity_type}: parts groups {groups}")
        readings.setdefault(pattern.entity_type, set()).add(pattern.parts)
    for entity_type, stated in readings.items():
        if len(stated) > 1:
            raise ValueError(f"{entity_type}: its patterns state {len(stated)} parts")
    return {t: next(iter(s)) for t, s in readings.items() if next(iter(s))}


#: ``_parts_by_type`` of the secret set's shapes: a ``key <separator> value``
#: family's span is never read by its type.
SHAPE_PARTS = _parts_by_type(tuple(p for p in SECRET_PATTERNS if not p.names_a_value))

#: The sanitizer's regex half: every secret, then the network identifiers.
SANITIZER_PATTERNS: Tuple[RedactionPattern, ...] = (
    SECRET_PATTERNS + NETWORK_ADDRESS_PATTERNS
)

#: A detection before merging: ``(start, -end, priority, entity_type,
#: names_a_value)``, so sorting puts the leftmost, the longest at one start,
#: the earliest pattern at one span first.
_Candidate = Tuple[int, int, int, str, bool]

#: The non-ASCII letters `re.IGNORECASE` folds onto an ASCII one that
#: `str.lower()` does not: dotless i and long s (sre's `_equivalences`), which
#: it leaves alone, and dotted capital I (sre's simple lower-casing), the one
#: character it lengthens. Mapped so a trigger is found wherever its pattern
#: can match, and every index of the view is the text's.
_IGNORECASE_ASCII_FOLDS = {0x131: "i", 0x17F: "s"}


def _trigger_view(text: str) -> str:
    """``text`` lower-cased for the trigger checks, index for index."""
    view = text.replace("\u0130", "i").lower()
    if "\u0131" in view or "\u017f" in view:
        view = view.translate(_IGNORECASE_ASCII_FOLDS)
    return view


#: Each pattern set's distinct triggers, by the set's identity: one ``in``
#: per trigger per text, not per pattern.
_TRIGGER_UNIONS: Dict[int, Tuple[Sequence[RedactionPattern], Tuple[str, ...]]] = {}


def _triggers_in(view: str, patterns: Sequence[RedactionPattern]) -> Set[str]:
    """The triggers of ``patterns`` that occur in ``view``."""
    cached = _TRIGGER_UNIONS.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        union = tuple(sorted({t for pattern in patterns for t in pattern.triggers}))
        cached = _TRIGGER_UNIONS[id(patterns)] = (patterns, union)
    return {trigger for trigger in cached[1] if trigger in view}


def _present(pattern: RedactionPattern, view: str, found: Set[str]) -> bool:
    """Whether any of ``pattern``'s triggers (``found``: those in ``view``),
    or its hint, occurs in ``view``."""
    if not found.isdisjoint(pattern.triggers):
        return True
    return pattern.hint is not None and pattern.hint.search(view) is not None


#: Each pattern set's skip, by the set's identity: one search for any of its
#: triggers, its hints, and whether a pattern is scanned whatever the text.
_SKIPS: Dict[int, Tuple[Sequence[RedactionPattern], Any, Tuple[Any, ...], bool]] = {}


def may_match(text: str, patterns: Sequence[RedactionPattern]) -> bool:
    """False only where ``_detect`` skips every pattern, so
    ``find_redaction_spans(text, patterns)`` is empty: a pattern with
    neither triggers nor hint is always scanned.
    The decoded reading's literals are asked the same, level by level."""
    return _may_match(text, patterns, 0)


def _may_match(text: str, patterns: Sequence[RedactionPattern], level: int) -> bool:
    if _may_match_raw(text, patterns):
        return True
    decodes = level < _DECODED_LEVELS and _may_decode(text, patterns)
    return decodes and _may_match(_decoded(text)[0], patterns, level + 1)


def _skip(patterns: Sequence[RedactionPattern]) -> Any:
    """The skip of ``patterns`` (``_SKIPS``), made once a set."""
    skip = _SKIPS.get(id(patterns))
    if skip is None or skip[0] is not patterns:
        union = sorted({t for pattern in patterns for t in pattern.triggers})
        skip = _SKIPS[id(patterns)] = (
            patterns,
            re.compile("|".join(map(re.escape, union))) if union else None,
            tuple(pattern.hint for pattern in patterns if pattern.hint is not None),
            any(not (pattern.triggers or pattern.hint) for pattern in patterns),
        )
    return skip


def _may_match_raw(text: str, patterns: Sequence[RedactionPattern]) -> bool:
    skip = _skip(patterns)
    view = text.lower() if text.isascii() else _trigger_view(text)
    if skip[3] or (skip[1] and skip[1].search(view)):
        return True
    return bool(skip[2]) and any(hint.search(view) for hint in skip[2])


def _hits(pattern: RedactionPattern, view: str) -> List[int]:
    """Where ``pattern``'s triggers and hint occur in ``view``, sorted."""
    hits = []
    for trigger in pattern.triggers:
        hit = view.find(trigger)
        while hit != -1:
            hits.append(hit)
            hit = view.find(trigger, hit + 1)
    if pattern.hint is not None:
        hits.extend(match.start() for match in pattern.hint.finditer(view))
    return sorted(hits)


def _within(hits: List[int], lines: Optional[List[Tuple[int, int]]]) -> List[int]:
    """``hits`` that lie on ``lines``, or all of them when there are none.
    Both in order, walked once."""
    if lines is None:
        return hits
    inside = []
    line = 0
    for hit in hits:
        while line < len(lines) and lines[line][1] <= hit:
            line += 1
        if line < len(lines) and lines[line][0] <= hit:
            inside.append(hit)
    return inside


#: What a command-line word is made of: a flag (`--db-password`) or a
#: hyphenated command name (`get-login-password`), and nothing else, so a
#: flag glued after punctuation (`"--password x"`, `;--password`, `$(--`)
#: is still a word that starts with `-`.
_WORD_CHARS = frozenset(string.ascii_letters + string.digits + "_.-")


def _run_start(text: str, position: int, walked: List[int]) -> int:
    """Where the run of word characters (``_WORD_CHARS``) holding
    ``position`` starts.

    ``walked`` is ``[position, run start]`` of the last call, and positions
    only grow, so the walk back stops where the last one began: each
    character is read once per scan, as ``_token_matches`` reads each run
    once."""
    floor, floor_start = walked
    start = position
    while start > floor and start and text[start - 1] in _WORD_CHARS:
        start -= 1
    if start == floor and floor >= 0:
        start = floor_start
    walked[0], walked[1] = position, start
    return start


def _flag_in_a_word(match: "re.Match[str]", text: str, walked: List[int]) -> bool:
    """Whether ``match`` read the command-line flag spelling (its ``flag``
    group took part) of a key whose word does not start with ``-``: a
    hyphenated command name (``get-login-password --region``,
    ``rotate-secret \\``), not a flag (#2025). ``--db-password x`` is one, and
    so is ``"--password x"``: the word is ``_WORD_CHARS``, not the whole run
    of non-whitespace. A key right after ``--`` is a long option wherever the
    word starts (``me@example.com--token x``), so the verdict does not change
    when what is glued before it is redacted or marked (a title's
    ``[email]--token x``)."""
    start = match.start()
    return (
        match.start("flag") != -1
        and text[max(start - 2, 0) : start] != "--"
        and text[_run_start(text, start, walked)] != "-"
    )


def _finditer(
    pattern: RedactionPattern, text: str, pos: int = 0, endpos: Optional[int] = None
) -> Iterable["re.Match[str]"]:
    """``pattern.regex.finditer(text, pos, endpos)``, less the matches
    ``_flag_in_a_word`` drops and the keyed matches whose value the judge
    exempts (``_exempt``). After a dropped match the scan resumes one past
    its start, so a match it covered is found, as a scan from each hit finds
    it (``_keyed_matches``). A match's chain (``_chained``) is one match: the
    scan resumes at its end."""
    end = len(text) if endpos is None else endpos
    flagged = "flag" in pattern.regex.groupindex
    judged = _judge_index(pattern.regex)
    if not flagged and pattern.then is None and judged is None:
        return pattern.regex.finditer(text, pos, end)
    matches = []
    walked = [-1, -1]
    while pos <= end:
        match = pattern.regex.search(text, pos, end)
        if match is None:
            break
        if (flagged and _flag_in_a_word(match, text, walked)) or (
            judged is not None and _exempt(match, judged)
        ):
            pos = match.start() + 1
            continue
        matches.extend(_chained(pattern, text, match))
        pos = max(matches[-1].end(), match.start() + 1)
    return matches


def _chained(
    pattern: RedactionPattern, text: str, match: "re.Match[str]", dead: _Dead = None
) -> List["re.Match[str]"]:
    """``match``, then each match of ``pattern.then`` from the last one's end,
    while the run crosses at most one newline in all: the ``"keyed"`` scope's
    two lines. With ``dead`` (``_walk_memo``), ``_reads_on`` is asked first."""
    links = [match]
    crossed = text.find("\n", match.start(), match.end()) != -1
    while pattern.then is not None:
        if dead is not None and not _reads_on(text, links[-1].end(), len(text), dead):
            break
        link = pattern.then.match(text, links[-1].end())
        if link is None:
            break
        newline = text.find("\n", link.start(), link.end()) != -1
        if crossed and newline:
            break
        crossed = crossed or newline
        links.append(link)
    return links


def _keyed_matches(
    pattern: RedactionPattern, text: str, hits: List[int]
) -> List["re.Match[str]"]:
    """``finditer`` for a keyed pattern, trying only where its match can
    start — each hit, in order: leftmost first, and the next try from where
    the last match ended, as ``finditer`` does — a chain's last (``_chained``),
    so no hit inside a value a chain read starts another over the same text.
    A match ``_flag_in_a_word`` drops, or whose value the judge exempts
    (``_exempt``), is no match: the next hit is tried, even inside it."""
    matches = []
    resume = 0
    flagged = "flag" in pattern.regex.groupindex
    judged = _judge_index(pattern.regex)
    walked = [-1, -1]
    dead = _walk_memo(pattern, text, hits)
    for start in hits:
        if start >= resume:
            if dead is not None:
                head = _CLIENT_HEAD_RE.match(text, start)
                if head is None or not _reads_on(text, head.end(), len(text), dead):
                    continue
            match = pattern.regex.match(text, start)
            if match and judged is not None and _exempt(match, judged):
                match = None
            if match and not (flagged and _flag_in_a_word(match, text, walked)):
                matches.extend(_chained(pattern, text, match, dead))
                resume = matches[-1].end()
    return matches


#: What every line pattern's match holds: `:`, blanks, a newline, and the next
#: line's indentation.
_KEY_LINE_END = re.compile(r":[ \t]*\r?\n[ \t]")
#: What every block pattern's match holds: `:`, a block indicator, and a
#: comment or the line's end. Neither can a stand-in make.
_BLOCK_LINE_END = re.compile(rf":[ \t]*+{_BLOCK_START}(?:[ \t]++#|[ \t]*+\r?\n)")
#: The same, ending the line ``_block_matches`` is given.
_BLOCK_KEY_LINE = re.compile(rf":[ \t]*+{_BLOCK_START}(?:[ \t]++#|[ \t]*+\r?$)")


def _block_matches(
    pattern: RedactionPattern, text: str, hits: List[int]
) -> List["re.Match[str]"]:
    """``finditer`` for a block pattern: tried once at the start of each line
    holding a hit that ends in a block indicator after ``:``, and only from
    where the last match ended — a match consumes its block, and a key line
    inside a block is part of that block's value. Hits are in order, so the
    text is read once."""
    matches = []
    resume = 0
    line_start = -1
    searched = 0
    for hit in hits:
        if hit < resume:
            continue
        newline = text.rfind("\n", searched, hit)
        start = newline + 1 if newline != -1 else max(line_start, 0)
        searched = hit
        if start == line_start:
            continue
        line_start = start
        end = text.find("\n", hit)
        if end == -1:
            continue
        searched = end
        if _BLOCK_KEY_LINE.search(text, start, end):
            match = pattern.regex.match(text, start)
            if match:
                matches.append(match)
                resume = match.end()
    return matches


def _line_matches(
    pattern: RedactionPattern, text: str, hits: List[int]
) -> List["re.Match[str]"]:
    """``finditer`` for a line pattern: tried once at the start of each line
    holding a hit — where its every match is — and only when the line can
    be a key's: it ends in ``:`` (and blanks), and the next line starts
    indented. The hits are in order, so each newline search starts where the
    last one ended: the text is read once."""
    matches = []
    line_start = -1
    searched = 0
    judged = _judge_index(pattern.regex)
    for hit in hits:
        newline = text.rfind("\n", searched, hit)
        start = newline + 1 if newline != -1 else max(line_start, 0)
        searched = hit
        if start == line_start:
            continue
        line_start = start
        end = text.find("\n", hit)
        if end == -1 or text[end + 1 : end + 2] not in (" ", "\t"):
            continue
        searched = end
        if text[start:end].rstrip("\r").rstrip(" \t").endswith(":"):
            match = pattern.regex.match(text, start)
            if match and not (judged is not None and _exempt(match, judged)):
                matches.append(match)
    return matches


_NON_WHITESPACE = re.compile(r"\S*")


def _token_matches(
    pattern: RedactionPattern,
    text: str,
    hits: List[int],
    span_starts: Optional[List[int]] = None,
    span_ends: Optional[List[int]] = None,
) -> List["re.Match[str]"]:
    """``finditer`` for a token pattern, over only the non-whitespace runs
    holding a hit — and, given the spans so far, only those holding a span —
    each scanned from its start to just past its end, with ``pos``/``endpos``
    on the whole text so lookarounds read the real neighbours. Each run is
    walked once."""
    matches: List["re.Match[str]"] = []
    scanned_to = -1
    for hit in hits:
        if hit < scanned_to:
            continue
        start = hit
        while start > scanned_to and start and not text[start - 1].isspace():
            start -= 1
        end = min(_NON_WHITESPACE.match(text, hit).end() + 1, len(text))
        scanned_to = end
        if span_starts is not None and not _overlaps(
            span_starts, span_ends, start, end
        ):
            continue
        matches.extend(pattern.regex.finditer(text, start, end))
    return matches


def _overlaps(starts: List[int], ends: List[int], start: int, end: int) -> bool:
    """Whether a span (by its sorted ``starts`` and ``ends``) meets
    ``[start, end)``."""
    index = bisect.bisect_left(ends, start + 1)
    return index < len(starts) and starts[index] < end


def _detect(
    text: str,
    patterns: Sequence[RedactionPattern],
    lines: Optional[List[Tuple[int, int]]] = None,
    candidates: Optional[List[_Candidate]] = None,
    only: Optional[Set[int]] = None,
    spans: Optional[List[RedactionSpan]] = None,
    held: Optional[List[_Candidate]] = None,
) -> Set[int]:
    """Add every match of every pattern on ``text`` to ``candidates``, as
    sortable ``(start, -end, priority, entity_type, names_a_value)`` — or,
    given ``lines`` (``(start, end)`` of whole lines, newline included), every
    match that can lie on them: a token pattern is scanned only there, a keyed
    or line one from there and the line before (its value can sit on the next
    line). ``only`` limits the run to those priorities. ``spans``, in a masked
    round, are the spans masked: a new match must read or cover one, and a
    token pattern reads nothing past its run but up to three characters, so
    it is scanned only in the runs holding one. (A keyed or line pattern's
    guards read its whole value and the next line, so it is tried on every
    touched line and the line before.) A candidate ``held`` (sorted) already
    holds is not added again. Returns the priorities that were scanned: the
    patterns that can match ``text`` at all.

    Each pattern is scanned only where its ``triggers``/``hint`` and
    ``scope`` say a match can be (see ``RedactionPattern``), always with
    ``pos``/``endpos`` or ``match`` at a position of the whole text, so
    lookarounds read what a whole-text scan's would (a window's ``endpos``
    reaches the end of the line after it). None of this changes what is
    found — only what it costs.
    """
    view = _trigger_view(text)
    found = _triggers_in(view, patterns)
    span_starts = [span.start for span in spans] if spans is not None else None
    span_ends = [span.end for span in spans] if spans is not None else None
    if candidates is None:
        candidates = []
    scanned = set()
    # A family's keyed and line patterns share their triggers: their hits,
    # and the windows of a masked round, are found once.
    shared_hits: Dict[Tuple[str, ...], List[int]] = {}
    before = _with_line_before(text, lines)
    # A line pattern needs a line ending in `:` before an indented one, a
    # block pattern a line ending in `: |`; no stand-in can make either, so a
    # text without one skips them every round.
    key_line: Optional[bool] = None
    block_line: Optional[bool] = None
    # A block pattern's key line can lie any number of lines above the lines
    # a masked round touched, so it is tried at every hit, every round: the
    # rounds are capped, so that stays linear.
    all_hits: Dict[Tuple[str, ...], List[int]] = {}
    strict = 0
    for priority, pattern, twin in _scans(patterns):
        if only is not None and priority not in only:
            continue
        if pattern.scope == "line":
            if key_line is None:
                key_line = _KEY_LINE_END.search(text) is not None
            if not key_line:
                continue
        if pattern.scope == "block":
            if block_line is None:
                block_line = _BLOCK_LINE_END.search(text) is not None
            if not block_line:
                continue
        located = pattern.triggers or pattern.hint
        if located and not _present(pattern, view, found):
            continue
        scanned.add(priority)
        if not located or pattern.scope == "text":
            if lines is not None and pattern.scope not in ("text", "block"):
                windows = (
                    _with_line_before_and_after(text, lines)
                    if pattern.scope in ("keyed", "line")
                    else lines
                )
                matches: Iterable["re.Match[str]"] = [
                    match
                    for start, end in windows
                    for match in _finditer(pattern, text, start, end)
                ]
            else:
                matches = _finditer(pattern, text)
        else:
            if pattern.scope == "block":
                hits = all_hits.get(pattern.triggers) if pattern.hint is None else None
                if hits is None:
                    hits = _hits(pattern, view)
                    if pattern.hint is None:
                        all_hits[pattern.triggers] = hits
                matches = _block_matches(pattern, text, hits)
            elif pattern.scope in ("keyed", "line") and pattern.hint is None:
                hits = shared_hits.get(pattern.triggers)
                if hits is None:
                    hits = _within(_hits(pattern, view), before)
                    shared_hits[pattern.triggers] = hits
                if pattern.scope == "keyed":
                    matches = _keyed_matches(pattern, text, hits)
                else:
                    matches = _line_matches(pattern, text, hits)
            else:
                hits = _hits(pattern, view)
                if pattern.scope in ("keyed", "line"):
                    hits = _within(hits, before)
                    matches = (
                        _keyed_matches(pattern, text, hits)
                        if pattern.scope == "keyed"
                        else _line_matches(pattern, text, hits)
                    )
                else:
                    matches = _token_matches(
                        pattern, text, hits, span_starts, span_ends
                    )
        group = pattern.span_group
        entity_type = pattern.entity_type
        names_a_value = pattern.names_a_value
        into: List[_Candidate] = [] if twin else candidates
        first = len(into)
        for match in matches:
            index = _judge_index(match.re)  # a chain's link has its own
            if index is not None:
                start, end = _span_of(match, index)
            else:
                start, end = match.span(group)
            if start == -1:  # the span group did not take part
                start, end = match.span()
            candidate = (start, -end, priority, entity_type, names_a_value)
            if end > start and not (held is not None and _held(held, candidate)):
                into.append(candidate)
        if twin and into != candidates[strict:]:
            _KEPT.parted = True  # here the open reading reads another text
        strict = first
    return scanned


#: What may follow a provider token inside a value read to whitespace and
#: still be the token: closing punctuation (`token=eyJ…,` / `…eyJ…"}`).
_TRAILING_PUNCTUATION = re.compile(r"""[,;.)\]}'"]*""")


def _merge(candidates: List[_Candidate], text: str) -> List[RedactionSpan]:
    """Leftmost first, the longer first at one start, the earlier pattern
    first at one span; a candidate that overlaps the span before it extends
    that span instead of starting its own. Spans that only touch stay two.

    A keyed value that is a provider token, with only closing punctuation
    after it, is that token: the token's span and type stand, so a JWT is
    ``<JWT_TOKEN_…>`` under any key, as bare (#1980 review, co-reference).
    """
    candidates.sort()  # in place: ``_settle`` finds a round's repeats in it
    tokens: Dict[int, List[Tuple[int, int]]] = {}
    for start, negative_end, priority, _entity_type, names_a_value in candidates:
        if not names_a_value:
            tokens.setdefault(start, []).append((-negative_end, priority))
    spans: List[RedactionSpan] = []
    for start, negative_end, priority, entity_type, names_a_value in candidates:
        end = -negative_end
        if names_a_value and any(
            token_priority < priority
            and token_end <= end
            and _TRAILING_PUNCTUATION.fullmatch(text, token_end, end)
            for token_end, token_priority in tokens.get(start, ())
        ):
            continue
        if spans and start < spans[-1].end:
            if end > spans[-1].end:
                last = spans[-1]
                spans[-1] = RedactionSpan(last.start, end, last.entity_type)
            continue
        spans.append(RedactionSpan(start, end, entity_type))
    return spans


def _masked(text: str, spans: List[RedactionSpan]) -> str:
    """``text`` with each span replaced by a stand-in of the same length,
    shaped as a placeholder is at its edges: ``<XXXX>``."""
    pieces = []
    position = 0
    for span in spans:
        width = span.end - span.start
        pieces.append(text[position : span.start])
        pieces.append("<" + "X" * (width - 2) + ">" if width >= 2 else "X")
        position = span.end
    pieces.append(text[position:])
    return "".join(pieces)


def _lines_of(text: str, spans: List[RedactionSpan]) -> List[Tuple[int, int]]:
    """The whole lines ``spans`` touch, newline included, merged, in order.
    Spans are in order, so each newline search starts where the last line
    ended: the text is read once, however many spans share a line."""
    lines: List[Tuple[int, int]] = []
    for span in spans:
        if lines and span.start < lines[-1][1]:
            if span.end > lines[-1][1]:
                newline = text.find("\n", span.end)
                end = len(text) if newline == -1 else newline + 1
                lines[-1] = (lines[-1][0], end)
            continue
        previous_end = lines[-1][1] if lines else 0
        start = text.rfind("\n", previous_end, span.start) + 1 or previous_end
        newline = text.find("\n", span.end)
        end = len(text) if newline == -1 else newline + 1
        if lines and start <= lines[-1][1]:
            lines[-1] = (lines[-1][0], max(end, lines[-1][1]))
        else:
            lines.append((start, end))
    return lines


def _with_line_before(
    text: str, lines: Optional[List[Tuple[int, int]]]
) -> Optional[List[Tuple[int, int]]]:
    """``lines``, each widened to start at the line before it."""
    if lines is None:
        return None
    return [(text.rfind("\n", 0, max(start - 1, 0)) + 1, end) for start, end in lines]


def _with_line_before_and_after(
    text: str, lines: List[Tuple[int, int]]
) -> List[Tuple[int, int]]:
    """``lines``, each widened to the line before it and the line after it:
    the windows a keyed or line match starting on or before a touched line
    can lie in, for a pattern with neither triggers nor hint, scanned by
    ``finditer`` (its ``endpos`` cuts what a lookahead reads)."""
    windows = []
    for start, end in _with_line_before(text, lines) or ():
        newline = text.find("\n", end)
        windows.append((start, len(text) if newline == -1 else newline + 1))
    return windows


#: Real text settles within three masked rounds (a 175,000-input fuzz); only a
#: crafted chain of glued detections needs more, one per link, and each round
#: rescans the lines it touched. Past this, the lines still growing are
#: redacted whole: it fails closed, and stays linear.
_MAX_MASKED_ROUNDS = 8

#: Each pattern set's two phases, by the set's identity: its suffix patterns,
#: the rest (None without suffix patterns), and the suffix patterns' triggers
#: when a keyed pattern of the rest shares each, as phase 1 scans one exactly
#: where its triggers occur (else None: phase 2 always scans).
_PHASES: Dict[int, Tuple[Sequence[RedactionPattern], Any, Any, Any]] = {}


def find_redaction_spans(
    text: str,
    patterns: Sequence[RedactionPattern],
    twice: Optional[Callable[[], bool]] = None,
) -> Optional[List[RedactionSpan]]:
    """Every span of ``text`` that ``patterns`` detect, in order, never
    overlapping.

    Each pattern runs on the raw text, and overlapping matches merge into one
    span, so no character any pattern detected is left in clear and no
    placeholder ever wraps another.

    Then again on the text with every span masked — the same text a second
    redaction pass would read, a placeholder's edges included — until the
    spans stop growing. A match can need its neighbour gone: with the
    sanitizer set, in ``10.0.0.5mysql -phunter2`` the client name is glued
    to the address and is no command word, but once the address is a
    ``<placeholder>`` it is one. Without this the first pass left ``hunter2``
    in clear and a second pass took it, so redaction was not idempotent
    (#1980, from the review of #2011).
    The stand-in is placeholder-shaped where a lookaround can read it (``<``
    and ``>``) and nothing can match inside it, as nothing can match inside a
    placeholder. The coverage grows strictly each round. Real text settles in
    three rounds; a crafted chain that would take one round per link is cut
    at ``_MAX_MASKED_ROUNDS``, and each line still growing is then redacted
    whole — closed, and in linear time. Spans that only touch stay two (a
    password glued to an address is not hidden under the address's type).

    In two phases (#3201): every pattern but the suffix patterns
    (``RedactionPattern.suffix``) settles first, as main's set would, so
    every span the rest finds stands; then the suffix patterns add their
    matches on the raw text and all of them settle again, the suffix
    patterns in the masked rounds too, even when they matched nothing raw (in
    ``10.0.0.5password2: 12345`` the key is one only once the address is
    masked). Only a text holding none of their triggers skips the second
    phase. One union would lose a span main found: in
    ``password2=10.0.0.5mysql -phunter2`` the suffixed key's value masks
    ``mysql``, which main's masked round read.

    Then, where the text holds a JSON-escaped quote, the decoded reading
    (#3212): each JSON string literal holding an escaped quote is decoded and
    read the same way, its literals in turn, ``_DECODED_LEVELS`` deep. Its spans
    map back to the raw characters they were decoded from, whole escapes,
    and join the candidates, which settle again; it reads the masked text
    too, as a second pass reads it, while it adds, and past
    ``_MAX_MASKED_ROUNDS`` the lines still growing are redacted whole. A
    round's decoded read cut at a line break (its quote left open) is written
    after the round's other candidates settle, and only where still
    uncovered, so it cannot mask text a read under those marks takes whole;
    the round's cut reads are written together, none before another (#3355).
    It only adds, so every character the raw reading covers stays covered,
    and a span holding a raw one takes its type. An escaped and an unescaped
    copy of one value are two raw values: a keyed placeholder tells them
    apart.

    A value run does not stop at a separator, so it can swallow the next
    key, which no masked round reads as a key (#3229). So, once that reading
    is done, one view of the text is read too: each span's part before the
    last trigger in it is a stand-in (``_swallowed``), and what that view
    reads is merged into the result, never fed back into its rounds, so every
    character it covers stays covered, a span typed as its first. Each
    decoded level is read by that view too, apart from main's reading
    (``_swallowed_decoded``), and what it adds is merged the same way. A key
    at a span's first character, one glued to it by a word character
    included (``abc.password:``), is read in a second view (``_opened``,
    #3311), raw and at each decoded level, merged last: everything before it
    settles as it would without it, and each merge after keeps what it is
    given whole, so the second view never costs a character; a decoded
    level's is merged as the first view's is, a span typed as its first. A
    private key's header word is a trigger but no key: a reading in which it
    is none (``_swallowed``, #3276), raw and at each decoded level, is merged
    after the second view, so every reading above settles as it does without
    it and it only adds.

    Every reading above scans the set without the families the word table
    adds (``RedactionPattern.added``, #3276), so each settles as it would
    without them. Those are read last, only where a line holds one of their
    words (``_ADDED_WORDS``): on the raw text and on the text masked by every
    span, raw and at each decoded level (``_added``), and joined after the
    header reading, each family in turn, in table order (#3494), so they only
    add coverage: a span the rest reads keeps its type unless the join merges
    it with one on its left, whose type the merged span takes (``_joined``).
    An added key that only a view would reopen is not read. A join that grew
    the spans, the added families' or the views', is read to its fixed point
    (``_settled``, #3494): what the rest and each added family read in the
    text masked by the spans is joined, read until the spans stop changing,
    at most eight rounds (``_MAX_MASKED_ROUNDS``).

    A command line with an unpaired quote has two parses (#3355). The
    reading above tries each strict reader's open twin (``_open_twin``) where
    it tries the reader (``_scans``). Until the two differ on a text, the set
    with the twins in the readers' place reads as this one does. Once they
    do, that set reads the text too (``twice``, if given, is asked first, and
    the result is None, the text unread, if it refuses), and its reading is
    joined to the strict one, settled with both readers, each of its spans
    standing whole as a view's does (#3484): where both read one value, its
    span runs to the further end of the two, so a second pass reads no
    further, a provider-token value excepted (#3287). The values of both
    parses are read, and every character the strict reading covers stays
    covered.

    Then ``_viewed`` joins to them what is read in views outside this
    reading: the argument-list rule's in the YAML block lists and the JSON
    arrays of strings written over lines (#3180), and the set's own in the
    sibling name/value pairs (#3274), each read as ``<key>: <value>`` written
    directly is.

    Every reading above scans the set without its ``last`` patterns (#3495):
    a SQL statement's password, read once they settle, where the text holds
    one of their words (``may_match``), on the text with each span one
    placeholder, as a second pass reads it (``_last_read``), its spans joined
    last, each standing whole. So no reading above, view or masked round is
    shown one, and every character they cover stays covered.
    """
    patterns, last = _without_last(patterns)
    with decoding_kept():
        sets = _open_sets(patterns) if patterns else None
        _KEPT.parted = False if sets else None
        try:
            spans = _reading(text, patterns) if patterns else []
        finally:
            parted, _KEPT.parted = _KEPT.parted, None
        if parted:
            if twice is not None and not twice():
                return None
            spans = _joined(text, sets[1], spans, _reading(text, sets[0]), True)
            twice = None
        if patterns:
            spans = _viewed(text, patterns, spans, twice)
        if spans is None or not last or not may_match(text, last):
            return spans
        found = _last_read(text, last, spans)
        return _joined(text, patterns, spans, found, True) if spans else found


#: Each pattern set without its ``last`` patterns, and those (#3495), by the
#: set's identity: the same tuples per set, so the caches by identity hold.
_WITHOUT_LAST: Dict[int, Tuple[Sequence[RedactionPattern], Any, Any]] = {}


def _without_last(patterns: Sequence[RedactionPattern]) -> Tuple[Any, Any]:
    cached = _WITHOUT_LAST.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        last = tuple(p for p in patterns if p.last)
        rest = tuple(p for p in patterns if not p.last) if last else patterns
        cached = _WITHOUT_LAST[id(patterns)] = (patterns, rest, last)
    return cached[1], cached[2]


#: A settled span in ``_last_read``'s view: a placeholder no wider than any
#: a pass writes, and one the SQL judge exempts (``_PLACEHOLDER``).
_STAND_IN = "<X>"


def _last_read(
    text: str, last: Sequence[RedactionPattern], spans: List[RedactionSpan]
) -> List[RedactionSpan]:
    """What ``last`` reads in ``text`` (#3495), read as a second pass reads
    it: each span, of ``spans`` and its own, one ``_STAND_IN`` (``_units``).
    So a clause's reach is counted with each span one unit, a quote or a line
    break inside one ends nothing, and a clause whose literal is one is
    stepped past to the next. Read until it adds nothing; past
    ``_MAX_MASKED_ROUNDS`` the lines still growing are redacted whole."""
    found: List[RedactionSpan] = []
    for _round in range(_MAX_MASKED_ROUNDS):
        cover = _union(spans + found)
        view, marks = _units(text, cover)
        firsts, ends = [mark[0] for mark in marks], [span.end for span in cover]
        new = [
            RedactionSpan(a, b, span.entity_type)
            for span in _find(view, last, 0)
            for a, b in [
                (
                    _raw(marks, firsts, span.start, 0),
                    _raw(marks, firsts, span.end - 1, 1),
                )
            ]
            if not _within_a_span(cover, ends, a, b)
        ]
        if not new:
            return _union(found)
        found += new
    lines = _lines_of(text, new)
    whole = [
        RedactionSpan(a, b - text.endswith("\n", a, b), "PASSWORD") for a, b in lines
    ]
    return _union(found + whole)


def _union(spans: List[RedactionSpan]) -> List[RedactionSpan]:
    """``spans`` in order, each run of overlapping ones one span, typed as
    its first; spans that only touch stay two."""
    union: List[RedactionSpan] = []
    for span in sorted(spans, key=lambda span: span.start):
        if union and span.start < union[-1].end:
            if span.end > union[-1].end:
                union[-1] = dataclasses.replace(union[-1], end=span.end)
        else:
            union.append(span)
    return union


def _units(text: str, cover: List[RedactionSpan]) -> Tuple[str, List[Any]]:
    """``text`` with each of ``cover`` one ``_STAND_IN``, and each stand-in's
    ``(view position, start, end)``."""
    pieces, marks, at, size = [], [], 0, 0
    for span in cover:
        pieces += (text[at : span.start], _STAND_IN)
        size += span.start - at
        marks.append((size, span.start, span.end))
        size, at = size + len(_STAND_IN), span.end
    pieces.append(text[at:])
    return "".join(pieces), marks


def _raw(marks: List[Any], firsts: List[int], at: int, edge: int) -> int:
    """The raw start (``edge`` 0) or end (1) of the view's character ``at``:
    a stand-in's character, its span's."""
    index = bisect.bisect_right(firsts, at) - 1
    if index < 0:
        return at + edge
    first, start, end = marks[index]
    if at < first + len(_STAND_IN):
        return end if edge else start
    return end + at - first - len(_STAND_IN) + edge


def prepare(*pattern_sets: Sequence[RedactionPattern]) -> None:
    """Pay now what reading costs once a process, and reads no text (#3475):
    a worker calls it before it reports ``working``, so its work compiles
    nothing (Principle 14). Every ``_Deferred`` is compiled, the whole
    module's whatever sets are given; for each set, for it without its
    ``last`` patterns (``_without_last``, #3495), and for that without its
    added families (``_without_added``, which every reading but the last
    scans, #3494), its open sets (each strict reader's twin,
    ``_open_twin``), its skip and its list triggers; and its ``last``
    patterns' skip.
    """
    for deferred in _DEFERRED:
        deferred.search  # compiles it
    for patterns in pattern_sets:
        main, last = _without_last(patterns)
        if last:
            _skip(last)
        for read in dict.fromkeys((patterns, main, _without_added(main)[1])):
            _open_sets(read)
            _skip(read)
            _list_set(read)


#: Each pattern set's open sets (#3355), by the set's identity: the set with
#: each strict MySQL reader replaced by its open twin, and the set with both;
#: None where it holds no strict reader.
_OPEN_SETS: Dict[int, Tuple[Sequence[RedactionPattern], Any]] = {}


def _open_sets(patterns: Sequence[RedactionPattern]) -> Any:
    cached = _OPEN_SETS.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        twins = [_open_twin(p) for p in patterns]
        sets = None
        if any(twins):
            opened = tuple(t or p for t, p in zip(twins, patterns))
            sets = (opened, tuple(patterns) + tuple(t for t in twins if t))
        cached = _OPEN_SETS[id(patterns)] = (patterns, sets)
    return cached[1]


#: The lists over lines read (#3180): a YAML block list, an item of which
#: ``_BLOCK_ITEM`` matches, and a JSON array of strings over lines, which
#: ``_ARRAY`` matches. The rows of ``test_list_regions_3180.py``
#: specify what is read.
_BREAK = "\r\n\x85\u2028\u2029"
_LINE_END = r"(?=\r*+(?:\n|\Z))"
_ITEM_END = rf"(?:[ \t]++(?:#[^{_BREAK}]*+)?)?{_LINE_END}"
_BLOCK_ITEM = re.compile(
    rf"""([ \t]*+)-[ ]++(?:"((?:[^"\\{_BREAK}]|\\[^{_BREAK}])*+)"|'((?:[^'{_BREAK}]|'')*+)'"""
    rf"""|((?![-?:](?:[ \t{_BREAK}]|\Z))[^ \t{_BREAK}"'\[\]{{}}#&*!|>%@`]"""
    rf"""(?:[^ \t{_BREAK}]|[ \t]++(?=[^ \t{_BREAK}#]))*+))""" + _ITEM_END
)
_JSON_BLANK = r"[ \t\r\n]*+"
_STRING = r'"(?:[^"\\\r\n]|\\[^\r\n])*+"'
_STRINGS_LINE = re.compile(rf"(?:[ \t\r]*+(?:,|{_STRING}))*+[ \t\r]*+(?=\n|\Z)")
#: Read by ``_goes_on``. The rule it implements is owned by ``item_stands``
#: in ``test_list_regions_3180.py``.
_AFTER_ITEM = re.compile(rf"(?:[ \t]*+\r*+\n)*+([ \t]*+)(?:(#|\r*+\Z)|[^ \t{_BREAK}])")
_ARRAY = re.compile(
    rf"\[{_JSON_BLANK}{_STRING}(?:{_JSON_BLANK},{_JSON_BLANK}{_STRING})*+"
    rf"{_JSON_BLANK},?{_JSON_BLANK}\]"
)
_ELEMENT = re.compile(_STRING)
_LIST_SETS: Dict[int, Tuple[Sequence[RedactionPattern], Any, Any]] = {}


def _list_set(patterns: Sequence[RedactionPattern]) -> Any:
    """The argument-list readers of ``patterns`` (``_LIST_SETS``), and one
    expression per trigger of theirs, each searched on its own: one union
    would drop a hit of one inside another's. Made once a set."""
    cached = _LIST_SETS.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        lists = [p for p in patterns if p.then and p.then.pattern == _LIST_NEXT_FLAG]
        triggers = [re.compile(re.escape(t)) for p in lists for t in p.triggers]
        cached = _LIST_SETS[id(patterns)] = (patterns, lists, triggers)
    return cached


def _goes_on(text: str, item: "re.Match[str]") -> bool:
    """True where ``item_stands`` in ``test_list_regions_3180.py`` is false
    for ``item``."""
    at = text.find("\n", item.end()) + 1
    line = _AFTER_ITEM.match(text, at) if at else None
    return bool(at) and (
        line is None or line[2] is None and len(line[1]) > len(item[1])
    )


def _block_items(text: str, start: int) -> Tuple[List[Tuple[int, int]], int]:
    """``(spans, end)`` for ``_list_regions``: content spans of block items,
    and an offset of ``text``."""
    first = _BLOCK_ITEM.match(text, start)
    if first is None or _goes_on(text, first):
        return [], start
    above, below, at = [], [first], start
    while at and (m := _BLOCK_ITEM.match(text, text.rfind("\n", 0, at - 1) + 1)):
        if m.group(1) != first.group(1):
            break
        above.append(m)
        at = m.start()
    while (at := text.find("\n", below[-1].end()) + 1) and (
        m := _BLOCK_ITEM.match(text, at)
    ):
        if m.group(1) != first.group(1) or _goes_on(text, m):
            break
        below.append(m)
    return [m.span(m.lastindex) for m in above[::-1] + below], below[-1].end()


def _array_items(text: str, start: int) -> Tuple[List[Tuple[int, int]], int]:
    """``(spans, end)`` for ``_list_regions``: content spans of a JSON
    array's elements, and an offset of ``text``."""
    top = start
    while top and _STRINGS_LINE.match(text, above := text.rfind("\n", 0, top - 1) + 1):
        top = above
    for line in (start, text.rfind("\n", 0, max(top - 1, 0)) + 1):
        end = text.find("\n", line) % (len(text) + 1)
        at = text.find("[", line, end)
        while at >= 0:
            m = _ARRAY.match(text, at)
            if m and m.end() > start and text.find("\n", at, m.end()) >= 0:
                spans = [
                    (e.start() + 1, e.end() - 1)
                    for e in _ELEMENT.finditer(text, at + 1, m.end())
                ]
                return spans, m.end()
            at = text.find("[", at + 1, end)
    end = start
    while m := _STRINGS_LINE.match(text, end):
        end = text.find("\n", m.end()) + 1 or m.end()
        if end == m.end():
            break
    return [], end


def _list_regions(text: str, patterns: Sequence[RedactionPattern]) -> List[Any]:
    """The lists over lines read for ``patterns``, each as its items'
    content spans."""
    cached = _list_set(patterns)
    if not cached[1] or "\n" not in text:
        return []
    if not all(p.triggers or p.hint for p in cached[1]):
        hits: Iterable[int] = (m.end() for m in re.finditer("^", text, re.M))
    else:
        view = text.lower() if text.isascii() else _trigger_view(text)
        hits = sorted(
            {m.start() for trigger in cached[2] for m in trigger.finditer(view)}
            | {m.start() for p in cached[1] if p.hint for m in p.hint.finditer(view)}
        )
    regions, done = [], 0
    for hit in hits:
        if hit < done:
            continue
        start = text.rfind("\n", 0, hit) + 1
        block, block_end = _block_items(text, start)
        array, array_end = _array_items(text, start)
        regions += [items for items in (block, array) if len(items) > 1]
        done = max(text.find("\n", hit) % (len(text) + 1) + 1, block_end, array_end)
    return regions


def _list_reads(
    text: str, source: str, regions: List[Any], twice: Callable[[], bool]
) -> Optional[List[RedactionSpan]]:
    """For ``regions``, each written as one JSON list of its items' content
    in ``source`` (``text``, or ``text`` masked) and read by the
    argument-list rule: spans of ``text``; None where ``twice`` refuses."""
    lines, starts, widths, at = [], [], [], 0
    for region in regions:
        pieces = [json.dumps(source[a:b], ensure_ascii=False) for a, b in region]
        for piece in pieces:
            starts.append(at + 1)
            widths.append(len(piece))
            at += len(piece) + 2
        lines.append("[" + ", ".join(pieces) + "]")
        at += len(_BETWEEN)
    items = [item for region in regions for item in region]
    read = find_redaction_spans(_BETWEEN.join(lines), ARGUMENT_LIST_PATTERNS, twice)
    if read is None:
        return None
    found = []
    for span in read:
        k = bisect.bisect_right(starts, span.start) - 1
        if k >= 0 and starts[k] < span.start and span.end < starts[k] + widths[k]:
            touched = [k]
        else:
            last = bisect.bisect_left(starts, span.end)
            touched = range(max(k, 0), last)
        for n in touched:
            a, b = items[n]
            if starts[n] + widths[n] > span.start and text.startswith("-p", a):
                if a + 2 < b:
                    found.append(RedactionSpan(a + 2, b, span.entity_type))
    return found


#: The sibling name/value pairs read (#3274): a ``name`` field whose value is
#: one key-shaped word (``k``), then directly its sibling ``value`` field
#: (``v``, its key token), white space being the format's own: in a YAML block
#: mapping (sibling by the columns of ``name`` and ``value``, only blank or
#: comment lines between), a ``:`` mapping (JSON, its ``\"`` form, a YAML flow
#: mapping, a Python or Node repr: each quote ``"``, ``\"``, ``'`` or none, an
#: unquoted ``name`` only after the mapping's ``{`` or ``,``) and ``=``
#: attributes (XML, HCL). The rows of ``test_sibling_name_value_3274.py``
#: specify what is read.
_NL = r"(?:\r\n?|\n)"
_BL = r"[ \t\r\n]*+"
_PQ = r"""(?:\\?+"|'|)"""
_PAIRS = (
    re.compile(
        rf"""(?<![^\r\n])([ \t]*+(?:-[ ]++)?)name:[ \t]++(["']?+)(?P<k>[\w.-]++)\2"""
        rf"(?:[ \t]++#[^\r\n]*+|[ \t]*+)(?:{_NL}[ \t]*+(?:#[^\r\n]*+)?(?={_NL}))*+"
        rf"{_NL}([ \t]*+)(?P<v>value):(?![^ \t\r\n])[ \t]*+"
    ),
    re.compile(
        rf"(?P<lead>[{{,]{_BL})?(?<![\w.\\-])(?P<q>{_PQ})name(?P=q){_BL}:{_BL}"
        rf"(?P<kq>{_PQ})(?P<k>[\w.-]++)(?P=kq){_BL},{_BL}(?P=q)(?P<v>value)(?P=q)"
        rf"{_BL}:{_BL}"
    ),
    re.compile(
        rf"""(?<![\w.:-])name{_BL}={_BL}(["'])(?P<k>[\w.-]++)\1[ \t\r\n]++"""
        rf"""(?P<v>value){_BL}={_BL}(?=["'])"""
    ),
)
_LINE_REST = re.compile(r"[^\r\n]*+")
_LINE_AFTER = re.compile(r"(?:\r\n?|\n)([ \t]*+)([^\r\n]*+)")


_Pair = Tuple[int, int, int, int, int, int]


def _pair_regions(text: str) -> List[_Pair]:
    """The sibling name/value pairs of ``text`` (``_PAIRS``) whose key word
    holds a key trigger (``_PAIR_GATE``): the key word's span, the ``value``
    token's, and the value's characters: from its separator's end to its
    line's end (one end for every pair of a line) and, in a YAML block, on
    to the first non-blank line no deeper than ``value``; in token order. No
    pair removes or limits another: one inside another's value is read where
    it stands. One pass over the open blocks reads each line at most once."""
    if "value" not in text:
        return []
    found = sorted(
        (*m.span("k"), *m.span("v"), m.end(), len(m[4]) if n == 0 else -1)
        for n, pair in enumerate(_PAIRS)
        for m in pair.finditer(text)
        if (len(m[1]) == len(m[4]) if n == 0 else n == 2 or m["q"] or m["lead"])
    )
    regions, opened, bol, eol, at, last = [], [], -1, -1, 0, 0

    def close(upto: int) -> None:  # each line read once: no block is re-read
        nonlocal at, last
        while opened and at < upto and (line := _LINE_AFTER.match(text, at)):
            while line[2] and opened and opened[-1][5] >= len(line[1]):
                opened.pop()[5] = last
            at = line.end()
            last = at if line[2] else last

    for k0, k1, v0, v1, a, column in found:
        if not _PAIR_GATE.search(_trigger_view(text[k0:k1])):
            continue
        if not bol <= a < eol:  # a line's pairs share its end
            bol, eol = a, _LINE_REST.match(text, a).end()
        regions.append([k0, k1, v0, v1, a, eol])
        if column >= 0:  # a block: open until a line no deeper than `value`
            close(eol)
            at = last = eol
            regions[-1][5] = column
            opened.append(regions[-1])
    close(len(text) + 1)
    for region in opened:
        region[5] = last
    return sorted((tuple(r) for r in regions if r[5] > r[4]), key=lambda r: r[2])


def _pair_view(
    text: str, source: str, regions: List[_Pair]
) -> Tuple[str, List[List[int]]]:
    """``source`` (``text``, or ``text`` masked) with each pair's ``value``
    token written as its key word, where ``source`` holds both as written (a
    second pass reads no pair it masked), so each value is read in place as
    ``<key>: <value>`` is; and for each pair written, ``[key start, key end,
    shift after it, token start, token end, value start, value end]``: the
    key, the shift and the value in the view, the token in ``text``."""
    pieces, marks, at, shift = [], [], 0, 0
    for k0, k1, v0, v1, a, b in regions:
        if v0 < at or source[k0:k1] != text[k0:k1] or source[v0:v1] != "value":
            continue
        pieces += [source[at:v0], text[k0:k1]]
        key = v0 + shift
        shift += k1 - k0 - (v1 - v0)
        marks.append([key, v1 + shift, shift, v0, v1, a, b])
        at = v1
    tokens = [mark[4] for mark in marks]
    for mark in marks:  # the value, in the view: past every token before it
        mark[5:] = [x + marks[bisect.bisect_right(tokens, x) - 1][2] for x in mark[5:]]
    return "".join(pieces) + source[at:], marks


def _from_view(marks: List[List[int]], keys: List[int], x: int, start: bool) -> int:
    """The position in ``text`` of view position ``x`` (``_pair_view``): in a
    key word written there (its edges included), its token's end for a
    span's start, else its start: no span starts or ends inside a token, and
    one that runs over a key word covers its token."""
    n = (bisect.bisect_right if start else bisect.bisect_left)(keys, x)
    if n < len(marks) and marks[n][0] < x + start:
        return marks[n][4 if start else 3]
    return x - (marks[n - 1][2] if n else 0)


def _pair_reads(
    patterns: Sequence[RedactionPattern],
    text: str,
    source: str,
    regions: List[_Pair],
    twice: Callable[[], bool],
) -> Optional[List[RedactionSpan]]:
    """What ``patterns`` read in ``source``'s pair view (``_pair_view``):
    spans of ``text``, each clipped to the value characters it touches, one
    piece for overlapping values (a line's, or one nested in another's); a
    key word never starts or ends a span, and one a span runs over (a pair
    nested in a value read whole) is covered as its token. A read outside its
    own pair's value is kept where it lies in another gated pair's value, so
    it can depend on that pair's name (#3474); no character of a pair's own
    value is lost, and the read only adds to main's. None where ``twice``
    refuses."""
    view, marks = _pair_view(text, source, regions)
    if not marks:
        return []
    read = find_redaction_spans(view, patterns, twice)
    if read is None:
        return None
    keys, values, found = [mark[1] for mark in marks], _merged(marks, 5), []
    ends = [b for _, b in values]
    for span in read:
        n = bisect.bisect_right(ends, span.start)
        while n < len(values) and values[n][0] < span.end:
            a, b = values[n]
            start = _from_view(marks, keys, max(span.start, a), True)
            stop = _from_view(marks, keys, min(span.end, b), False)
            found += (
                [RedactionSpan(start, stop, span.entity_type)] if start < stop else []
            )
            n += 1
    return found


def _merged(regions: List[Any], at: int) -> List[List[int]]:
    """The ranges ``region[at:at + 2]`` of ``regions``, sorted, overlapping
    ones merged: a value nested in another's, or a line's shared end."""
    merged: List[List[int]] = []
    for a, b in sorted(region[at : at + 2] for region in regions):
        if merged and a < merged[-1][1]:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


def _view_readers(
    text: str, patterns: Sequence[RedactionPattern], masked: str
) -> List[Any]:
    """Each reading of views outside the main one (``_viewed``), for
    ``text``: its regions, the characters it reads in ``text``, and its read
    (``text``, the source it reads, the regions, ``twice``). The pairs
    ``masked`` (``text`` masked by the reading's spans) opens and ``text``
    does not are read too, as a second pass finds them (#3494): a mark
    standing for the span a ``name`` is glued to."""
    lists, pairs = _list_regions(text, patterns), _pair_regions(text)
    opened = _opened_pairs(masked, pairs) if masked != text else []
    reads = functools.partial(_pair_reads, patterns)
    return [  # each value character read once, however many pairs share it
        (lists, [item for region in lists for item in region], _list_reads),
        (pairs, _merged(pairs, 4), reads),
        (opened, _merged(opened, 4), reads),
    ]


def _opened_pairs(source: str, pairs: List[_Pair]) -> List[_Pair]:
    """The pairs of ``source`` whose key and token are none of ``pairs``'."""
    known = {pair[:4] for pair in pairs}
    return [pair for pair in _pair_regions(source) if pair[:4] not in known]


#: A character a mark stands in for where it glues a pair's ``name`` to a
#: span (``_PAIRS``' look-behinds): the pairs a second pass would open.
_GLUED_NAME = re.compile(r"""[\w.:\\-](?=(?:\\?+["'])?name)""")


def _view_units(text: str) -> int:
    """What ``_viewed`` reads of ``text`` in one source, before the nesting
    levels ``read_units`` multiplies it by: for each item of a list over
    lines, its content's length and 4; for the pairs, their view as
    ``read_units`` counts a text, and so for the pairs a mark could open,
    each ``name`` glued to a span (``_GLUED_NAME``, #3494)."""
    lists = _list_regions(text, ARGUMENT_LIST_PATTERNS)
    pairs = _pair_regions(text)
    glued = _GLUED_NAME.sub(">", text) if "name" in text else text
    units = 0
    for regions in (pairs, _opened_pairs(glued, pairs) if glued != text else []):
        view, marks = _pair_view(text, text, regions)
        units += len(view) * (3 if _may_swallow(view) else 1) if marks else 0
    return units + sum(b - a + 4 for region in lists for a, b in region)


def _viewed(
    text: str,
    patterns: Sequence[RedactionPattern],
    spans: List[RedactionSpan],
    twice: Optional[Callable[[], bool]],
) -> Optional[List[RedactionSpan]]:
    """``spans`` joined with what each reading of ``_view_readers`` reads, on
    ``text`` and, where ``spans`` mask a character it reads, on ``text``
    masked by them; None where ``twice`` refuses. The one place that decides
    when a view is read raw and masked, asks ``twice`` (at most once a call,
    shared by every view), joins, and is charged (``_view_units``). A view's
    own reading reads no view, and what it reads stands whole in the join,
    which is then read to its fixed point (``_settled``, #3494)."""
    if getattr(_KEPT, "viewing", False):
        return spans
    asked: List[bool] = []

    def once() -> bool:
        if not asked:
            asked.append(twice is None or twice())
        return asked[0]

    def read(reader: Callable[..., Any], source: str, regions: List[Any]) -> Any:
        _KEPT.viewing = True
        try:
            return reader(text, source, regions, once)
        finally:
            _KEPT.viewing = False

    found: List[RedactionSpan] = []
    masked = _masked(text, spans) if spans else text
    for regions, reads, reader in _view_readers(text, patterns, masked):
        if not regions:
            continue
        got = read(reader, text, regions)
        if got is not None and any(masked[a:b] != text[a:b] for a, b in reads):
            more = read(reader, masked, regions)
            got = None if more is None else got + more
        if got is None:
            return None
        found += got
    if not found:
        return spans
    return _settled(text, patterns, _joined(text, patterns, spans, found, True))


def _reading(text: str, patterns: Sequence[RedactionPattern]) -> List[RedactionSpan]:
    """One reading of ``text`` by ``patterns`` (``find_redaction_spans``)."""
    every, rest, added = _without_added(patterns)
    spans, unkeyed = _swallowed(text, rest, _find(text, rest, 0))
    with decoding_kept():
        first, header, second = _swallowed_decoded(text, rest, 0)
        spans = _opened(text, rest, _joined(text, rest, spans, first))
        if second:
            spans = _joined(text, rest, spans, second)
        if unkeyed or header:
            spans = _joined(text, rest, spans, unkeyed + header)
        joined = False
        for family in added:  # each in turn, in table order (#3494)
            found = _added(text, every, rest, family, spans, 0)
            if found:
                spans, joined = _joined(text, every, spans, found), True
        return _settled(text, patterns, spans) if joined else spans


def _settled(
    text: str, patterns: Sequence[RedactionPattern], spans: List[RedactionSpan]
) -> List[RedactionSpan]:
    """``spans``, which a join grew (the added families', or the views'),
    joined with what the rest of ``patterns`` and each added family read in
    ``text`` masked by them, as a second pass reads it, while that grows
    them (#3494), at most ``_MAX_MASKED_ROUNDS`` times: a join is read to
    its fixed point."""
    _, rest, added = _without_added(patterns)
    for _round in range(_MAX_MASKED_ROUNDS):
        masked = _masked(text, spans)
        found = _find(masked, rest, 0)
        for family in added:
            found += _added(masked, patterns, rest, family, [], 0)
        grown = _joined(text, patterns, spans, found) if found else spans
        if [(g.start, g.end) for g in grown] == [(g.start, g.end) for g in spans]:
            break
        spans = grown
    return spans


#: Each pattern set's added families (``RedactionPattern.added``), by the
#: set's identity: the set, the set without them, and each family's
#: priorities in it, in table order.
_WITHOUT_ADDED: Dict[int, Tuple[Sequence[RedactionPattern], Any, Any]] = {}

#: The words of the families the table adds, as their patterns read them,
#: each where a key can end at it (not `PASS` in `DB_PASSWORD`): a line
#: holding none of them, as written, holds none of their keys (one spelled
#: with a ``\\u`` escape is not read). Each starts with its literal, so a
#: scan finds it at memory speed.
_ADDED_WORDS = (
    re.compile(r"PASS(?<=[A-Z0-9]_PASS)(?![A-Za-z0-9])"),
    re.compile(r"passcode(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(
        r"_AUTH(?![A-Za-z0-9])(?:"
        + "|".join(f"(?<={name})" for name in _AUTH_VARIABLES)
        + ")"
    ),
)


def _without_added(patterns: Sequence[RedactionPattern]) -> Tuple[Any, Any, Any]:
    """``patterns``, ``patterns`` without the added families (the same tuple
    per set, so the caches by identity hold) and each family's priorities,
    in table order."""
    cached = _WITHOUT_ADDED.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        marks = sorted({p.added for p in patterns if p.added})
        added = tuple(
            frozenset(i for i, p in enumerate(patterns) if p.added == mark)
            for mark in marks
        )
        rest = tuple(p for p in patterns if not p.added) if added else patterns
        cached = _WITHOUT_ADDED[id(patterns)] = (patterns, rest, added)
    return cached


def _added(
    text: str,
    patterns: Sequence[RedactionPattern],
    rest: Sequence[RedactionPattern],
    added: FrozenSet[int],
    spans: List[RedactionSpan],
    level: int,
) -> List[RedactionSpan]:
    """What the added families read in ``text`` beside ``spans`` (``rest``'s
    reading of it), on the lines holding one of their words: raw and masked
    by ``spans``, and at each decoded level beside that level's reading,
    mapped to raw (``_mapped``)."""
    lines = _lines_holding(text)
    if not lines:
        return []
    candidates: List[_Candidate] = []
    _detect(text, patterns, lines, candidates=candidates, only=added)
    if spans:
        _detect(
            _masked(text, spans),
            patterns,
            lines,
            candidates=candidates,
            only=added,
            spans=spans,
        )
    found = [RedactionSpan(c[0], -c[1], c[3]) for c in sorted(set(candidates))]
    if level < _DECODED_LEVELS and _may_decode(text, patterns):
        decoded, starts, pieces = _decoded(text)
        if any(word.search(decoded) for word in _ADDED_WORDS):
            spans = _find(decoded, rest, level + 1)
            below = _added(decoded, patterns, rest, added, spans, level + 1)
            found += _mapped(below, starts, pieces)
    return found


def _lines_holding(text: str) -> List[Tuple[int, int]]:
    """The whole lines of ``text`` holding an added word (``_ADDED_WORDS``),
    newline included, in order."""
    lines: List[Tuple[int, int]] = []
    at = sorted(m.start() for word in _ADDED_WORDS for m in word.finditer(text))
    for position in at:
        if lines and position < lines[-1][1]:
            continue
        start = text.rfind("\n", 0, position) + 1
        newline = text.find("\n", position)
        lines.append((start, len(text) if newline == -1 else newline + 1))
    return lines


def _find(
    text: str, patterns: Sequence[RedactionPattern], level: int
) -> List[RedactionSpan]:
    """``find_redaction_spans`` on a text ``level`` decodings deep."""
    if not text:
        return []
    candidates: List[_Candidate] = []
    scanned: Set[int] = set()
    raw = spans = _read(text, patterns, candidates, scanned)
    if level >= _DECODED_LEVELS or not _may_decode(text, patterns):
        return spans
    # The raw text, then the masked text, as a second pass reads it: a span
    # over a quote changes which literals there are. Only the whole text
    # does: a level below reads once a round, so the work is linear in depth.
    view = text
    for _round in range(_MAX_MASKED_ROUNDS if level == 0 else 1):
        ends = [span.end for span in spans]
        added = [
            candidate
            for candidate in _decoded_candidates(view, patterns, level)
            if not _within_a_span(spans, ends, candidate[0], -candidate[1])
        ]
        if added:
            rest = added
            late = [c for c in added if _left_open(text, c)]
            if late and len(late) < len(added):  # the round's others settle first
                cut = set(late)
                candidates += [c for c in added if c not in cut]
                spans = _settle(text, patterns, candidates, scanned)
                ends = [span.end for span in spans]
                rest = [c for c in late if not _within_a_span(spans, ends, c[0], -c[1])]
            if rest:
                candidates += rest
                spans = _settle(text, patterns, candidates, scanned)
        elif view is not text or not spans:
            break
        view = _masked(text, spans)
    else:  # still adding: the lines it touched, whole, as ``_settle`` fails
        if level == 0:
            grew = [RedactionSpan(c[0], -c[1], c[3]) for c in sorted(added)]
            spans = _whole_lines(text, spans, grew, candidates)
    return _typed_as(spans, raw)


def _left_open(text: str, candidate: _Candidate) -> bool:
    """Whether ``candidate`` opens, past backslashes, with a quote it never closes."""
    body = text[candidate[0] : -candidate[1]].lstrip("\\")
    return body[:1] in ("'", '"') and body[0] not in body[1:]


def _typed_as(
    spans: List[RedactionSpan], raw: List[RedactionSpan]
) -> List[RedactionSpan]:
    """``spans``, each holding a span of ``raw`` typed as the first it holds:
    a value the raw reading typed keeps its placeholder."""
    typed, index = [], 0
    for span in spans:
        while index < len(raw) and raw[index].end <= span.start:
            index += 1
        if index < len(raw) and raw[index].start < span.end:
            span = RedactionSpan(span.start, span.end, raw[index].entity_type)
        typed.append(span)
    return typed


def _within_a_span(spans: List[RedactionSpan], ends: List[int], a: int, b: int) -> bool:
    index = bisect.bisect_right(ends, a)
    return index < len(spans) and spans[index].start <= a and b <= ends[index]


#: The shipped grammar's triggers, where ``_swallowed`` looks for a key a
#: value run swallowed, whatever set it reads (#3229), but an address's (a
#: digit first: ``10.``, which starts no key), a ``keyless`` pattern's, an
#: ``added`` family's (#3494: so the views cut where main's do), and one
#: holding a backslash (the URL shapes' ``:\/\/``, #3291: the view's walk-back
#: stops at an escape, so it would cut a URL's scheme from its value):
#: in the trigger view.
_KEY_TRIGGERS = sorted(
    {
        t
        for p in SANITIZER_PATTERNS
        if not p.keyless and not p.added
        for t in p.triggers
        if t > "9" and "\\" not in t
    }
)
_KEY_TRIGGER = _Deferred("|".join(map(re.escape, _KEY_TRIGGERS)), 0)
#: The pairs' gate (``_pair_regions``): no set reads a key word holding none of
#: these, the key triggers and the added families' (#3494), as a key. What a
#: pair's reading covers outside its own value is kept where it lies in
#: another gated pair's value or block, so it can depend on
#: that pair's name and differ from ungated there (#3474): gated = ungated is
#: claimed only for a pair inside no other pair's value or block; a later pair
#: on a line is inside the earlier one's value, which runs to the line's end,
#: as is one in another's quoted one-line value.
_PAIR_TRIGGERS = sorted(
    {*_KEY_TRIGGERS, *(t for p in SANITIZER_PATTERNS if p.added for t in p.triggers)}
)
_PAIR_GATE = _Deferred("|".join(map(re.escape, _PAIR_TRIGGERS)), 0)
_LONGEST_TRIGGER = max(map(len, _KEY_TRIGGERS))
_ESCAPED = _Deferred(ESCAPE_BOUNDARY, 0)


def _keys_in(text: str) -> Tuple[Any, str]:
    """The trigger search for ``text`` and the text it reads, index for index."""
    return _KEY_TRIGGER, _trigger_view(text)


def _may_swallow(text: str) -> bool:
    """Whether ``text`` holds two triggers: a swallowed key needs its own and
    that of the key or shape whose run swallowed it."""
    keys, view = _keys_in(text)
    hits = keys.finditer(view)  # non-overlapping: one per key
    return next(hits, None) is not None and next(hits, None) is not None


#: A word, then a key's separator, ending where a span starts. A quoted value
#: is read whole already, and its closing quote is no key's value.
_KEY_BEFORE = re.compile(r"""([\w.-]++)["']?+[ \t]*+(?:=>?|:)[ \t]*+\Z""")


_TO_A_BLANK = re.compile(r"\S*+")


def _separator_before(text: str, keys: Any, view: str, span: RedactionSpan) -> int:
    """Where the separator of a key holding a trigger starts, when ``span`` is
    that key's whole value run (``user_token=``), so blanking it loses no read
    past the span; otherwise -1."""
    start = span.start
    if _TO_A_BLANK.match(text, start, span.end + 1).end() != span.end:
        return -1
    before = _KEY_BEFORE.search(text, max(start - 80, 0), start)
    if before is None or keys.search(view, before.start(1), before.end(1)) is None:
        return -1
    return before.end(1)


def _key_in(text: str, keys: Any, view: str, span: RedactionSpan) -> Tuple[int, int]:
    """The last trigger that starts in ``span`` (-1 if none) and where the
    word it is in starts, back to the span's start or an escape."""
    last = _last_triggers(keys, view, span)[0]
    return last, _word_start(text, span, last)


def _last_triggers(keys: Any, view: str, span: RedactionSpan) -> Tuple[int, int]:
    """The last trigger that starts in ``span``, and the last but a private
    key's (``_UNKEYED``), each -1 if none. A span is scanned again only when
    its last trigger is that word."""
    last = _last_trigger(keys, view, span, False)
    if last is None:
        return -1, -1
    if not _UNKEYED_WORD.fullmatch(last.group()):
        return last.start(), last.start()
    keyed = _last_trigger(keys, view, span, True)
    return last.start(), -1 if keyed is None else keyed.start()


def _last_trigger(keys: Any, view: str, span: RedactionSpan, keyed: bool) -> Any:
    """The last trigger match that starts in ``span`` (with ``keyed``, the
    last but ``_UNKEYED``), or None."""
    last = None
    end = span.end + _LONGEST_TRIGGER - 1
    for hit in keys.finditer(view, span.start, end):
        if hit.start() >= span.end:
            break
        if not keyed or not _UNKEYED_WORD.fullmatch(hit.group()):
            last = hit
    return last


def _word_start(text: str, span: RedactionSpan, last: int) -> int:
    """Where the word holding the trigger at ``last`` starts, back to the
    span's start or an escape."""
    key = last
    while key > span.start and text[key - 1] in _WORD_CHARS:
        if _ESCAPED.match(text, key):  # ``\n``, ``%0A``: a boundary
            break
        key -= 1
    return key


#: The trigger no key is: the private key patterns' header word (#3276). The
#: first view takes it as a key, so a key before it in the span, or the value
#: of a key reopened before a header span, is stood in; ``_swallowed`` also
#: reads the view in which it is none.
_UNKEYED = "private key"
#: ``_UNKEYED`` as a trigger hit in the view spells it.
_UNKEYED_WORD = re.compile(re.escape(_UNKEYED), _I)


def _swallowed(
    text: str, patterns: Sequence[RedactionPattern], spans: List[RedactionSpan]
) -> Tuple[List[RedactionSpan], List[RedactionSpan]]:
    """``spans`` settled with what ``_read`` finds in one view of ``text``
    (#3229): in each span, the part before the last trigger that starts in it
    (with the word it is in), and up to four characters before the span, is
    written as ``_masked`` writes a stand-in, then a blank (``<XX…X> ``), so a
    key a value run swallowed is a key again and nothing reads the stand-in.
    What the view finds from the first such key on adds, naming a value. A
    text holding fewer than two triggers, or no such key, is not read again.
    The triggers are the shipped grammar's, whatever ``patterns`` declares,
    so a set's own stay a cost (``_detect``): an ungated set finds what its
    gated one does. A key that starts a span is the second view's
    (``_opened``).

    Second, what the same view reads when a private key's header word is no
    key (``_UNKEYED``, #3276): each span cut at its last other trigger, so a
    key the header's word stood in is one again. It is read only when the
    header moves a cut at or after that reading's first stand-in (before it,
    nothing the reading keeps can differ), and the caller merges it last,
    after the second view, so every view stands and this only adds."""
    if not spans or not _may_swallow(text):
        return spans, []
    keys, view = _keys_in(text)
    cuts = [_last_triggers(keys, view, span) for span in spans]
    settled = spans
    stood, first, _ = _stood_in(text, spans, [last for last, _ in cuts])
    if stood is not None:
        found = _read(stood, patterns, [], set())
        settled = _joined(text, patterns, spans, [f for f in found if f.start >= first])
    if all(last == keyed for last, keyed in cuts):
        return settled, []
    stood, first, cut_from = _stood_in(text, spans, [keyed for _, keyed in cuts])
    if stood is None or all(last == keyed for last, keyed in cuts[cut_from:]):
        return settled, []
    found = _read(stood, patterns, [], set())
    return settled, [f for f in found if f.start >= first]


def _stood_in(
    text: str, spans: List[RedactionSpan], triggers: List[int]
) -> Tuple[Optional[str], int, int]:
    """``text`` with each span's part before its trigger in ``triggers``
    stood in (``_swallowed``), index for index, where its first stand-in
    starts, and the index of the first span stood in; None if none is."""
    pieces: List[str] = []
    position = first = 0
    cut_from = len(spans)
    for index, (span, last) in enumerate(zip(spans, triggers)):
        key = _word_start(text, span, last)
        # Up to four characters before the span (the outer key's separator)
        # join the stand-in, so the shortest is still ``<X> ``.
        start = min(span.start, key - 4)
        if last >= 0 and key > span.start and start >= position:
            stand_in = "<" + "X" * (key - start - 3) + ">"
            pieces += [text[position:start], stand_in, " "]
            position, first = key, first or key
            cut_from = min(cut_from, index)
    if not pieces:
        return None, 0, cut_from
    return "".join(pieces) + text[position:], first, cut_from


def _opened(
    text: str, patterns: Sequence[RedactionPattern], spans: List[RedactionSpan]
) -> List[RedactionSpan]:
    """``spans`` settled with what a second view adds (#3311): a key that
    starts a span is a key again when the span is the whole value run of a key
    holding a trigger right before it. That key's separator is blanked, and
    nothing else, and the view is the text from that separator to the line's
    end, read after ``_swallowed``'s view has settled: every such line in one
    pass, joined as the decoded literals are (``_BETWEEN``), so no read
    crosses from one line into the next. The block and line patterns are not
    read: their value is on a line the view does not hold. A read stands only
    from the first such key of its line on, short of the line's end (a
    ``\r`` before its newline included), and where it touches at most one
    span, a read ending in a blanked separator touching the span after it;
    so every span it is given stands. ``spans`` are settled: the second view
    is merged last (``find_redaction_spans``). A text holding fewer than two
    triggers is not read again."""
    if not spans or not _may_swallow(text):
        return spans
    keys, view = _keys_in(text)
    regions: List[List[Any]] = []  # [start, end, blanks]
    newline = -1  # the line end at or after the last span's end: one search a line
    for span in spans:
        last, key = _key_in(text, keys, view, span)
        if last < 0 or key != span.start:
            continue
        start = _separator_before(text, keys, view, span)
        if start < 0:
            continue
        if newline < span.end:
            newline = text.find("\n", span.end) % (len(text) + 1)
        end = newline
        if end > span.end and text[end - 1] == "\r":
            end -= 1
        if regions and start <= regions[-1][1]:
            regions[-1][1] = max(regions[-1][1], end)
            regions[-1][2].append((start, key))
        else:
            regions.append([start, end, [(start, key)]])
    if not regions:
        return spans
    lines: List[str] = []
    begins: List[int] = []  # where each line begins in the view
    at = 0
    for start, end, blanks in regions:
        pieces, position = [], start
        for blank, key in blanks:
            pieces += [text[position:blank], " " * (key - blank)]
            position = key
        lines.append("".join(pieces) + text[position:end])
        begins.append(at)
        at += len(lines[-1]) + len(_BETWEEN)
    found: List[RedactionSpan] = []
    ends = [span.end for span in spans]
    for f in _read(_BETWEEN.join(lines), _on_a_line(patterns), [], set()):
        index = bisect.bisect_right(begins, f.start) - 1
        start, end, blanks = regions[index]
        a, b = f.start - begins[index] + start, f.end - begins[index] + start
        if a >= end or b > end + 1 or a < blanks[0][1]:  # past the line's end
            continue
        # A read ending in a blank the view wrote is glued to the key after it.
        blank = bisect.bisect_right(blanks, (b, len(text))) - 1
        reach = blanks[blank][1] if blank >= 0 and b <= blanks[blank][1] else b
        if not _bridges(spans, ends, a, reach):
            found.append(RedactionSpan(a, min(b, end), f.entity_type))
    return _joined(text, patterns, spans, found) if found else spans


_ON_A_LINE: Dict[
    int, Tuple[Sequence[RedactionPattern], Tuple[RedactionPattern, ...]]
] = {}


def _on_a_line(patterns: Sequence[RedactionPattern]) -> Tuple[RedactionPattern, ...]:
    """``patterns`` but the block and line ones, the same tuple per set, so
    ``_read``'s cache by identity holds."""
    cached = _ON_A_LINE.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        kept = tuple(p for p in patterns if p.scope not in ("block", "line"))
        cached = _ON_A_LINE[id(patterns)] = (patterns, kept)
    return cached[1]


def _bridges(spans: List[RedactionSpan], ends: List[int], a: int, b: int) -> bool:
    """Whether ``a``..``b`` touches two of ``spans`` (overlaps or is glued to
    each), so joining it would merge them under the first one's type."""
    index = bisect.bisect_left(ends, a)
    return index + 1 < len(spans) and spans[index + 1].start <= b


def _joined(
    text: str,
    patterns: Sequence[RedactionPattern],
    spans: List[RedactionSpan],
    found: List[RedactionSpan],
    whole: bool = False,
) -> List[RedactionSpan]:
    """``spans`` settled with what ``found`` adds, each naming a value: they
    stand whole, typed as they were, so it only adds. ``whole``: each of
    ``found`` stands whole too, as a token does in ``_merge``."""
    ends = [span.end for span in spans]
    stops, starts = set(ends), {span.start for span in spans}  # 0 can be both
    added = [  # one glued to a span joins it: two placeholders read as one
        (a - (a in stops), -b - (b in starts), len(patterns), f.entity_type, not whole)
        for f in found
        for a, b in [(f.start, f.end)]
        if not _within_a_span(spans, ends, a, b)
    ]
    if not added:
        return spans
    # They settle with ``spans`` whole, apart from the reading that made them.
    own = [(s.start, -s.end, -1, s.entity_type, False) for s in spans]
    every = set(range(len(patterns)))
    return _typed_as(_settle(text, patterns, own + added, every), spans)


def _swallowed_decoded(
    text: str, patterns: Sequence[RedactionPattern], level: int
) -> Tuple[List[RedactionSpan], List[RedactionSpan], List[RedactionSpan]]:
    """What ``_swallowed`` adds to ``_find`` at each decoded level of ``text``,
    what it reads with a private key's header word no key, and what ``_opened`` adds to the first,
    each mapped to raw (``_mapped``). A level holding under two triggers adds
    nothing, so it is not read; the levels below it still are."""
    if level >= _DECODED_LEVELS or not _may_decode(text, patterns):
        return [], [], []
    decoded, starts, pieces = _decoded(text)
    view: List[RedactionSpan] = []
    header: List[RedactionSpan] = []
    second: List[RedactionSpan] = []
    if _may_swallow(decoded):
        spans = _find(decoded, patterns, level + 1)
        found, header = _swallowed(decoded, patterns, spans)
        opened = _opened(decoded, patterns, found)
        view = [] if found is spans else found
        second = [] if opened is found else opened
    below, below_header, below_second = _swallowed_decoded(decoded, patterns, level + 1)
    return (
        _mapped(view + below, starts, pieces),
        _mapped(header + below_header, starts, pieces),
        _mapped(second + below_second, starts, pieces),
    )


def _read(
    text: str,
    patterns: Sequence[RedactionPattern],
    candidates: List[_Candidate],
    seen: Set[int],
) -> List[RedactionSpan]:
    """The raw reading, both phases; ``seen`` gets the patterns scanned."""
    cached = _PHASES.get(id(patterns))
    if cached is None or cached[0] is not patterns:
        suffixed = frozenset(i for i, p in enumerate(patterns) if p.suffix)
        rest = frozenset(range(len(patterns))) - suffixed if suffixed else None
        keyed = {
            patterns[i].triggers for i in rest or () if patterns[i].scope == "keyed"
        }
        shared = frozenset(patterns[i].triggers for i in suffixed)
        twins = shared if shared <= keyed else None
        cached = _PHASES[id(patterns)] = (patterns, suffixed, rest, twins)
    _patterns, suffixed, rest, twins = cached
    scanned = _detect(text, patterns, candidates=candidates, only=rest)
    seen |= scanned
    spans = _settle(text, patterns, candidates, scanned)
    if not suffixed:
        return spans
    if twins is not None and not any(patterns[i].triggers in twins for i in scanned):
        return spans
    present = _detect(text, patterns, candidates=candidates, only=suffixed)
    seen |= present
    if not present:
        return spans
    return _settle(text, patterns, candidates, scanned | present)


def _settle(
    text: str,
    patterns: Sequence[RedactionPattern],
    candidates: List[_Candidate],
    scanned: Set[int],
) -> List[RedactionSpan]:
    """The masked rounds over ``candidates`` (``find_redaction_spans``): the
    ``scanned`` patterns run on the masked text until the spans stop
    growing, or past ``_MAX_MASKED_ROUNDS`` the lines still growing are
    redacted whole."""
    spans = _merge(candidates, text)
    grew = spans
    for _round in range(_MAX_MASKED_ROUNDS):
        if not spans:
            return spans
        # A stand-in only removes text, so no pattern absent from the text
        # can match the masked text; and it changes what a scan reads only on
        # the lines it sits on. Every span is masked, so a round that adds no
        # candidate found nothing new. A round adds only what ``candidates``
        # does not hold (#3325): each match is held once, however many
        # rounds and phases read it.
        added: List[_Candidate] = []
        _detect(
            _masked(text, spans),
            patterns,
            _lines_of(text, spans),
            candidates=added,
            only=scanned,
            spans=spans,
            held=candidates,
        )
        if not added:
            return spans
        candidates += added
        grown = _merge(candidates, text)
        if [(s.start, s.end) for s in grown] == [(s.start, s.end) for s in spans]:
            return grown
        before = {(s.start, s.end) for s in spans}
        grew = [s for s in grown if (s.start, s.end) not in before]
        spans = grown
    return _whole_lines(text, spans, grew, candidates)


def _held(candidates: List[_Candidate], candidate: _Candidate) -> bool:
    """Whether ``candidates``, sorted, hold ``candidate``."""
    index = bisect.bisect_left(candidates, candidate)
    return index < len(candidates) and candidates[index] == candidate


def _whole_lines(
    text: str,
    spans: List[RedactionSpan],
    grew: List[RedactionSpan],
    candidates: List[_Candidate],
) -> List[RedactionSpan]:
    """``spans`` with each line ``grew`` touches redacted whole: closed."""
    ends = [span.end for span in spans]
    for start, end in _lines_of(text, grew):
        stop = end - 1 if text[end - 1 : end] == "\n" else end
        first = spans[bisect.bisect_right(ends, start)]
        candidates.append((start, -stop, -1, first.entity_type, False))
    return _merge(candidates, text)


# --- the decoded reading: JSON string literals (#3212) ------------------------

#: How many levels of JSON string literals the decoded reading opens: a log
#: line holding JSON that holds JSON is two. Past them a text is read raw.
_DECODED_LEVELS = 4
#: What the literal scanner stops at: a quote, a backslash, a newline.
_LITERAL_MARK = _Deferred(r'["\\\n]', 0)
#: A JSON ``\\u`` escape: a surrogate pair, or one code unit.
_JSON_U_ESCAPE = _Deferred(
    r"\\u(?:([dD][89abAB]HH)\\u([dD][c-fC-F]HH)|(HHHH))".replace("H", "[0-9a-fA-F]"),
    0,
)
#: A run of backslashes before a quote, from its first backslash.
_QUOTE_RUN = _Deferred(r'(?<!\\)\\++"', 0)
#: A run of backslashes before a ``/``, from its first backslash.
_ESCAPED_SLASH = _Deferred(r"(?<!\\)\\++/", 0)
#: What one decoded level costs, in readings of the text (``read_units``).
_UNITS_PER_LEVEL = 4
_UNESCAPED = dict(zip('"\\/bfnrt', '"\\/\b\f\n\r\t'))
#: What joins the decoded literals, read in one pass: no pattern reads across
#: a blank line, nor a block or a private key across a `-----` line.
_BETWEEN = "\n\n-----\n\n"
#: A decoded piece: its text, raw ``(start, end)``, and whether it is plain (each
#: character its own), one escape (each character all of it) or ``_BETWEEN``.
_Piece = Tuple[str, int, int, Optional[bool]]


def _literals(text: str) -> List[Tuple[int, int]]:
    """``(start, end)`` of each run between quotes holding an escaped quote:
    the body of a JSON string literal holding JSON, in one phase or the
    other. A run with only other escapes (sed's ``\\/``, ``\\n``, a Windows
    path) holds no JSON, and is left to the raw reading. A window can start
    inside a literal, so a line is read in both: starting outside a
    literal, its bodies are every other run, and starting inside, the rest.
    A backslash escapes what follows it, and a newline ends a literal, as
    none holds one; a ``\\`` before a newline is no part of it. One
    non-backtracking character-class scan (``_LITERAL_MARK``), so an
    unterminated literal is linear."""
    found: List[Tuple[int, int]] = []
    begin, quoted, skip = 0, False, 0
    for mark in _LITERAL_MARK.finditer(text):
        at = mark.start()
        if at < skip:
            continue
        after = text[at + 1 : at + 2]
        if text[at] == "\\" and after != "\n":
            quoted, skip = quoted or after == '"', at + 2
            continue
        if quoted:  # a quote, a newline, or `\` before one ends the run
            found.append((begin, at))
        begin, quoted = at + 1, False
    if quoted:
        found.append((begin, len(text)))
    return found


_KEPT = threading.local()


@contextlib.contextmanager
def decoding_kept() -> Iterator[None]:
    """Within it, a text's literals are decoded once in this thread, however
    many pattern sets read it: the runbook gate reads one body by each shape."""
    outer = getattr(_KEPT, "texts", None)
    _KEPT.texts = {} if outer is None else outer  # one open is kept
    try:
        yield
    finally:
        _KEPT.texts = outer


def _decoded(text: str) -> Tuple[str, List[int], List[_Piece]]:
    """``_decoding(text)``, once per text within ``decoding_kept``."""
    kept = getattr(_KEPT, "texts", None)
    if kept is None:
        return _decoding(text)
    if text not in kept:
        kept[text] = _decoding(text)
    return kept[text]


def _decoding(text: str) -> Tuple[str, List[int], List[_Piece]]:
    """The literals ``_literals`` finds, each decoded (``_decode``), joined by
    ``_BETWEEN``; the decoded start of each piece; and the pieces."""
    pieces: List[_Piece] = []
    for start, end in _literals(text):
        if pieces:
            pieces.append((_BETWEEN, start, start, None))
        _decode(text, start, end, pieces)
    starts = list(itertools.accumulate(len(piece[0]) for piece in pieces))
    return "".join(piece[0] for piece in pieces), [0] + starts, pieces


def _decode(text: str, start: int, end: int, pieces: List[_Piece]) -> None:
    """``text[start:end]`` decoded per JSON, onto ``pieces`` (``_Piece``).
    What JSON does not define is kept raw, never raised: a lone surrogate as
    one escape, the backslash of ``\\x`` or ``\\u12`` as text."""
    position = start
    while position < end:
        slash = text.find("\\", position, end)
        stop = end if slash == -1 else slash
        if stop > position:
            pieces.append((text[position:stop], position, stop, True))
        if stop == end:
            break
        value = _UNESCAPED.get(text[slash + 1 : slash + 2])
        escape = None if value else _JSON_U_ESCAPE.match(text, slash, end)
        if not (value or escape):  # undefined: the backslash is text
            pieces.append(("\\", slash, slash + 1, True))
            position = slash + 1
            continue
        position = escape.end() if escape else slash + 2
        if escape and escape.group(1):
            high, low = int(escape.group(1), 16), int(escape.group(2), 16)
            value = chr(0x10000 + (high - 0xD800) * 0x400 + low - 0xDC00)
        elif escape and not 0xD800 <= int(escape.group(3), 16) < 0xE000:
            value = chr(int(escape.group(3), 16))
        pieces.append((value or text[slash:position], slash, position, False))


def _may_decode(text: str, patterns: Sequence[RedactionPattern]) -> bool:
    """Whether ``text`` holds an escaped quote, and its decoded literals may
    hold what ``patterns`` read: but for ``\\u``, decoding only drops the
    backslash before a quote, a backslash or a ``/``, or writes a control."""
    if '\\"' not in text:
        return False
    return "\\u" in text or _may_match_raw(_ESCAPED_SLASH.sub("/", text), patterns)


def json_unescaped(text: str) -> str:
    """``text`` with its JSON escapes decoded, level by level, as deep as the
    decoded reading reads: what a span of it holds, read as written."""
    for _level in range(_DECODED_LEVELS):
        if "\\" not in text:
            break
        pieces: List[_Piece] = []
        _decode(text, 0, len(text), pieces)
        text = "".join(piece[0] for piece in pieces)
    return text


def read_units(text: str) -> int:
    """What ``find_redaction_spans`` reads of ``text``, in characters,
    estimated: the text, and ``_UNITS_PER_LEVEL`` times it again for each
    level of nesting the longest backslash run before a quote shows (one for
    ``\\"``, two for ``\\\\\\"``, ...). Nesting built with ``\\u`` escapes is
    undercounted (by up to 1.77x, #3212's delta). A text that may take
    ``_swallowed``'s views counts three times: read once more for its first
    view (#3229) and once more for the second, of a key starting a span
    (``_opened``, #3311); the views at each decoded level are charged nothing
    more, nor is the reading with a private key's header word no key
    (#3276), which a text takes only where that word moves a cut, as a
    fourth. A second reading (#3355) is charged by its caller
    (``find_redaction_spans``'s ``twice``). Measured, the worst cost per unit
    charged this (each shape also with a client word, ``İ`` aside) is no higher than
    the worst before the second view, over the shapes the linear-time test
    holds (``_HOSTILE`` in ``test_secret_patterns_1980.py``), each also read
    under a private key's header and with a reopened key on every line, and
    over one span of many headers (#3212, #3229, #3272, #3311, #3276). Each
    item of a list over lines (``_list_regions``) adds twice the sum of its
    content's length and 4 to the text's count, and a text holding a sibling
    name/value pair (``_pair_regions``) twice its pair view's count, and so
    for the pairs a mark could open (``_view_units``, #3494); the masked
    rounds that read a join to its fixed point (``_settled``, #3494) are
    charged nothing more, as ``_settle``'s are, nor is the reading of the
    ``last`` patterns (#3495), two of them, which only a text holding their
    words takes. The nesting levels then multiply it all."""
    units = len(text) * (3 if _may_swallow(text) else 1)
    units += 2 * _view_units(text)
    if '\\"' not in text:
        return units
    run = max(len(match.group()) for match in _QUOTE_RUN.finditer(text)) - 1
    levels = min(run.bit_length(), _DECODED_LEVELS)
    return units * (1 + _UNITS_PER_LEVEL * levels)


def _decoded_candidates(
    text: str, patterns: Sequence[RedactionPattern], level: int
) -> List[_Candidate]:
    """Each span of the decoded reading (``find_redaction_spans``) of
    ``text``'s literals, all read in one pass, mapped to the raw characters
    it covers in each literal, whole escapes. A candidate names a value: it
    never stands as a token in ``_merge``, so it cannot drop a raw span."""
    decoded, starts, pieces = _decoded(text)
    found = _mapped(_find(decoded, patterns, level + 1), starts, pieces)
    return [(f.start, -f.end, len(patterns), f.entity_type, True) for f in found]


def _mapped(
    spans: List[RedactionSpan], starts: List[int], pieces: List[_Piece]
) -> List[RedactionSpan]:
    """Each of ``spans`` of a decoded text (``_decoding``), mapped to the raw
    characters it covers in each literal, whole escapes."""
    found: List[RedactionSpan] = []
    for span in spans:
        index = bisect.bisect_right(starts, span.start) - 1
        ranges: List[List[int]] = []
        while index < len(pieces) and starts[index] < span.end:
            _, first, last, plain = pieces[index]
            if plain:  # the part of it the span covers
                last = first + min(span.end - starts[index], last - first)
                first += max(span.start - starts[index], 0)
            if plain is not None and ranges and ranges[-1][1] == first:
                ranges[-1][1] = last
            elif plain is not None:
                ranges.append([first, last])
            index += 1
        found += [RedactionSpan(a, b, span.entity_type) for a, b in ranges]
    return found


def redact_spans(
    text: str,
    patterns: Sequence[RedactionPattern],
    replace: Callable[[RedactionSpan, str], str],
) -> str:
    """``text`` with each detected span replaced by ``replace(span, value)``.

    Substitution is by span, on the raw text: what one path writes in place
    of a secret (a keyed placeholder, a knowledge marker) cannot change what
    is detected.
    """
    spans = find_redaction_spans(text, patterns)
    if not spans:
        return text
    pieces = []
    position = 0
    for span in spans:
        pieces.append(text[position : span.start])
        pieces.append(replace(span, text[span.start : span.end]))
        position = span.end
    pieces.append(text[position:])
    return "".join(pieces)
