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
  ``NOPASSWD``), or it is ``pass`` after an nginx upstream word in a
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
``tests/eval/redaction_acceptance/rows/rules.jsonl``. Built beside
``secret_patterns`` (D12): its ``SECRET_KEY_WORDS`` table, the dict keys'
procedure and the config extractor's and the gate's keyed checks are
replaced by this one at stages C-E.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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
}
#: Secret words read only as a whole word: glued, each is another word's end
#: (`bypass`, `compass`).
WEAK: dict[str, str] = {
    "pass": "PASSWORD",
    "pw": "PASSWORD",
}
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
    endpoint version filter store interval
    """.split())
#: Words that, right before a secret word, make the key name something else:
#: the name of a secret object (`existingSecret`, `imagePullSecrets`), a
#: count (`failed_password`), or a sudoers tag (`NOPASSWD`, glued).
NOT_BEFORE: frozenset[tuple[str, str]] = frozenset(
    {
        ("existing", "secret"),
        ("pull", "secret"),
        ("pull", "secrets"),
        ("failed", "password"),
        ("no", "passwd"),
    }
)
#: nginx's upstream directives (`proxy_pass`), always written in lower case;
#: an upper-case `PROXY_PASS` variable is a proxy's password.
NGINX_UPSTREAMS = frozenset({"proxy", "fastcgi", "uwsgi", "scgi", "grpc"})
#: Descriptors only after a password word (`passwordKey`: the name of the
#: key holding it); after `token` or `secret` a key is still the secret's.
PASSWORD_DESCRIPTORS = frozenset({"key"})
#: Keys read only as written: the variables whose value is documented as a
#: password (#3494), though `*_AUTH` names a method (`PG_AUTH=md5`).
VARIABLES: dict[str, str] = {
    "REDISCLI_AUTH": "PASSWORD",
    "REDIS_AUTH": "PASSWORD",
    "CONSUL_HTTP_AUTH": "PASSWORD",
    "NOMAD_HTTP_AUTH": "PASSWORD",
}
#: Keys read only in a URL query (`?auth=`): elsewhere each names a setting.
QUERY: dict[str, str] = {"auth": "PASSWORD"}
#: The keys whose value is a path when it is the working directory, as
#: their only word.
PATH_GUARDED = frozenset({"pwd", "oldpwd"})
#: The Vault AppRole secret id is a credential, though `id` is a descriptor.
SECRET_ID = ("secret", "id")
#: The longest key read: a longer one is no key.
MAX_KEY = 120

_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_INDEX = re.compile(r"(?:\.[0-9]+)+$")


@dataclass(frozen=True, slots=True)
class Key:
    """What a key names: the ``type`` of the secret, and whether its value
    is a working directory when it is a path (``path_guard``)."""

    type: str
    path_guard: bool = False


def words(segment: str) -> list[str]:
    """The lower-cased words of one key segment."""
    return [w.lower() for w in _WORD.findall(segment)]


def _secret_at(ws: list[str], i: int) -> tuple[str, str] | None:
    """The type and secret word ending at word ``i`` of ``ws``, if any."""
    w = ws[i]
    if i and (ws[i - 1], w) in PAIRS:
        return PAIRS[ws[i - 1], w], w
    if w in WORDS:
        return WORDS[w], w
    if w in WEAK:
        return WEAK[w], w
    if w in GLUED_PAIRS:
        return GLUED_PAIRS[w], w
    for glued in (WORDS, GLUED_PAIRS):
        for word, kind in glued.items():
            if w.endswith(word):
                return kind, word
    return None


def key_info(key: str, *, query: bool = False) -> Key | None:
    """What ``key`` names when it names a secret's value, else None.
    ``query``: the key is a URL query key."""
    if not key or len(key) > MAX_KEY:
        return None
    bare = key
    if bare in VARIABLES:
        return Key(VARIABLES[bare])
    path = _INDEX.sub("", bare.strip("."))
    segments = path.split(".")
    ws = words(segments[-1])
    if len(segments) > 1:
        # A pair may reach back over one dot (`tls.key`).
        before = words(segments[-2])
        if before and ws and (before[-1], ws[0]) in PAIRS:
            ws = before[-1:] + ws
    if not ws:
        return None
    if query and len(ws) == 1 and ws[0] in QUERY:
        return Key(QUERY[ws[0]])
    if tuple(ws[-2:]) == SECRET_ID:
        return Key("SECRET")
    for i in range(len(ws) - 1, -1, -1):
        found = _secret_at(ws, i)
        if found is None:
            continue
        kind, word = found
        if i and (ws[i - 1], word) in NOT_BEFORE:
            return None
        if ws[i] != word and (ws[i][: -len(word)], word) in NOT_BEFORE:
            return None  # glued: `NOPASSWD`
        nginx = i and ws[i - 1] in NGINX_UPSTREAMS and bare == bare.lower()
        if word == "pass" and nginx:
            return None
        after = ws[i + 1 :]
        if any(w in DESCRIPTORS for w in after):
            return None
        if kind == "PASSWORD" and any(w in PASSWORD_DESCRIPTORS for w in after):
            return None
        return Key(kind, path_guard=len(ws) == 1 and ws[0] in PATH_GUARDED)
    return None
