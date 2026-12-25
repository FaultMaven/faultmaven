"""The key rule (plan 7 §3 KY): whether a key names a secret's value, and of
what type. One procedure over one vocabulary, for every reader and consumer.

    key_info(key, query=False) -> Key(type, path_guard) | None

A key is read by its last dotted segment (``spring.datasource.password``
names a password, ``auth-key-sync.service`` a unit). A trailing numeric
segment is an index (``password.2``), and a pair may reach back over one dot
(``tls.key``). The segment is split into words at every character that is
not a letter or digit, at each lower-to-upper step, at the end of a capital
run before a capitalised word (``AWSSecret``) and between letters and digits.

The key names a secret when a word is a secret word (``WORDS``) or ends in
one glued (``PGPASSWORD``, ``dbpwd``), is a glued pair (``GLUED_PAIRS``), or
makes a pair with the word before it (``PAIRS``: ``api key``, ``secret
key``); a pair is matched before a single word. The LAST such word decides.
The key names something ABOUT the secret, and is not read, when:

- any word after it is a descriptor (``DESCRIPTORS``: ``token_ttl``,
  ``secretRef``, ``POSTGRES_PASSWORD_FILE``), or ``key`` after a password
  word (``PASSWORD_DESCRIPTORS``: ``adminPasswordKey``; ``TOKEN_KEY`` is a
  token's);
- the word right before it makes it another thing (``NOT_BEFORE``:
  ``existingSecret``, ``imagePullSecrets``, ``failed_password``,
  ``NOPASSWD``, ``NextToken``), or it is ``pass`` after an nginx upstream word in a
  lower-case key (``proxy_pass``; ``PROXY_PASS`` is a proxy's password).

Any other word after it keeps the key a secret's (``DB_PASSWORD_PROD``,
``passwordForTheProductionDatabases``, ``TOKEN_TTL_SECONDS`` excepted by its
``ttl``). Weak words (``WEAK``: ``pass``, ``pw``) are read only whole, never
glued (``bypass``, ``compass``). Some keys are read only as written
(``VARIABLES``: ``REDISCLI_AUTH``, not ``PG_AUTH``) or only as a URL query
key (``QUERY``: ``?auth=``). A bare ``pwd`` is also the working directory: it
carries the path guard (``PATH_GUARDED``), which the value rule applies.
Plurals are read (``passwords``, ``secrets``), except ``tokens``, an LLM
count in this product's domain (R3 as amended by the B2 consensus).

Contract: a reader calls ``key_info`` with key text holding no written mark
(whether a key position holds an atom is the reader's question: an atom is
never a key, plan §2.3 rule 1).

Every entry of every list is load-bearing: removing it fails a row of
``tests/eval/redaction_acceptance/rows/rules.jsonl``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from faultmaven.infrastructure.security.secrets import marks

#: Secret words, each read as a whole word or glued at a word's end.
WORDS: dict[str, str] = {
    "password": "PASSWORD",
    "passwd": "PASSWORD",
    "passphrase": "PASSWORD",
    "passcode": "PASSWORD",
    "secret": "SECRET",
    "secrets": "SECRET",
    "token": "TOKEN",
    "credential": "SECRET",
    "credentials": "SECRET",
    "passwords": "PASSWORD",
    "pwd": "PASSWORD",
    # German and Dutch glue theirs too (`Datenbankpasswort`).
    "passwort": "PASSWORD",
    "kennwort": "PASSWORD",
    "wachtwoord": "PASSWORD",
}
#: Secret words read only as a whole word: glued, each is another word's end
#: (`bypass`, `compass`).
WEAK: dict[str, str] = {
    "pass": "PASSWORD",
    "pw": "PASSWORD",
    "senha": "PASSWORD",
    "contrasena": "PASSWORD",
    "contrase": "PASSWORD",  # `contraseña`, split at its `ñ`
    "psk": "SECRET",
    "preshared": "SECRET",
}
#: Those of another language: with blanks, what follows one is most often a
#: sentence's (`no pueden restablecer la contraseña: el correo llega, pero …`).
FOREIGN = frozenset("passwort kennwort wachtwoord senha contrasena contrase".split())
#: Two words that name a secret together, by the second; the first alone
#: names none (`api`, `access`), and the second alone none either (`key`).
PAIRS: dict[tuple[str, str], str] = {
    ("api", "key"): "API_KEY",
    ("api", "keys"): "API_KEY",
    ("secret", "key"): "SECRET",
    ("access", "key"): "SECRET",
    ("private", "key"): "PRIVATE_KEY",
    ("signing", "key"): "SECRET",
    ("encryption", "key"): "SECRET",
    ("tls", "key"): "PRIVATE_KEY",
}
#: The words before `key` that vendors document a credential by. Such a key
#: names other things too (a routing key of a queue): its value is one only
#: when it is opaque (``values.opaque``).
QUALIFIERS = frozenset("""
    app application routing integration license master consumer client auth
    account storage shared hmac subscription preshared
    unseal recovery deploy
    """.split())
#: Those whose key is written as a code read out in groups, too.
_READ_OUT = frozenset(("unseal", "recovery", "deploy"))
#: Glued spellings of a pair, read as the pair: main's whole tokens.
GLUED_PAIRS: dict[str, str] = {
    "apikey": "API_KEY",
    "apikeys": "API_KEY",
    "secretkey": "SECRET",
    "accesskey": "SECRET",
    "privatekey": "PRIVATE_KEY",
}
#: Words after the secret word that make the key name something about the
#: secret, not the secret.
DESCRIPTORS = frozenset("""
    ttl ref accessor name arn policies policy type file path id count limit
    budget mode hint length rate expiration expires expiry header url uri
    endpoint version filter store interval requests exception error attempts
    dir directory folder cache
    hasher algorithm rounds iterations
    encryption
    timeout lifetime duration seconds secs minutes mins hours days ms millis
    at date time timestamp age
    index prefix
    backend provider
    field column pattern re regex separator separators
    required enabled expired invalid failed missing
    scanned
    identity
    """.split())
#: The headers whose name alone names a credential, whatever the value looks
#: like (#2865, #2891): the log renderer blanks them. `api-key` stands for every
#: name that ends in it after a `-` (`x-api-key`, `openai-api-key`).
CREDENTIAL_HEADERS = (
    "set-cookie2",
    "set-cookie",
    "cookie",
    "proxy-authorization",
    "authorization",
    "api-key",
    "x-auth-token",
)
#: How long a number is a count under a key counting tokens; and under `pass`,
#: which test and health output counts by (`pass=12 fail=0`): a longer one may
#: be a password.
COUNT_DIGITS, PASSED_DIGITS = 18, 5
#: One with another use before the last word (`PASSWORD_AT_REST`).
LAST_ONLY = "at"
#: Words that, right before a secret word, make the key name something else:
#: the name of a secret object (`existingSecret`, `imagePullSecrets`), a
#: count (`failed_password`), a flag (MySQL's
#: `using password: YES`), a sudoers tag
#: (`NOPASSWD`, glued), or a pagination cursor (`NextToken`,
#: `nextPageToken`, `continuation_token`).
NOT_BEFORE: frozenset[tuple[str, str]] = frozenset(
    {
        ("existing", "secret"),
        ("pull", "secret"),
        ("pull", "secrets"),
        ("failed", "password"),
        ("no", "passwd"),
        ("next", "token"),
        ("page", "token"),
        ("continuation", "token"),
        ("using", "password"),
        ("external", "secret"),
        ("sealed", "secret"),
        ("amz", "credential"),
        ("goog", "credential"),
    }
)
#: Words before `token` that make a number under it a count (an LLM's
#: `input_token: 1234`); any other value is the token.
COUNTED = frozenset({"input", "output"})
#: nginx's upstream directives (`proxy_pass`), always written in lower case;
#: an upper-case `PROXY_PASS` variable is a proxy's password.
NGINX_UPSTREAMS = frozenset({"proxy", "fastcgi", "uwsgi", "scgi", "grpc"})
#: Descriptors only after a password word (`passwordKey`: the name of the
#: key holding it); after `token` or `secret` a key is still the secret's.
PASSWORD_DESCRIPTORS = frozenset({"key", "authentication"})
#: Keys read only as written, a prefix of the user's before one
#: (`APP_REDIS_AUTH`): the variables whose value is documented as a
#: password (#3494), though `*_AUTH` names a method (`PG_AUTH=md5`).
VARIABLES: dict[str, str] = {
    "REDISCLI_AUTH": "PASSWORD",
    "REDIS_AUTH": "PASSWORD",
    "CONSUL_HTTP_AUTH": "PASSWORD",
    "NOMAD_HTTP_AUTH": "PASSWORD",
}
#: Keys read only in a URL query (`?auth=`): elsewhere each names a setting.
QUERY: dict[str, str] = {
    "auth": "PASSWORD",
    "sig": "SECRET",
    "signature": "SECRET",
    "key": "API_KEY",
}
#: Those whose value must be opaque.
QUERY_OPAQUE = frozenset({"sig", "signature", "key"})
#: A signed URL's own names for them (`X-Amz-Signature`).
SIGNERS = (["x", "amz"], ["x", "goog"])
#: A docker client's `auth`, base64 of a user and a password.
BASIC = "auth"
#: The keys whose value is a path when it is the working directory, as
#: their only word.
PATH_GUARDED = frozenset({"pwd", "oldpwd"})
#: The Vault AppRole secret id is a credential, though `id` is a descriptor.
SECRET_ID = ("secret", "id")
#: A key with more words than this after its secret word is a sentence's part
#: (`a static password is in at least four places: …`), and its value a secret
#: only when it opens with a word that can be one (``values.handed``: `the admin
#: password for your new Argo CD install is: Xk29pqzT`). So is a value under a key
#: that says `last` (`PasswordLastSet`, a date).
SENTENCE_WORDS = 5
#: The characters of a segment read: a longer segment is read by its last
#: ``MAX_KEY`` characters, where its secret word stands.
MAX_KEY = 120
#: Distinct keys whose verdict is kept, and the longest key kept: a paste
#: repeats few keys (1.5% of calls on the stored tier are distinct).
CACHE_KEYS = 4096
CACHE_KEY_LENGTH = 2 * MAX_KEY

_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


@dataclass(frozen=True, slots=True)
class Key:
    """What a key names: the ``type`` of the secret, and whether its value
    is a working directory when it is a path (``path_guard``) or a count
    when it is a number of up to ``count`` digits, or an entry's name in a store when it is
    a path of names (``stored``). ``look``: what a value must be to be one
    (``values.LOOKS``), under a key that says only half; ``named``: the key is
    `secret` alone, whose value may be a path of names."""

    type: str
    path_guard: bool = False
    count: int = 0
    stored: bool = False
    look: str = ""
    named: bool = False


def rebuild() -> None:
    """Derive ``key_info``'s lookups from the lists above, and empty its cache:
    called once here, and by a test that changes a list. The readers' trigger
    lists are built at import and stay as they are: a word added to a list
    here, in the source, reaches them."""
    global _TRIGGER, _GLUED, _PAIR_SECONDS
    triggers = set(WORDS) | set(WEAK) | set(GLUED_PAIRS) | {BASIC}
    triggers |= {second for _, second in PAIRS} | {SECRET_ID[0]}
    # (d) A word another trigger starts is found by that trigger at the same
    # place (the first alternative wins, and the shorter sorts first), so
    # only the words no other starts are searched for, by first letter.
    global TRIGGER_WORDS
    TRIGGER_WORDS = tuple(
        w
        for w in sorted(triggers)
        if not any(w != v and w.startswith(v) for v in triggers)
    )
    by_first: dict[str, list[str]] = {}
    for w in TRIGGER_WORDS:
        by_first.setdefault(w[0], []).append(re.escape(w[1:]))
    _TRIGGER = re.compile(
        "|".join(
            re.escape(c) + (f"(?:{'|'.join(r)})" if len(r) > 1 else r[0])
            for c, r in by_first.items()
        )
        or "(?!)"
    )
    _GLUED = {}
    for table in (WORDS, GLUED_PAIRS):
        for word, kind in table.items():
            _GLUED.setdefault(len(word), {}).setdefault(word, kind)
    _PAIR_SECONDS = {}
    for (first, second), kind in PAIRS.items():
        _PAIR_SECONDS.setdefault(second, []).append((first, kind))
    _CACHE.clear()


_CACHE: dict[tuple[str, bool], Key | None] = {}
_TRIGGER: re.Pattern[str]
TRIGGER_WORDS: tuple[str, ...] = ()
_GLUED: dict[int, dict[str, str]]
_PAIR_SECONDS: dict[str, list[tuple[str, str]]]


#: The non-ASCII letters `re.IGNORECASE` folds onto an ASCII one that
#: `str.lower()` does not: dotless i and long s, which it leaves alone, and
#: dotted capital I, the one character it lengthens. Mapped so a trigger is
#: found wherever its case-blind shape can match, at the text's offsets.
_IGNORECASE_ASCII_FOLDS = {0x131: "i", 0x17F: "s"}


def lower(text: str) -> str:
    """``text`` lower-cased for the trigger searches, offset for offset."""
    view = text.replace("\u0130", "i").lower()
    if "\u0131" in view or "\u017f" in view:
        view = view.translate(_IGNORECASE_ASCII_FOLDS)
    return view


def trigger_pattern() -> str:
    """The expression ``may_name_secret`` searches for."""
    return _TRIGGER.pattern


def may_name_secret(low: str) -> bool:
    """Whether any key in ``low`` (``lower``'s text) could name a secret:
    every key the rule reads holds one of its words (the variables
    included)."""
    return _TRIGGER.search(low) is not None


def words(segment: str) -> list[str]:
    """The lower-cased words of one key segment."""
    return [w.lower() for w in _WORD.findall(segment)]


def _secret_at(ws: list[str], i: int) -> tuple[str, str] | None:
    """The type and secret word ending at word ``i`` of ``ws``, if any. A
    pair's first word may end a longer word (`WEBAPI_KEY`); a secret word may
    end one glued (`PGPASSWORD`), looked up by length."""
    w = ws[i]
    if i:
        for first, kind in _PAIR_SECONDS.get(w, ()):
            if ws[i - 1].endswith(first):
                return kind, w
        if w == "key" and ws[i - 1] in QUALIFIERS:
            return "API_KEY", w
    if w in WORDS:
        return WORDS[w], w
    if w in WEAK:
        return WEAK[w], w
    if w in GLUED_PAIRS:
        return GLUED_PAIRS[w], w
    for length, table in _GLUED.items():
        if w[-length:] in table:
            return table[w[-length:]], w[-length:]
    return None


def _half(ws: list[str], i: int) -> bool:
    """Whether word ``i``, a `key`, is one by its ``QUALIFIERS`` alone."""
    return ws[i - 1] in QUALIFIERS and not any(
        ws[i - 1].endswith(first) for first, _ in _PAIR_SECONDS["key"]
    )


def _segments(key: str) -> tuple[str, str]:
    """The last dotted segment of ``key`` and the one before it, a trailing
    numeric segment (an index) dropped, each cut to its last ``MAX_KEY``
    characters."""
    path = key.strip(".")
    end = len(path)
    while True:
        dot = path.rfind(".", 0, end)
        tail = path[dot + 1 : end]
        if dot < 0 or not (tail.isascii() and tail.isdigit()):
            break
        end = dot
    dot = path.rfind(".", 0, end)
    last = path[dot + 1 : end][-MAX_KEY:]
    before = path[path.rfind(".", 0, dot) + 1 : dot][-MAX_KEY:] if dot >= 0 else ""
    return last, before


def key_info(key: object, *, query: bool = False) -> Key | None:
    """What ``key`` names when it names a secret's value, else None.
    ``query``: the key is a URL query key. A key that is not a string, or is
    wholly a written mark, names nothing (rule 1)."""
    if not isinstance(key, str) or not key:
        return None
    if len(key) <= CACHE_KEY_LENGTH:
        hit = _CACHE.get((key, query), _CACHE)
        if hit is not _CACHE:
            return hit  # type: ignore[return-value]
    info = _key_info(key, query)
    if len(key) <= CACHE_KEY_LENGTH:
        if len(_CACHE) >= CACHE_KEYS:
            _CACHE.clear()
        _CACHE[key, query] = info
    return info


def _key_info(key: str, query: bool) -> Key | None:
    last, before = _segments(key)
    for name, kind in VARIABLES.items():
        if last == name or last.endswith("_" + name):
            return Key(kind)
    if query:
        ws = words(last)
        if ws and ws[-1] in QUERY and (len(ws) == 1 or ws[:-1] in SIGNERS):
            look = "opaque" if ws[-1] in QUERY_OPAQUE else ""
            return Key(QUERY[ws[-1]], look=look)
    if not _TRIGGER.search(last.lower()) or marks.is_written(key):
        return None
    ws = words(last)
    if before:
        # A pair may reach back over one dot (`tls.key`).
        prev = words(before)
        if prev and ws and (prev[-1], ws[0]) in PAIRS:
            ws = prev[-1:] + ws
    if not ws:
        return None
    if ws == [BASIC]:
        return Key("PASSWORD", look="basic")
    if tuple(ws[-2:]) == SECRET_ID:
        return Key("SECRET", stored=True)
    for i in range(len(ws) - 1, -1, -1):
        found = _secret_at(ws, i)
        if found is None:
            continue
        kind, word = found
        if i and (ws[i - 1], word) in NOT_BEFORE:
            return None
        if ws[i] != word and (ws[i][: -len(word)], word) in NOT_BEFORE:
            return None  # glued: `NOPASSWD`
        nginx = i and ws[i - 1] in NGINX_UPSTREAMS and key == key.lower()
        if word == "pass" and nginx:
            return None
        after = ws[i + 1 :]
        said = "dated" if "last" in after[:-1] else ""
        if not said and len(after) > SENTENCE_WORDS and " " in last:
            said = "handed"
        if any(w in DESCRIPTORS for w in after[:-1] if w != LAST_ONLY):
            return None
        if after and after[-1] in DESCRIPTORS:
            return None
        if kind == "PASSWORD" and any(w in PASSWORD_DESCRIPTORS for w in after):
            return None
        return Key(
            kind,
            path_guard=len(ws) == 1 and ws[0] in PATH_GUARDED,
            count=(
                COUNT_DIGITS
                if i and word == "token" and ws[i - 1] in COUNTED
                else PASSED_DIGITS if ws == ["pass"] else 0
            ),
            named=ws == ["secret"],
            look=(
                said
                if said
                else (
                    "word"
                    if word in FOREIGN
                    else (
                        ("code" if ws[i - 1] in _READ_OUT else "opaque")
                        if (kind, word) == ("API_KEY", "key") and _half(ws, i)
                        else ""
                    )
                )
            ),
        )
    return None


rebuild()
