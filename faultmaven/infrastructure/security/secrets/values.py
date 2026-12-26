"""The value rule (plan 7 §3 VL): whether the value under a secret key is a
secret's characters. It fails closed. A value is exempt only when it is,
whole, one of the forms below. Every other value is a secret, a status word,
a port or a dictionary word included (ruling R2, as B6 amended it for paths):

- empty, or an empty quoted string, list or mapping written as text
  (``""``, ``[]``, ``{}``);
- a written mark (``marks``): what a pass already wrote (rule 2);
- mark-like text (``MARK_LIKE``: ``***``, ``xxxx``, ``WITHHELD``,
  ``[FILTERED]``), only as the whole value;
- a reference (``REFERENCE_FORMS``): ``${X}`` (not ``${X:-word}``),
  ``${{ … }}``, ``$(…)``, one ``{{ … }}``, ``%(name)s``, an all-caps
  ``$VAR``, ``$1``, a ``<placeholder>`` holding no blank, a secret store's
  address, sealed text, a log format's ``%s``, a path to a file and a key
  file's name (ruling R10: a reference is not a credential);
- a type literal: ``null``, ``~``, ``true``, ``false``, in any case;
- in a SQL statement only, a bind parameter: ``?``, ``:name``
  (R2's SQL scope; universal, ``:name`` would clear ``password=:Summer2024``);
- what is no value but what a tool or a program says in its place: a type's
  name (``password: str``), code (``code``: its string literals are judged), a
  tool's report of a failure (``message``: never under a password's key), a
  name in braces a template fills (``NAMED``), and under a key that says only
  half (``Key.look``) a value of another look;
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
read as references (R10), and so are a password that is a path or a key file's
name (``/var/Tr0ub4dor/3x``, ``hunter2.key``) and one that is a dotted name of
code (``config.hunter``) or a type's name (``password: String``); what follows a mask on its line is not read
(``**** hunter2``).
Every form is load-bearing: removing it fails a row of ``rules.jsonl``.
"""

from __future__ import annotations

import base64
import re

from faultmaven.infrastructure.security.secrets import marks
from faultmaven.infrastructure.security.secrets.keys import Key, key_info

#: What a tool says it did to a value, and what it says a value it does not
#: show is: each word in a pair of `[]`, `()`, `<>` or `{}`, the first list's
#: also bare in capitals (`NONE` and `hidden` bare are passwords people set).
WITHHELD_WORDS = (
    "redacted filtered masked hidden elided omitted sanitized scrubbed removed"
    " withheld sensitive"
).split()
STATE_WORDS = ("none", "empty", "unset", "absent", "missing", "not set")
_SAID_WORDS = "|".join(
    [*WITHHELD_WORDS, "sensitive value", *STATE_WORDS]  # terraform's own last two
)
#: A run of mask characters, a token's prefix before it (`ghp_****`) and at
#: most four of the value's last characters after it, which the tool chose to
#: show.
MASKS = ("****", "••••", "xxxxxxxx", "XXXXXXXX")  # one stands in each
MASK_RUN = (
    r"(?:(?:[A-Za-z][A-Za-z0-9]{0,9}+[-_]){1,3}+|A[KS]IA)?+"
    r"(?:\*{4,}+|•{4,}+|x{8,}+|X{8,}+)[A-Za-z0-9]{0,4}+"
)
#: Mark-like text other tools write in a value's place, by name.
MARK_LIKE_FORMS: dict[str, str] = {
    "stars": r"\*{3,}|•{3,}",
    "xs": r"x{4,}|X{4,}",
    "run": MASK_RUN,
    "capitals": "|".join(w.upper() for w in WITHHELD_WORDS),
    "bracketed": "|".join(
        rf"{pair[:-2]} ?(?i:{_SAID_WORDS}) ?{pair[-2:]}"
        for pair in (r"\[\]", r"\(\)", r"\<\>", r"\{\}")
    ),
    # `YOUR_API_KEY`, `your-password`: never `your_majesty`
    "yours": (
        r"YOUR(?:[_\-][A-Z]++)++"
        r"|your(?:[_\-][a-z]++)*?[_\-](?:key|token|secret|password|passphrase|pass"
        r"|credentials?|value|id|here)"
    ),
    "size": r"[0-9]++[ \t]bytes?",  # `kubectl describe secret`
    "hashed": r"hmac-sha256:[0-9a-f]{64}",  # vault's audit log
}
#: A variable's name inside ``${…}``: `X`, `var.db_password`.
_NAME = r"[A-Za-z_][\w.]*+"
#: What a `${source:name}` may name a place by. Any other word before a colon
#: is the variable, and what follows it Spring's default, a value
#: (`${DB_PASSWORD:hunter2}`).
SOURCES = "env ssm self opt file sls aws cf s3 param vault secret secrets".split()
#: The addresses of a secret's place in a store, by their schemes.
STORE_SCHEMES = (
    r"op|vault|ref\+[a-z0-9]++|awssm|awsssm|gcpsm|azkv|akv|keyvault|ssm|bws|doppler"
    r"|secretsmanager|secretmanager|secrets?|env|file"
).split("|")
#: The places a path to a file starts at, and a key file's extensions.
PATH_ROOTS = (
    "etc run var home usr opt root mnt tmp srv app data secrets vault Users certs"
    " keys config private workspace"
).split()
KEY_FILES = "pem key crt cer p12 pfx jks keystore kdbx".split()
_AT = rf"(?:/(?:{'|'.join(PATH_ROOTS)})|~|\.{{1,2}}|[A-Za-z]:)"
_STEP = r"(?:/|\\{1,2})[\w.@+\-]++"
#: Whole references, by name: the value names where the secret comes from.
#: A ``${X:-word}`` default or ``${X:+word}`` alternative word is a value,
#: not a reference; ``${X}``, ``${X:-}``, ``${X:}``, ``${X:?message}`` and a
#: default that is itself a reference are references.
REFERENCE_FORMS: dict[str, str] = {
    "template": r"\$?\{\{(?:(?!\}\})[^\n])*\}\}",  # {{ .Values.x }}, ${{ secrets.X }}
    # {{ with secret "db/app" }}{{ .Data.password }}{{ end }}
    "block": (
        r"\{\{-? ?(?:with|if|range) (?:(?!\}\})[^\n])*+\}\}"
        r"(?:[ \t]*+\{\{(?:(?!\}\})[^\n])*+\}\})++(?<=end \}\})"
    ),
    "braced": (
        rf"\$\{{{_NAME}"
        rf"(?::?\?[^\n{{}}]*|:?[-=+](?:\$\{{{_NAME}\}}|\${_NAME})?|:)?\}}"
    ),
    "sourced": rf"\$\{{(?:{'|'.join(SOURCES)}):[^\s{{}}:]++\}}",  # ${ssm:/app/db}
    "command": r"\$\((?:[^()\n]|\([^()\n]*\))*\)",  # $(cmd args), one level nested
    "printf": r"%\(\w+\)s",  # %(name)s
    "format": r"%[svqd]",  # a log call's own text: `token=%s`
    "variable": r"\$[A-Z_][A-Z0-9_]*",  # $VAR, all caps
    "powershell": r"\$(?:[Cc]reds?|[A-Za-z]{0,30}?[Cc]redentials?)",  # -Credential $cred
    "positional": r"\$[0-9]",  # $1; `$12345678` is a value
    # <your-password>; with blanks, three words or more that say what goes there
    # (<the token you were sent>), and no digit
    "placeholder": (
        r"<[A-Za-z][\w-]*>"
        r"|<(?=[^<>\n]*?\b(?i:your|the|paste|enter|insert|put|token|password|passphrase"
        r"|secret|key|value|here)\b)[A-Za-z][A-Za-z-]*+(?: [A-Za-z-]++){2,}+>"
    ),
    # kubectl describe: `<set to the key 'password' in secret 'db'>`
    "described": r"<set to the key '[^'\n]*+' (?:in|of) [a-z ]++'[^'\n]*+'>",
    "stored": rf"(?:{'|'.join(STORE_SCHEMES)})://[^\s\"'@?]++",
    "vaulted": r"vault:[\w.\-]++/[\w./\-]++(?:#[\w.\-]++)?",
    "arn": r"arn:aws[a-z\-]*+:(?:secretsmanager|ssm|kms):[^\s\"'@?]++",
    "project": r"projects/[\w\-]++/secrets/[\w./\-]++",
    "grafana": r"\$__(?:file|env|vault)\{[^\s{}]++\}",
    "azure": r"@Microsoft\.KeyVault\([^\n()]++\)",
    # The half of a key pair made to be given out (`deploy_key: ssh-ed25519 …`).
    "public": r"(?:ssh-(?:rsa|ed25519|dss)|ecdsa-sha2-[\w\-]++) AAAA[\w+/=]{24,}+(?: [^\n]*+)?",
    # Sealed text: what a key kept elsewhere opens.
    "sops": r"ENC\[(?:PKCS7|GPG|KMS|AES256_GCM),[^\]\n]++\]",
    "cipher": r"\{cipher\}[A-Za-z0-9+/=]{16,}|vault:v[0-9]++:[A-Za-z0-9+/=]{16,}",
    "kubeseal": r"Ag[A-D][A-Za-z0-9+/]{200,}+={0,2}",
    "ansible": r"\$ANSIBLE_VAULT;[0-9.]++;AES256(?:;[\w.\-]++)?[0-9a-f\s]*+",
    "path": (
        rf"(?:file://)?(?:{_AT}(?:{_STEP}){{2,}}+/?"
        rf"|{_AT}(?:/|\\{{1,2}})[\w@+\-]++\.(?:{'|'.join(KEY_FILES)}))"
    ),
    "key file": rf"[\w\-][\w.\-]*?\.(?:{'|'.join(KEY_FILES)})",
}
#: The type literals, in any case.
LITERALS = ("null", "~", "true", "false")
#: SQL bind parameters, by name: exempt only inside a statement the SQL
#: reader owns.
SQL_BIND_FORMS: dict[str, str] = {
    "question": r"\?",
    "named": r":(?:[a-z_][a-z0-9_]*|[A-Z_][A-Z0-9_]*)",  # `:Winter26x` is a value
}
#: Empty containers written as text.
EMPTY = re.compile(r"\[\s*\]|\{\s*\}")
#: A value that ends before its line does, and is no secret: a flag's or an
#: option's setting that a sentence goes on after (`reset_password=true for 14
#: accounts`) or a masked value (`********abcd was refused`). Never one
#: in quotes; a passphrase of that form is lost (a named limit).
STATUS = re.compile(
    r"(?:true|false|null)(?=[ \t]++(?:for|in|on|at|by|from|since|after|during)\b)"
    rf"|{MASK_RUN}(?=[\s,;\"')\]}}]|$)"
)
#: The name of an entry in a store, a path of names (`prod/orders/db`): what a
#: `secret id` may be (AppRole's is a UUID).
NAME_PATH = re.compile(
    r"/?(?:[A-Za-z][\w.\-]*+/)++[A-Za-z][\w.\-]*+"
    r"|[A-Za-z]{2,}+(?:[-_][A-Za-z]{2,}+)++(?:[-_][0-9]{1,3}+)?"
)
#: A name a template or a format string gives in braces, glued after its `=`
#: (`token={token}&x=1`), and a SQL bind: a value of its own, and no secret.
NAMED = re.compile(
    r"""(?<==)\{(?:[A-Za-z_.]++|[0-9]*+)\}(?=[\s,;)\]}"'`&/>]|$)"""
    r"|\?(?=[ \t]++(?i:and|or|limit|order|group|returning)\b|[ \t]*+[,;)](?:[\s,;)\"'?]|[A-Za-z_]++[ \t]*+=|$))"
)
#: A path of plain names: where a store keeps what a bare `secret` names
#: (`secret=billing/db`).
_PLAIN_PATH = re.compile(r"[a-z]{2,}+(?:-[a-z]++)*+(?:/[a-z]{2,}+(?:-[a-z]++)*+)++")
_BRACED_NAME = re.compile(r"\{(?:[A-Za-z_.]++|[0-9]*+)\}")
#: What a tool says of a secret, after its name and a `: ` (`Error looking up
#: token: Error making API request.`): plain words to the end, three or more.
_WORDS = re.compile(r"[A-Za-z][A-Za-z'\-]*+(?: [A-Za-z'\-]++){2,}+[.,;:!?]?")
#: How a tool's report of a failure opens, so that no passphrase is taken for
#: one by its words alone (`secret: no place like home`).
_OPENERS = re.compile(
    r"(?:no such|not|cannot|could not|unable to|failed|error|invalid|expired|missing"
    r"|must (?:be|have|not)|(?:is|was|has|has been|is being) (?:not|required|missing"
    r"|invalid|expired|rejected|revoked|denied|empty|incorrect|wrong)) ",
    re.IGNORECASE,
)


#: The small words of a sentence: two among five words or more are one.
_SMALL = re.compile(
    r"(?<![\w-])(?:a|an|the|is|are|was|for|of|to|in|on|and|or|not|with|by|from|at|be"
    r"|it|this|that|each|you|your|must|can|will|have|has)(?![\w-])"
)


#: A word that no sentence holds and a service issues: letters and digits, 16
#: letters or more, or a number of six digits.
_ISSUED = re.compile(
    r"(?<!\S)(?=\S*[0-9])(?=\S*[A-Za-z])\S{6,}|(?<!\S)[A-Za-z+/=_\-]*+(?<=\S{16})"
    r"|(?<!\S)[0-9]{6,}+(?![\w:/-])"
)
#: How a message opens: a word as it is written in a sentence, an error's
#: name (`invalid_grant`), or a short number.
#: `XkqPzTmWvBnR`, `Tr!ub@dor&x` and `48213` are none.
_OPENING = re.compile(
    r"[\"'`(]?(?:[A-Za-z][a-z]*+(?:['\-][A-Za-z]?[a-z]*+)*+|[A-Z]{2,6}|[0-9]{1,3}"
    r"|[a-z]++(?:_[a-z]++)++)"
    r"[\"'`.,;:!?)]*+(?=\s)"
)


def message(value: str, info: Key) -> bool:
    """Whether ``value``, unquoted after a `: `, is a message, never under a
    password's key: plain words that open as a report does, or a sentence. A
    token that a sentence goes on after (`token: 9f… was sent`) is none."""
    if info.type == "PASSWORD":
        return False
    if _WORDS.fullmatch(value) is not None and _OPENERS.match(value) is not None:
        return True
    return (
        value.count(" ") >= 4
        and len(_SMALL.findall(value)) >= 2
        and _OPENING.match(value) is not None
        and _ISSUED.search(value) is None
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
_CAPITALS = frozenset(w.upper() for w in WITHHELD_WORDS)
_SHAPED_REFERENCE = _one(
    REFERENCE_FORMS[k]
    for k in ("template", "braced", "sourced", "printf", "format", "variable")
    + ("positional", "placeholder", "command")
)
#: A command's output, and then the shell's next command.
COMMAND_WORD = re.compile(rf"(?:{REFERENCE_FORMS['command']})(?=[ \t]*+(?:&&|\|\|?|;))")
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


#: A run of a random token's characters; a base64 text's signs, and an escape
#: of a URL's, are in it.
_OPAQUE_RUN = re.compile(r"(?:[A-Za-z0-9+/]|%[0-9A-Fa-f]{2}){20,}+")
_PLAIN_RUN = re.compile(r"[A-Za-z0-9]{20,}+")
#: One a URL can hold, `-` and `_` in it: a name of words has both too, so its
#: letters and digits must alternate as a random token's do.
_URL_RUN = re.compile(r"[A-Za-z0-9_\-]{24,}+")
_TURN = re.compile(r"[A-Za-z][0-9]|[0-9][A-Za-z]")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_LETTER, _DIGIT = re.compile(r"[A-Za-z]"), re.compile(r"[0-9]")
_LOWER, _UPPER = re.compile(r"[a-z]"), re.compile(r"[A-Z]")


def opaque(value: str) -> bool:
    """Whether ``value`` reads as a random token: 20 letters and digits
    in a row, both among them (a UUID has none, nor has a name of words). A run
    that needs a `/` or `+` to be that long (a path) must mix cases too."""
    if len(value) < 20:
        return False
    for m in _OPAQUE_RUN.finditer(value):
        run = m.group()
        if not (_LETTER.search(run) and _DIGIT.search(run)):
            continue
        mixed = _LOWER.search(run) and _UPPER.search(run)
        if mixed or any(
            _LETTER.search(p) and _DIGIT.search(p) for p in _PLAIN_RUN.findall(run)
        ):
            return True
    return any(
        _LOWER.search(run) and _UPPER.search(run) and len(_TURN.findall(run)) >= 4
        for run in _URL_RUN.findall(marks.WRITTEN_RE.sub(" ", value))
    )


#: The name of an algorithm or a method, which a sentence calls a password's or a
#: token's kind.
_METHOD = (
    r"(?i:(?:[hrep]s|base|sha|argon|pbkdf|aes|rsa|md|oauth|ntlm(?:v)?|scram|ed|utf|tls|ssl)"
    r"[\-_v]?(?:sha[\-]?)?"
    r"(?:1|2|3|4|5|8|16|32|64|85|128|192|224|256|384|448|512|1024|2048|3072|4096|25519)"
    r"(?:id|i|d|sum|with[a-z0-9]{1,20}+)?+(?:[\-_./][a-z0-9]{1,8}+){0,3}+|bcrypt|scrypt)"
)
#: What mixes cases and digits, or signs, and is no password: a method, a product
#: or a thing with its number, a version, a date, a host, an address, a call.
_NO_PASSWORD = re.compile(
    rf"{_METHOD}"
    r"|(?i:ipv|http|windows|win|python|java|log|rfc|iso|php|office|exchange|keepass"
    r"|postgres|postgresql|mysql|mariadb|redis|oracle|centos|ubuntu|debian|rhel|phase"
    r"|step|stage|room|level|tier|node|server|version|release|build)[\-_v]?[0-9.]++[a-z]?"
    r"|1Password|(?i:log4j2?)|[A-Za-z]*[vV][0-9]++(?:\.[0-9]++)*+|[vV]?[0-9]++(?:\.[0-9]++)+.*"
    r"|(?:[\w\-]++\.)++[A-Za-z]{2,}+(?::[0-9]++)?|[^\s@]++@[\w\-]++(?:\.[\w\-]++)++"
    r"|(?i:.*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*+[-/][0-9]{2,4})"
    r"|[0-9]{1,2}[-/][A-Za-z]{3}[-/].*|.*\(.*|.*://.*"
    r"|[/~.\\$<{\[%*-].*"
)
#: What a sentence quotes after `the password is`, and is none: how it stands, or
#: its method, or where it is kept.
STANDS = re.compile(
    rf"{_METHOD}|(?i:expired|wrong|incorrect|invalid|required|missing|empty|blank"
    r"|optional|correct|rotated|disabled|locked|not set|unset|unchanged)"
    r"|(?:[a-z0-9\-]++\.)++(?:internal|local|example|com|net|org|io|dev|cloud)"
    r"|[a-z]{2,}+(?:/[a-z0-9\-]++)++"
)
_SIGN = re.compile(r"[!@#$%^&*+~?]")
#: A code read out in groups (`RPXO-1882-XR2P`).
_GROUPED = re.compile(r"(?=.*[0-9])(?=.*[A-Z])[A-Z0-9]{4,6}(?:-[A-Z0-9]{4,6}){2,}+")


def composed(value: str) -> bool:
    """Whether ``value`` reads as a password somebody set, and as no other word
    of a sentence: small and capital letters and a digit, or a letter, a digit
    and a sign (`Quillfish92`, `gr4nite!shelf`)."""
    if len(value) < 6 or _LETTER.search(value) is None:
        return False
    sign = _SIGN.search(value) is not None
    mixed = _LOWER.search(value) is not None and _UPPER.search(value) is not None
    if _GROUPED.fullmatch(value) is not None:
        return True
    if not (_DIGIT.search(value) and (mixed or sign)) or exempt(value):
        return False
    return _NO_PASSWORD.fullmatch(value) is None


def is_name(value: str) -> bool:
    """Whether ``value`` reads as a name or as words: a lower-case path
    (`prod/db-creds-2`), or words of letters only (`X-Request-Id`)."""
    return _NAME_WORDS.fullmatch(value) is not None


_NAME_WORDS = re.compile(r"[a-z0-9]++(?:[-_./:][a-z0-9]++)*+|[A-Za-z' \-_./:,]++")


def user_and_password(value: str) -> bool:
    """Whether ``value`` is base64 of a printable `user:password`."""
    try:
        said = base64.b64decode(value, validate=True).decode("utf-8")
    except ValueError:
        return False
    return ":" in said and said.isprintable()


#: What no service issues as a token, a key or a client's secret, though somebody
#: may set it as a password: how one stands, a permission, a version
#: (`token=absent`, `id-token: write`, `detect-secrets = "^1.5.0"`).
NOT_ISSUED = re.compile(
    rf"(?i:{'|'.join(STATE_WORDS)}|yes|no|present|valid|invalid|expired|revoked|rotated"
    r"|disabled|enabled|optional|required|unknown|read|write)"
    r"|[\^~<>=!]{0,2}+ ?v?[0-9]{1,4}+(?:\.[0-9]{1,4}+){2}(?:[\-.]?(?:rc|dev|post|a|b)\.?[0-9]++)?+"
)


#: What a value must look like under a key that says only half (``Key.look``).
_WHEN = re.compile(
    r"[0-9]{1,4}[-/.][0-9]{1,2}[-/.][0-9]{1,4}(?:[T ].*)?|[0-9]{1,2}[:/][0-9:.,/-]*+"
)


_CAPITAL = re.compile(r"[a-z][A-Z]")
_CAMEL = re.compile(r"[a-z]*+(?:[A-Z]++[a-z]{2,}+)++")  # `GitHubActions`
_SIGNED = re.compile(r"\w++[!@#$%^&*+~?=]++\w.*")


def _unwordly(word: str) -> bool:
    """Whether ``word`` has capitals or a sign inside it, as no word is written."""
    if _SIGNED.fullmatch(word) is not None:
        return True
    return len(_CAPITAL.findall(word)) >= 2 and _CAMEL.fullmatch(word) is None


def handed(value: str) -> bool:
    """Whether ``value`` opens with a word that can be a password or a token: one
    of six characters with a digit in it, or capitals or signs inside it, and no
    date, time or name; or one in quotes, four letters or more that say no state
    (`is: "Blueberry"`)."""
    said = value.split(" ", 1)[0].rstrip(".,;:!?)")
    word = unquoted(said)
    if word[:1] in "\u201c\u2018" and word[-1:] in "\u201d\u2019":
        word = word[1:-1]
    if word != said and len(word) >= 4:
        return not (
            STANDS.fullmatch(word)
            or _NO_PASSWORD.fullmatch(word)
            or _WHEN.fullmatch(word)
        )
    if len(word) >= 6 and not _NO_PASSWORD.fullmatch(word):
        if _unwordly(word):
            return True
    return dated(value)


def dated(value: str) -> bool:
    """``handed``, but for the quotes: under a key that says when or by whom
    (`password_last_changed_by: "jsmith"`)."""
    word = value.split(" ", 1)[0].strip("\"'`").rstrip(".,;:!?)")
    return (
        len(word) >= 6
        and _DIGIT.search(word) is not None
        and _NO_PASSWORD.fullmatch(word) is None
        and _WHEN.fullmatch(word) is None
    ) or opaque(word)


LOOKS = {
    "handed": handed,
    "dated": dated,
    "": None,
    "opaque": opaque,
    "code": lambda v: opaque(v) or _GROUPED.fullmatch(v) is not None,
    "basic": user_and_password,
    "word": lambda v: " " not in v,
}


def exempt(value: str, info: Key | None = None, *, sql: bool = False) -> bool:
    """Whether ``value``, whole, is not a secret's characters. ``info``: what
    its key says, which can rule out more."""
    v = unquoted(value.strip()).strip()
    if (
        info is not None
        and info.named
        and "/" in v
        and _PLAIN_PATH.fullmatch(v) is not None
    ):
        return True
    if info is not None and info.look:
        # Only a sentence's part asks whether its value stands in quotes.
        if not LOOKS[info.look](value.strip() if info.look == "handed" else v):
            return True
    if info is not None and info.type != "PASSWORD" and NOT_ISSUED.fullmatch(v):
        return True
    if v[:1].isalnum():  # no mark, reference, bind or path starts so
        if LITERAL.fullmatch(v) or MARK_LIKE.fullmatch(v):
            return True
        if v.isalnum():
            return v.isdecimal() and len(v) <= (
                info.count if info is not None else 0
            )  # a count, no secret
        if REFERENCE.fullmatch(v):
            return True
        return info is not None and info.stored and NAME_PATH.fullmatch(v) is not None
    if not v or EMPTY.fullmatch(v):
        return True
    if marks.is_written(v) or MARK_LIKE.fullmatch(v):
        return True
    if _is_reference(v) or LITERAL.fullmatch(v):
        return True
    if v[0] == "=" and (LITERAL.fullmatch(v, 1) or REFERENCE.fullmatch(v, 1)):
        return True  # `x.credentials==null`
    if sql and SQL_BIND.fullmatch(v):
        return True
    return info is not None and info.path_guard and PATH_START.match(v) is not None


def exempt_in_url(password: str) -> bool:
    """Whether a URL's password, or another shape's secret part, is only a
    mark, a mask or a reference: a word there is a password (`:null@`)."""
    if password.isalnum() and password[0] not in "xXA":
        return False
    return (
        MARK_LIKE.fullmatch(password) is not None
        and password not in _CAPITALS
        or marks.is_written(password)
        or _SHAPED_REFERENCE.fullmatch(password) is not None
        or _BRACED_NAME.fullmatch(password) is not None
    )


def judge(
    key: str, value: str, *, sql: bool = False, query: bool = False
) -> str | None:
    """The type of the secret ``value`` holds under ``key``, else None: the
    key rule, then the value rule."""
    info = key_info(key, query=query)
    if info is None or exempt(value, info, sql=sql):
        return None
    return info.type
