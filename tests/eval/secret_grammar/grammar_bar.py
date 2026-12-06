"""The secret grammar's acceptance bar, for a grammar lane (#3268). CI never
runs it as a command: the tests import its compare and read the baseline it
writes. From the repository root, after ``git fetch origin``:

    python -m tests.eval.secret_grammar.grammar_bar capture [--ref worktree] \\
        [--accept-loss CRC=REASON ...] [--accept-not-idempotent CRC=REASON ...] \\
        [--remove-row CRC=REASON ...]
    python -m tests.eval.secret_grammar.grammar_bar diff --base origin/main \\
        [--head worktree] [--stored DIR ...] [--fuzz SEED ...]

``capture`` runs once ``origin/main`` is an ancestor of ``HEAD``; else it
says to fetch and merge, and exits 1. It reads the corpus
(``grammar_corpus.corpus_texts``) with ``--ref``'s grammar and with
``origin/main``'s: for each pattern set and text, the spans found and the
replace shapes a second pass changes there. It refuses, exits 1 and writes
nothing on any of these, until the flag named with it gives the text's CRC
and a reason:

- a text that loses a character main's grammar covers (``--accept-loss``);
  on a marked row a loss of edge delimiters only is accepted unnamed
  (``excusable``), recorded with the reason "edge delimiters";
- a text failing in a replace shape it did not fail in with main's grammar
  (``--accept-not-idempotent``);
- a key of the baseline committed on ``origin/main`` that is no longer a
  corpus text, an edited row's old text included (``--remove-row``).

A name that matches nothing refused, or that lacks ``=`` or a reason, is a
usage error. ``grammar_baseline.json`` then records the reading, ``base``
(the ``origin/main`` commit read, with its subject), and this capture's
``accepted_losses``, ``accepted_not_idempotent`` and ``removed_rows``:
rewritten each time, never accumulated. CI never calls git: the tests run
the compare in process (``reading``, ``gate``, ``settle``) and read only the
committed baseline.

``diff`` compares ``--head``'s grammar (a ref, or the working tree) with
``--base``'s on the corpus, on every file under each ``--stored`` directory
(read only), and on each fuzz family per seed (``fuzz``; ``--fuzz`` adds
seeds, 12 when it is not given, none when it is given bare): it prints the
counts, every text that loses a character, and every text failing in a
replace shape it did not fail in with ``--base``'s grammar, with those
shapes. On the corpus it excuses only a marked row's edge delimiters. It
does not read ``accepted_losses``, so a loss ``capture`` accepted by name
still makes ``diff`` exit 1, and the PR body lists it. It exits 1 on any
other value loss in the corpus or stored text, or on a corpus or stored
text failing in a replace shape it did not fail in with ``--base``'s
grammar; fuzz findings are printed for the PR to list, but on the
``words`` family (#3276) a lost value character fails it
(``compare_words``).

Stored and generated text has no ground truth: a real secret can end in
``)`` or ``.``. So a loss there made only of edge delimiters is counted
apart and does not fail the run, and every one printed for stored text is
listed in the PR body for a person to read.

Each grammar is ``git show <ref>:faultmaven/infrastructure/security/
secret_patterns.py``, run as a module of its own (it imports only the
standard library), so two refs compare in one process.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import random
import re
import subprocess
import sys
import types

REPO = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from tests.unit.infrastructure.security import grammar_corpus as corpus  # noqa: E402
from tests.unit.infrastructure.security.test_decoded_reading_3212 import (  # noqa: E402
    _corpus,
)
from tests.unit.infrastructure.security.test_decoded_swallowed_keys_3229 import (  # noqa: E402
    _escaped,
)
from tests.unit.infrastructure.security.test_provider_token_shapes_3174 import (  # noqa: E402
    AZURE_ACCOUNT_KEY,
    AZURE_SAS_KEY,
    DISCORD_HOOK,
    SENDGRID,
    SQUARE_TOKEN,
    STRIPE_RESTRICTED,
    STRIPE_SECRET,
    STRIPE_WEBHOOK,
    SVIX_WEBHOOK,
)
from tests.unit.infrastructure.security.test_swallowed_keys_3229 import (  # noqa: E402
    _swallowing,
)

GRAMMAR = "faultmaven/infrastructure/security/secret_patterns.py"
BASELINE = REPO / "tests/unit/infrastructure/security/grammar_baseline.json"
SETS = ("secret", "sanitizer")


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], capture_output=True, text=True
    )


def _git(*args: str) -> str:
    done = _run(*args)
    if done.returncode:
        raise SystemExit(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def load(ref: str) -> types.ModuleType:
    """The grammar at ``ref`` (``worktree``: the working tree's)."""
    if ref == "worktree":
        name, source = ref, (REPO / GRAMMAR).read_text()
    else:
        name = _git("rev-parse", "--verify", ref + "^{commit}").strip()
        source = _git("show", f"{name}:{GRAMMAR}")
        # The subject keeps the line from reading as a hex secret to scanners.
        name += " " + _git("log", "-1", "--format=%s", name).strip()
    module = types.ModuleType(f"_grammar_{name[:12]}")
    sys.modules[module.__name__] = module  # a dataclass reads its module
    exec(compile(source, f"{name[:12]}:{GRAMMAR}", "exec"), module.__dict__)
    module.ref = name
    return module


def _sets(module: types.ModuleType) -> dict:
    return {"secret": module.SECRET_PATTERNS, "sanitizer": module.SANITIZER_PATTERNS}


# --- capture -----------------------------------------------------------------

#: What ``capture`` refuses unless it is named, each with its flag: a text
#: that loses a character main's grammar covers, a text failing in a replace
#: shape it did not fail in with main's grammar, and a key of main's
#: committed baseline no longer in the corpus.
KINDS = {
    "accepted_losses": "--accept-loss",
    "accepted_not_idempotent": "--accept-not-idempotent",
    "removed_rows": "--remove-row",
}


class UsageError(Exception):
    """A name given to ``capture`` that is malformed or matches nothing."""


def named(values: list, flag: str) -> dict:
    """``CRC=REASON`` arguments as a map; a missing ``=``, CRC or reason is a
    usage error."""
    names = {}
    for value in values:
        key, _, reason = value.partition("=")
        if not key.strip() or not reason.strip():
            raise UsageError(f"{flag} takes CRC=REASON, a non-empty reason: {value!r}")
        names[key.strip()] = reason
    return names


def _dump(data: dict) -> str:
    """The baseline as JSON, each text's spans on one line: every value is
    written by ``json.dumps`` and the document assembled around them."""
    entries = []
    for key in sorted(data):
        value = data[key]
        if key == "spans":
            sets = []
            for name in sorted(value):
                rows = [
                    f"   {json.dumps(crc)}: {json.dumps(spans)}"
                    for crc, spans in sorted(value[name].items())
                ]
                body = "{\n" + ",\n".join(rows) + "\n  }" if rows else "{}"
                sets.append(f"  {json.dumps(name)}: {body}")
            text = "{\n" + ",\n".join(sets) + "\n }"
        else:
            text = json.dumps(value, sort_keys=True)
        entries.append(f" {json.dumps(key)}: {text}")
    return "{\n" + ",\n".join(entries) + "\n}\n"


def reading(module: types.ModuleType, texts: list) -> dict:
    """``module``'s spans of each text, per set, and the texts it is not
    idempotent on, each with the replace shapes it fails in."""
    data: dict = {"spans": {}, "not_idempotent": {}}
    for name, patterns in _sets(module).items():
        spans = data["spans"][name] = {}
        failing = data["not_idempotent"][name] = {}
        for text in texts:
            found = module.find_redaction_spans(text, patterns)
            spans[corpus.crc(text)] = [[s.start, s.end] for s in found]
            shapes = corpus.failing_shapes(text, patterns, module.redact_spans)
            if shapes:
                failing[corpus.crc(text)] = shapes
    return data


def newly_failing(base: dict, new: dict, key: str) -> set:
    """The replace shapes that fail on ``new`` and did not on ``base``, for
    one text and set (each a ``not_idempotent`` map: CRC to shapes)."""
    return set(new.get(key, ())) - set(base.get(key, ()))


class _Span:
    def __init__(self, start: int, end: int) -> None:
        self.start, self.end = start, end


def gate(base: dict, new: dict, texts: dict, names: dict, old_keys=()) -> tuple:
    """(what ``new`` records, by kind; what it refuses, as (kind, CRC)).
    ``base`` is main's grammar's reading of the same ``texts`` (by CRC), and
    ``old_keys`` the keys of main's committed baseline. Refused unless
    ``names[kind]`` names it: a text that loses a character ``base`` covers in
    either set, but on a marked row a loss of edge delimiters only, which is
    accepted as "edge delimiters"; a text failing in a replace shape it
    did not fail in with main's grammar (``base``);
    an old key no longer in ``texts``. A name that matches nothing refused
    is a ``UsageError``."""
    marks = {corpus.crc(r.text): r.secrets for r in corpus.ROWS}
    found: dict = {kind: {} for kind in KINDS}
    for key, text in texts.items():
        for name in SETS:
            old = [_Span(a, b) for a, b in base["spans"][name][key]]
            now = [_Span(a, b) for a, b in new["spans"][name][key]]
            gone = corpus.covered(old) - corpus.covered(now)
            if gone - corpus.excusable(text, old, marks.get(key, ())):
                found["accepted_losses"][key] = None
            elif gone:
                found["accepted_losses"].setdefault(key, "edge delimiters")
            if newly_failing(
                base["not_idempotent"][name], new["not_idempotent"][name], key
            ):
                found["accepted_not_idempotent"][key] = None
    for key in old_keys:
        if key not in texts:
            found["removed_rows"][key] = None
    record: dict = {}
    refused = []
    for kind, flag in KINDS.items():
        given = names.get(kind, {})
        unused = set(given) - {k for k, why in found[kind].items() if why is None}
        if unused:
            raise UsageError(f"{flag} names nothing it refuses: {sorted(unused)}")
        record[kind] = {}
        for key, why in sorted(found[kind].items()):
            if why is None and key not in given:
                refused.append((kind, key))
            else:
                record[kind][key] = why or given[key]
    return record, refused


def settle(
    path: pathlib.Path,
    base: dict,
    new: dict,
    texts: dict,
    names: dict,
    name: str,
    old_keys=(),
) -> list:
    """Write ``new`` to ``path`` with what it records and ``name`` as its
    base (``gate``); write nothing and return the refusals if any."""
    record, refused = gate(base, new, texts, names, old_keys)
    if not refused:
        path.write_text(_dump({"base": name, **record, **new}))
    return refused


def capture(ref: str, names: dict, out: pathlib.Path = BASELINE, texts=None) -> int:
    """Read the corpus with ``ref``'s grammar and settle it against
    ``origin/main``'s grammar's reading of the same texts, once ``origin/main``
    is an ancestor of ``HEAD``."""
    texts = corpus.corpus_texts() if texts is None else texts
    by_crc = {corpus.crc(t): t for t in texts}
    assert len(by_crc) == len(texts), "a CRC collides"
    if _run("merge-base", "--is-ancestor", "origin/main", "HEAD").returncode:
        print("origin/main is not an ancestor of HEAD: fetch and merge it first")
        return 1
    main = load("origin/main")
    committed = _run("show", f"origin/main:{BASELINE.relative_to(REPO).as_posix()}")
    old_keys = set()
    if committed.returncode == 0:
        old_keys = set(json.loads(committed.stdout)["spans"]["secret"])
    base = reading(main, texts)
    new = reading(load(ref), texts)
    refused = settle(out, base, new, by_crc, names, main.ref, old_keys)
    for kind, key in refused:
        text = by_crc.get(key, "(no longer in the corpus)")
        print(f"refused: {key} ({KINDS[kind]}): {text!r}")
    if refused:
        print("nothing written: name each with its flag, CRC=REASON")
        return 1
    print(f"captured {len(texts)} texts at {ref} against {main.ref}")
    return 0


# --- the fuzz generator: the round-134 critique's, with #3212's and #3229's ---

_KEYS = ["password", "db_password", "token", "secret", "api_key", "PGPASSWORD", "pwd",
         "failed_password", "password2"]  # fmt: skip
_SEPS = ["=", ": ", ":", " = ", '": ', "=>", " ", '": "', ": '", '="', ': "', ' "']
_ATOMS = ["no", "yes", "true", "null", "0", "1234", "${X}", "<pw>", "{{", "${{", "$(cat",
          "/x)", "}}", "way", "out", "hunter2", "S3cret!", "***", "?", "n/a", "3306",
          "3306:3306", "/home/app", "ns/name", ":pwd", "%s",
          "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789", "postgres://u:" + "pw9x@db/x",
          "10.0.0.5", ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxIn0", "abcdefghij")),
          "mysql", "-phunter2", '-p"', "-p", "mysqldump", "[REDACTED:password]",
          "<PASSWORD_ab12>", "str)", "not", "changed", "<XXXXXX>", "~/src", "[path]",
          "secrets.X", "not provided"]  # fmt: skip
_GLUE = ["", " ", " ", " ", '"', "'", '"', "'", ",", ";", ".", ")", "}", "]", "\n", '\\"',
         "\\n", ": ", "=", "|", "&", "\\\n", "`", "!", "{", "[", "(", '" ', '",', '"}',
         "' ", '"\n', " ", " "]  # fmt: skip
_PRE = ["", "", "mysql -u root ", "mysql ", '{"', "- ", "export ", "--", "10.0.0.5",
        '{"cmd": "', 'sh -c "', "docker run ", "    "]  # fmt: skip


def _critic(seed: int, n: int) -> list:
    rng, out = random.Random(seed), []
    for _ in range(n):
        parts = []
        for _ in range(rng.randint(1, 3)):
            parts.append(rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS))
            for _ in range(rng.randint(1, 6)):
                parts.append(rng.choice(_GLUE) + rng.choice(_ATOMS))
            parts.append(rng.choice(_GLUE) + rng.choice(_GLUE))
        out.append("".join(parts))
    return out


def _esc(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


#: Keyed one-line lists, YAML flow and JSON arrays (#3260, #3180), with the
#: shapes the #3286 review found: blank and nested elements, a missing ``]``,
#: an unbalanced quote, ``\`` before ``]``, a glued next key, a next line
#: holding a key with an escaped-quoted value (a ConfigMap) and a MySQL
#: ``-p`` element.
_LIST_HEADS = ["{k}: ", "{k}=", '"{k}": ', '{{"{k}": ', "  {k}: ", "- {k}: ", "{k}:",
               '{{"cmd": "{k}: ']  # fmt: skip
_CLIENTS = ["", "", "", "mysql", "mysqladmin"]
_ELEMENTS = ["hunter2", "correct horse", "no way out", "S3cret!", "${X}", "no", "1234", "",
             " ", "[a", "[[b", "c]", "x'y", 'x"y', "a\\", "-phunter2", "-p'no way out'",
             '-p\\"S3cret\\"', "-p", "-uroot", "<PASSWORD_ab12>", "[REDACTED]"]  # fmt: skip
_QUOTES = ["", "", '"', "'", '\\"']
_COMMAS = [",", ", ", " ,", ",,"]
_CLOSES = ["]", "]", "]", "", "\\]", "]]", " ]", "]}"]
_TAILS = ["", "", ",", "}", "password=x9", ",token: abc", "token: abc", " token=abc",
          "\n  token: \\\"correct horse\\\"", "\\n  token: \\\"correct horse\\\"\\n\"}}",
          "\n", "\\n", '"}']  # fmt: skip


def _lists(seed: int, n: int) -> list:
    rng, out = random.Random(seed), []
    for _ in range(n):
        elements = [rng.choice(_CLIENTS)] if rng.random() < 0.25 else []
        for _ in range(rng.randint(0, 4)):
            quote = rng.choice(_QUOTES)
            close = quote if rng.random() < 0.875 else ""  # an unbalanced quote
            elements.append(quote + rng.choice(_ELEMENTS) + close)
        head = rng.choice(_LIST_HEADS).format(k=rng.choice(_KEYS))
        body = rng.choice(_COMMAS).join(elements) + rng.choice(_CLOSES)
        out.append(rng.choice(_PRE) + head + "[" + body + rng.choice(_TAILS))
    return out


#: The #3174 vendor tokens, a ``whsec_`` body alphanumeric and base64, and
#: the triggers that once hid a key (``dmesg.``, ``msg.``), as values glued by
#: ``/`` and ``+`` too, keyed and swallowed (a key glued after a value).
_VENDOR = [STRIPE_SECRET, STRIPE_RESTRICTED, STRIPE_WEBHOOK, SVIX_WEBHOOK, SENDGRID,
           SQUARE_TOKEN, "AccountKey=" + AZURE_ACCOUNT_KEY, "SharedAccessKey=" + AZURE_SAS_KEY,
           DISCORD_HOOK, "dmesg.", "msg.", "msg.payload", "sk_live_", "whsec_"]  # fmt: skip
_VENDOR_GLUE = _GLUE + ["/", "+", "", "/", "+", ";"]


def _vendor(seed: int, n: int) -> list:
    rng, out = random.Random(seed), []
    for _ in range(n):
        parts = []
        for _ in range(rng.randint(1, 3)):
            parts.append(rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS))
            for _ in range(rng.randint(1, 4)):
                atom = rng.choice(_VENDOR if rng.random() < 0.6 else _ATOMS)
                parts.append(rng.choice(_VENDOR_GLUE) + atom)
            parts.append(rng.choice(_VENDOR_GLUE) + rng.choice(_GLUE))
        out.append("".join(parts))
    return out


#: The #3276 key words, each a key in chained texts (``words``): the new key
#: family's words in every separator and case, the `*_PASS` and `passcode`
#: words, their suffixed and named-limit near misses (``_NEAR``), and main's
#: keys beside them, its suffixed keys and the provider shapes.
_STEMS = ("private", "encryption", "signing", "access", "master", "license", "consumer",
          "hmac", "jwt", "session", "deploy", "preshared", "shared")  # fmt: skip
_NEW_KEYS = sorted(
    {
        spelled
        for stem in _STEMS
        for sep in ("_", "-", "")
        for spelled in (stem + sep + "key", (stem + sep + "key").upper(),
                        stem + sep.replace("-", "") + "Key")  # fmt: skip
    }
    | {
        "shared_access_key",
        "shared-access-key",
        "SHARED_ACCESS_KEY",
        "account_key",
        "account-key",
        "ACCOUNT_KEY",
        "APP_KEY",
        "APPKEY",
        "AUTH_KEY",
        "AUTHKEY",
        "DD_APP_KEY",
        "TS_AUTHKEY",
        "db_private_key",
        "x.signing_key",
        "AWS_ACCESS_KEY",
    }
)
_NEW_PASS = ["DB_PASS", "RABBITMQ_DEFAULT_PASS", "X_PASS", "DB_PASS_", "passcode",
             "PASSCODE", "user_passcode", "PROXY_PASS"]  # fmt: skip
_NEAR = ["DB_PASS_FILE", "X_PASS_RATE", "DB_PASS2", "db_pw", "pswd", "credentials",
         "app_key", "authkey", "monkey", "keyboard", "AWS_ACCESS_KEY_ID", "private_key2",
         "license_key_old", "signing_key_id", "deploy_key_path", "accountkey"]  # fmt: skip
_OLD_KEYS = ["password", "password2", "PASSWORD_OLD", "passwd", "pwd", "secret",
             "client_secret", "secret_key", "SECRET_KEY_2", "token", "auth_token", "token2",
             "api_key", "apikey_old", "AccountKey", "SharedAccessKey",
             "AWS_SECRET_ACCESS_KEY", "aws_secret_access_key", "key", "Authorization",
             "PGPASSWORD", "failed_password"]  # fmt: skip
#: Values, each as pieces: ``v`` a value, ``c`` a command word, ``m`` a mark
#: a pass writes, ``k`` a shape's own word.
_VALUES = [[("v", "Xy7pQ2mR9vLk4W")], [("v", "10.0.0.5")], [("v", "10.0.0.5"), ("c", "mysql")],
           [("v", "AKIAIOSFODNN7EXAMPLE")], [("v", "ghp_" + "a1" * 18)],
           [("v", "sk-" + "Ab3" * 16)],
           [("v", ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxIn0", "abc")))],
           [("v", "/etc/ssl/tls.key")], [("v", "-----BEGIN PRIVATE KEY-----")],
           [("v", "<a>")], [("v", "${VAR}")], [("v", "none")], [("v", "12")],
           [("v", "user@example.com")], [("v", "https://u:pw9x@host/p")], [("v", "abc")],
           [("v", "hunter2")], [("v", "alias/my-kms")], [("m", "[REDACTED]")],
           [("m", "<PASSWORD_1>")], [("k", "Bearer "), ("v", "abcdef123456")],
           [("v", "S3cret!")], [("v", "ns/name")], [("v", "RS256")],
           [("v", "q2Wn8Lr+Tz4xY7/A9b==")], [("v", "a b")]]  # fmt: skip
_WORD_SEPS = ["=", ": ", "=", " = ", ":", '="', ": '", " ", "\t", ":\n  ", '": "', "=>",
              ": |\n  ", '":"']  # fmt: skip
_WORD_GLUE = ["", " ", ",", ";", "&", "\n", "\t", '" ', "' ", "\\n", " -p", "mysql -p",
              " --password ", "; mysql -u root -p", "|", ")", "]:", "@", "/", ". ", "<a>",
              "-", "_", '", "', "\n  "]  # fmt: skip
_WORD_PRE = ["", "", "", "", "", "", "--", "export ", '{"', "- ", "me@example.com--",
             "10.0.0.5"]  # fmt: skip


def _labelled(pieces: list) -> tuple:
    """(text, labels): each piece's text, its label repeated over it."""
    return "".join(t for _, t in pieces), "".join(k * len(t) for k, t in pieces)


def words(seed: int, n: int = 3000) -> list:
    """Chained texts, 2-4 keyed fragments and loose values each, one key at
    least a #3276 word, every character labelled (``_labelled``): ``k`` a
    key or a shape's word, ``s`` a separator, ``v`` a value, ``g`` glue, ``c``
    a command word, ``m`` a mark a pass writes. Each raw, and inside a JSON
    string literal (``{"log": "…"}``, escaped piece by piece, so the labels
    follow)."""
    rng, out = random.Random(f"3276-words-{seed}"), []
    for _ in range(n):
        pieces: list = []
        count = rng.randint(2, 4)
        new = rng.randrange(count)
        for i in range(count):
            pool = rng.choice(
                [_NEW_KEYS, _NEW_PASS, _NEAR]
                if i == new
                else [_OLD_KEYS, _OLD_KEYS, _NEW_KEYS, _NEW_PASS, _NEAR, None]
            )
            value = rng.choice(_VALUES)
            if rng.random() < 0.15:  # glued after an address
                value = [("v", "10.0.0.5"), *value]
            if pool is not None:
                pieces += [("g", rng.choice(_WORD_PRE)), ("k", rng.choice(pool)),
                           ("s", rng.choice(_WORD_SEPS))]  # fmt: skip
            pieces += value
            if i < count - 1 or rng.random() < 0.2:
                pieces.append(("g", rng.choice(_WORD_GLUE)))
        out.append(_labelled(pieces))
        wrapped = [("g", '{"log": "')]
        wrapped += [(k, json.dumps(t)[1:-1]) for k, t in pieces]
        out.append(_labelled(wrapped + [("g", '"}')]))
    return out


def fuzz(seed: int, n: int = 3000) -> dict:
    """Each family's texts, each raw and JSON-escaped once and twice:
    ``critique``, the round-134 critique's with #3212's and #3229's (#3257's
    16,575 at seed 12, unchanged by the families after it); ``lists`` and
    ``vendor``, 2,250 each per seed."""
    families = {
        "critique": _critic(seed, n)
        + _swallowing(seed, n // 4)
        + _escaped(seed, n // 8)
        + _corpus(seed),
        "lists": _lists(seed, n // 4),
        "vendor": _vendor(seed, n // 4),
    }
    return {
        family: [v for t in texts for v in (t, _esc(t, 1), _esc(t, 2))]
        for family, texts in families.items()
    }


# --- diff --------------------------------------------------------------------


def _stored(directories: list) -> list:
    """(path, text) of every file under ``directories`` that reads as UTF-8."""
    found = []
    for directory in directories:
        for path in sorted(pathlib.Path(directory).rglob("*")):
            if path.is_file():
                try:
                    found.append((str(path), path.read_text(encoding="utf-8")))
                except UnicodeDecodeError:
                    continue
    return found


def _compare(base, head, items: list, quote: bool) -> bool:
    """Print the counts over ``items`` (label, text, secrets), each text
    lost, and each text failing in a replace shape it did not fail in with
    ``base``'s grammar, with those shapes; whether any value character was lost
    or any such text was found. ``secrets`` None: stored or generated
    text, with no ground truth, whose edge-delimiter-only losses are counted
    apart for a person to read; else a corpus text, of which only a marked
    row's edge delimiters are excused (``grammar_corpus.excusable``), never a
    loss ``accepted_losses`` names."""
    failed = False
    for name in SETS:
        old, new = _sets(base)[name], _sets(head)[name]
        same = added = 0
        lost, delimiters, idem = [], [], []
        for label, text, secrets in items:
            a = base.find_redaction_spans(text, old)
            b = head.find_redaction_spans(text, new)
            gone = corpus.covered(a) - corpus.covered(b)
            if gone:
                edges = (
                    corpus.edge_delimiters(text, a)
                    if secrets is None
                    else corpus.excusable(text, a, secrets)
                )
                (delimiters if gone <= edges else lost).append(label)
            elif corpus.covered(b) - corpus.covered(a):
                added += 1
            else:
                same += 1
            now = corpus.failing_shapes(text, new, head.redact_spans)
            if now:
                was = corpus.failing_shapes(text, old, base.redact_spans)
                shapes = newly_failing({0: was}, {0: now}, 0)
                if shapes:
                    idem.append((label, ", ".join(sorted(shapes))))
        print(
            f"  {name}: {len(items)} texts, {same} same, {added} added, "
            f"{len(lost)} lost, {len(delimiters)} lost edge delimiters only, "
            f"{len(idem)} newly failing a replace shape"
        )
        for kind, labels in (("lost", lost), ("delimiters", delimiters)):
            for label in labels:
                print(f"    {kind}: {label!r}" if quote else f"    {kind}: {label}")
        for label, shapes in idem:
            shown = repr(label) if quote else label
            print(f"    idempotency: {shown} ({shapes})")
        failed |= bool(lost or idem)
    return failed


#: What a reading may leave in clear on ``words`` that main covered: a key's
#: own name, a separator, glue or a command word, each covered by main only
#: as the tail of another key's run (#3276). Any other label, a value
#: included, is a loss.
_ACCEPTED = {"k": "key", "s": "separator", "g": "glue", "c": "command word"}
#: Class 5 (#3276 ruling): a value main covered only through a reading that
#: any key at that place pre-empts. Main re-reads the text with every #3276
#: key replaced by each twin in turn; the loss is accepted only where every
#: lost value character stays clear under two of the three.
_TWINS = ("user_token", "api_key", "user_password2")
_WORDS_KEYS = frozenset(_NEW_KEYS) | frozenset(_NEW_PASS)


def _twin_clear(base, old, text: str, labels: str, values: set) -> list:
    """The twins (``_TWINS``) under which ``base`` leaves every index of
    ``values`` in clear, each twin standing in for every #3276 key."""
    clear = []
    for twin in _TWINS:
        pieces, moved, at = [], {}, 0
        for run in re.finditer(r"k+|[^k]+", labels):
            piece = text[run.start() : run.end()]
            if run.group()[0] == "k" and piece in _WORDS_KEYS:
                piece = twin
            else:
                moved.update((i, at + i - run.start()) for i in range(*run.span()))
            pieces.append(piece)
            at += len(piece)
        covered = corpus.covered(base.find_redaction_spans("".join(pieces), old))
        if not any(moved[i] in covered for i in values):
            clear.append(twin)
    return clear


def compare_words(base, head, texts: list) -> bool:
    """Print, per set, the counts over ``words`` texts, each text that loses
    a value character, and each accepted loss by class (``_ACCEPTED``, and
    class 5 with its twins, ``_twin_clear``); whether any text lost a
    character of another label."""
    failed = False
    for name in SETS:
        old, new = _sets(base)[name], _sets(head)[name]
        lost, accepted = [], []
        for text, labels in texts:
            gone = corpus.covered(
                base.find_redaction_spans(text, old)
            ) - corpus.covered(head.find_redaction_spans(text, new))
            kinds = {labels[i] for i in gone}
            values = {i for i in gone if labels[i] == "v"}
            twins = _twin_clear(base, old, text, labels, values) if values else []
            if kinds - _ACCEPTED.keys() - {"v"} or (values and len(twins) < 2):
                lost.append((text, "".join(text[i] for i in sorted(gone))))
            elif values:
                accepted.append((text, f"class 5: {', '.join(twins)} clear on main"))
            elif gone:
                classes = ", ".join(sorted(_ACCEPTED[k] for k in kinds))
                accepted.append((text, classes))
        print(
            f"  {name}: {len(texts)} texts, {len(lost)} lost a value, "
            f"{len(accepted)} lost only {', '.join(_ACCEPTED.values())} or class 5"
        )
        for text, chars in lost:
            print(f"    lost: {text!r} ({chars!r})")
        for text, classes in accepted:
            print(f"    accepted ({classes}): {text!r}")
        failed |= bool(lost)
    return failed


def diff(base_ref: str, head_ref: str, stored: list, seeds: list) -> int:
    base, head = load(base_ref), load(head_ref)
    print(f"base {base.ref}, head {head.ref}")
    marks = {r.text: r.secrets for r in corpus.ROWS}
    texts = corpus.corpus_texts()
    print(f"corpus: {len(texts)} texts")
    rows = [(t, t, marks.get(t, ())) for t in texts]
    failed = _compare(base, head, rows, quote=True)
    if stored:
        files = _stored(stored)
        size = sum(len(text) for _, text in files)
        print(f"stored: {len(files)} files, {size} characters, in {stored}")
        failed |= _compare(base, head, [(p, t, None) for p, t in files], quote=False)
    for seed in seeds:
        for family, generated in fuzz(seed).items():
            print(
                f"fuzz seed {seed}, {family}: {len(generated)} texts "
                "(printed, never failing)"
            )
            _compare(base, head, [(t, t, None) for t in generated], quote=True)
        chained = words(seed)
        print(f"fuzz seed {seed}, words: {len(chained)} texts (a lost value fails)")
        failed |= compare_words(base, head, chained)
    print(
        "FAIL: a value character lost or a new idempotency failure" if failed else "ok"
    )
    return 1 if failed else 0


def arguments(argv=None) -> argparse.Namespace:
    """The command line. ``--fuzz`` extends: ``--fuzz 12 --fuzz 13`` runs
    both seeds; not given, seed 12; given bare, no fuzz."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("capture", help="write the baseline")
    capture_parser.set_defaults(usage_error=capture_parser.error)
    capture_parser.add_argument("--ref", default="worktree")
    for flag in KINDS.values():
        capture_parser.add_argument(
            flag, action="append", default=[], metavar="CRC=REASON"
        )
    diff_parser = commands.add_parser("diff", help="compare two grammars")
    diff_parser.add_argument("--base", required=True)
    diff_parser.add_argument("--head", default="worktree")
    diff_parser.add_argument("--stored", action="append", default=[])
    diff_parser.add_argument("--fuzz", type=int, nargs="*", action="extend")
    args = parser.parse_args(argv)
    if args.command == "diff" and args.fuzz is None:
        args.fuzz = [12]
    return args


def main() -> int:
    args = arguments()
    if args.command == "capture":
        try:
            names = {
                kind: named(getattr(args, flag[2:].replace("-", "_")), flag)
                for kind, flag in KINDS.items()
            }
            return capture(args.ref, names)
        except UsageError as error:
            args.usage_error(str(error))
    return diff(args.base, args.head, args.stored, args.fuzz)


if __name__ == "__main__":
    sys.exit(main())
