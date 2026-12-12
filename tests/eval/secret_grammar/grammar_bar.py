"""The secret grammar's acceptance bar, for a grammar lane (#3268). CI never
runs it as a command: the tests import its compare and read the baseline it
writes. From the repository root, after ``git fetch origin``:

    python -m tests.eval.secret_grammar.grammar_bar capture [--ref worktree] \\
        [--accept-loss CRC=REASON ...] [--accept-not-idempotent CRC=REASON ...] \\
        [--remove-row CRC=REASON ...]
    python -m tests.eval.secret_grammar.grammar_bar diff --base origin/main \\
        [--head worktree] [--stored DIR ...] [--fuzz SEED ...] \\
        [--words SEED ...] [--strict]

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
grammar. Fuzz findings are printed for the PR to list, each loss with its
classes (``loss_classes``: edge delimiters, the word-end limit, a closed
value past an unpaired quote, a join between two values, a key before a
value, one a logical line; none for a lost `-p` value character on a line
that tokenizes),
counted apart by whether the text tokenizes (``grammar_corpus.tokenizes``);
a fuzz loss with no class fails. The ``words`` family (#3276) runs on its own seeds
(``--words`` replaces them, ``WORD_SEEDS`` when it is not given), in up to
four processes, and fails on any loss outside its accepted classes
(``compare_words``), or with ``--strict`` on any character ``--base``
covers that ``--head`` does not.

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
import contextlib
import io
import json
import multiprocessing
import pathlib
import random
import re
import subprocess
import sys
import types
from typing import List, NamedTuple, Tuple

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
            edges = corpus.excusable(text, old, marks.get(key, ()))
            closed = corpus.closed_value_loss(text, old, now) - corpus.occurrences(
                text, marks.get(key, ())
            )
            if gone - edges - closed:
                found["accepted_losses"][key] = None
            elif gone:
                why = "edge delimiters" if gone <= edges else "a closed value (#3272)"
                found["accepted_losses"].setdefault(key, why)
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


#: MySQL command lines (#3355): words drawn at random and joined by blanks,
#: holding every attempt start (a client then a blank, a quote and a blank,
#: or a quote glued to `<` or `>`), quotes that pair and that do not (an
#: apostrophe, a lone quote), and `-p` values exempt and not.
_COMMAND_PIECES = ["mysql", "mysqldump", "-u", "root", "-p3306", "-pno!", "-pS3cret",
                   "-p$(cat /x)", "-p${PW}", '"', "'", '"a b"', "'a b'", '"-pQ1"',
                   "-p'no way'", '-p"$(cat /x)"', "-p[REDACTED]", "token: x", '"token: x"',
                   "password=y", "|", ";", "&&", "db", "$(mysql", ")", "-pA;mysql",
                   'mysql"<x', "-e", '"select 1"', '\\"', "[mysql,", "-pZ]", 'x"', "-p<x>",
                   "<dump.sql", 'PASSWORD="q r"', '"mysql"<x', "'mysql'<dump.sql",
                   '"/usr/bin/mysql"<d.sql', "mysql'<x", 'x mysql"<x', '"a mysql"<x',
                   'mysql">out', "it's", '"x', "-pT0p", '"-p', '-p"Q r"', 'mysql"',
                   "mysql'"]  # fmt: skip


def _commands(seed: int, n: int) -> list:
    rng, out = random.Random(f"3355-commands-{seed}"), []
    for _ in range(n):
        text = " ".join(rng.choice(_COMMAND_PIECES) for _ in range(rng.randint(3, 9)))
        out.append(text if "mysql" in text else "mysql " + text)
    return out


#: Continued MySQL command lines (#3355): ``_COMMAND_PIECES`` and the pieces of
#: a key decoded from a JSON string (`secret\":`) and a `-p` value whose
#: quote closes on a later line, joined by blanks, `\`-newlines (`\r\n` too)
#: and newlines. ``_commands`` holds no continuation.
_JOINS = [" ", " ", " ", " ", " \\\n", "\\\n", " \\\r\n", "\n"]
_CONTINUED_PIECES = ['secret\\":', ";x", '-p\\\\\\"correct', "-p'correct", "horse",
                     'db\\"', "db'", '\\"secret\\":']  # fmt: skip


def _continued(seed: int, n: int) -> list:
    rng, out = random.Random(f"3355-continued-{seed}"), []
    pieces = _COMMAND_PIECES + _CONTINUED_PIECES
    for _ in range(n):
        words = [rng.choice(pieces) for _ in range(rng.randint(3, 9))]
        text = words[0]
        for word in words[1:]:
            text += rng.choice(_JOINS) + word
        out.append(text if "mysql" in text else "mysql " + text)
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


#: #3272's judge, which reads a value whole after its extent: a random-token
#: secret (no word list); an exempt value, then an unkeyed next item; quoted
#: bracket words, marks a pass writes and not.
_EXEMPT = ["yes", "null", "${X}", "<PASSWORD_ab12>", "[REDACTED]", "[REDACTED:password]",
           "[password]", "520", "/home/app", "ns/name", "", "***", "$(cat /x)"]  # fmt: skip
_BRACKET_WORDS = ["[info]", "[hunter2]", "[ERROR]", "[REDACTED]", "[api_key]", "[ip]",
                  "[Password]", "[REDACTED:PASSWORD]", "[PASSWORD_REDACTED]"]  # fmt: skip
_WRAPS = ["{}", '"{}"', "'{}'", '\\"{}\\"', "[{}]", '["{}"]', "['{}', x]"]
_NEXT = [
    ',"{}"',
    ",{}",
    '],"{}"',
    ";({})",
    " {}",
    ',"u":"{}"',
    "}}[info] {}",
    '", "{}"',
]
_TOKEN = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#%^&*+_-/."


def _judged(seed: int, n: int) -> list:
    rng, out = random.Random(seed), []
    for _ in range(n):
        token = "".join(rng.choice(_TOKEN) for _ in range(rng.randint(4, 14)))
        head = rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS)
        kind = rng.randrange(3)
        if kind == 0:
            value = rng.choice(_WRAPS).format(rng.choice(_EXEMPT))
            value += rng.choice(_NEXT).format(token)
        elif kind == 1:
            value = rng.choice(_WRAPS).format(token) + rng.choice(_GLUE)
        else:
            word = rng.choice(_BRACKET_WORDS)
            value = rng.choice(_WRAPS).format(rng.choice([word, f"{word} {token}"]))
        out.append(head + value + rng.choice(_GLUE) + rng.choice(_GLUE))
    return out


#: #3303's URL census, drawn at random: a scheme, a separator spelling (every
#: other '/' spelt alike), a userinfo, a host and an enclosing context; and,
#: as often, an authority with no userinfo whose port or path holds what a
#: userinfo reading could take for a password (the over-read class).
_URL_SCHEMES = ["postgres", "postgresql+psycopg2", "redis", "mongodb+srv", "https",
                "s3a", "ftp", "HTTPS", "git+https", "x-https", "smb", "ssh"]  # fmt: skip
_URL_SPELLINGS = [("://", "/"), (":\\/\\/", "\\/"), (":\\\\/\\\\/", "\\\\/"),
                  ("\\u003a\\/\\/", "\\/"), (":/\\/", "/"), (":\\//", "/")]  # fmt: skip
_URL_PASS = ["Pr0dPassw0rd", "S3cond-Pw9z", "x", "<pw>", "${DB_PASS}", "p%40ss", "a/b",
             "ab@cd", "ab:cd", "ab?cd", "ab#cd", "ab,cd", "ab;cd", "pw$x", "123/Pr0d"]  # fmt: skip
_URL_USERS = ["u", "", "me@x.io", "AKIAIOSFODNN7EXAMPLE", "[abc", "app_user", "${USER}"]
_URL_HOSTS = ["db", "db:5432/app", "[::1]:5432", "10.0.0.5", "/db?host=/run/pg", "",
              "?host=/run", "#f", "'db'", "%2Ftmp%2Fs.sock/db", "h1:27017,h2:27017/db",
              "\\db.x", "h/x9@h2", "cache?auth=Pr0d"]  # fmt: skip
_URL_PORTS = ["443", "${PORT}", "$PORT", "{port}", "<port>", "org", "share", "3000:3001",
              "name"]  # fmt: skip
_URL_PATHS = ["/@vite/client", "/users/@me", "/repo.git@v1", "/key@v", "/dir/f@2x.png",
              "/maps/@37.7,-122.4,15z", "/v1,OWNER=ops@example.com", "/"]  # fmt: skip
_URL_WRAPS = ["{}", "x {} y", 'X="{}"', "X='{}'", '{{"u": "{}"}}', "`{}`", "({})", "<{}>",
              "[db]({})", "see {}.", "{}, then", "url: {}", 'X="{},{}"', "{} {}", "{};{}",
              '["{}", "{}"]', 'X="redis://:${{P}}@cache,{}"', "{}\n{}"]  # fmt: skip


def _urls(seed: int, n: int) -> list:
    rng, out = random.Random(seed), []

    def url() -> str:
        sep, slash = rng.choice(_URL_SPELLINGS)
        if rng.random() < 0.5:
            port, path = rng.choice(_URL_PORTS), rng.choice(_URL_PATHS)
            authority = rng.choice(["localhost", "h.example.com", "github.com"])
            rest = f"{authority}:{port}{path}"
        else:
            user, password = rng.choice(_URL_USERS), rng.choice(_URL_PASS)
            info = password if rng.random() < 0.1 else f"{user}:{password}"
            rest = f"{info}@{rng.choice(_URL_HOSTS)}"
        return rng.choice(_URL_SCHEMES) + sep + rest.replace("/", slash)

    for _ in range(n):
        wrap = rng.choice(_URL_WRAPS)
        out.append(wrap.format(*(url() for _ in range(wrap.count("{}")))))
    return out


#: The words #3276's part A adds (``words``): upper-case `*_PASS` and
#: `passcode`, each read where the key ends at it, in their spellings; their
#: near misses, which stay clear (``_NEAR``: suffixed, lower-case `pass`,
#: `pw`, `pswd`); main's keys, its suffixed keys and
#: provider shapes beside them; and values that carry a key of their own
#: (glued after an address, a PEM header with a value glued on, a client's
#: `-p`), where one reading can pre-empt another.
_ADDED = ["DB_PASS", "RABBITMQ_DEFAULT_PASS", "X_PASS", "DB_PASS_", "A1_PASS",
          "MYSQL_ROOT_PASS", "SMTP_PASS-", "PROXY_PASS", "passcode", "PASSCODE",
          "Passcode", "user_passcode", "userPasscode", "user-passcode",
          "x.passcode"]  # fmt: skip
_NEAR = ["DB_PASS_FILE", "X_PASS_RATE", "DB_PASS2", "DB_PASS_OLD", "db_pass", "db_pw",
         "pswd", "bypass", "PASSED", "credentials"]  # fmt: skip
_OLD_KEYS = ["password", "password2", "PASSWORD_OLD", "passwd", "pwd", "pwd2", "secret",
             "secret_2", "client_secret", "secret_key", "SECRET_KEY_2", "token", "token2",
             "auth_token", "api_key", "api_key_old", "apikey_old", "AccountKey",
             "SharedAccessKey", "AWS_SECRET_ACCESS_KEY", "aws_secret_access_key", "key",
             "Authorization", "PGPASSWORD", "failed_password", "user_password2",
             "db.password"]  # fmt: skip
#: Values, each as pieces: ``v`` a value, ``c`` a command word, ``m`` a mark
#: a pass writes, ``k`` and ``s`` a key and separator a value carries.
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
           [("v", "q2Wn8Lr+Tz4xY7/A9b==")], [("v", "a b")],
           [("v", "10.0.0.5"), ("k", "password2"), ("s", ": "), ("v", "12345")],
           [("v", "10.0.0.5"), ("k", "token2"), ("s", "="), ("v", "Zx81kd92Lq")],
           [("v", "10.0.0.5"), ("c", "mysql"), ("g", " -p"), ("v", "hunter2")],
           [("c", "mysql"), ("g", " -u root -p"), ("v", "hunter2")],
           [("v", "-----BEGIN PRIVATE KEY-----"), ("v", "hunter2")],
           [("v", "AccountKey=" + "A" * 86 + "==")],
           [("v", "192.168.1.20"), ("g", ":"), ("v", "5432")],
           [("v", "postgres://u:pw9x@10.0.0.5/db")],
           [("v", "xoxb-123456789012-abcdefghijkl")],
           [("v", "AKIAIOSFODNN7EXAMPLE"), ("k", "secret2"), ("s", "="),
            ("v", "wJalrXUtnFEMIK7MDENGbPxRfiCY")],
           [("v", '["hunter2", "abc9x"]')],
           [("v", "user@example.com"), ("k", "pwd2"), ("s", ": "), ("v", "Q9x8w7v6")]]  # fmt: skip
_WORD_SEPS = ["=", ": ", "=", " = ", ":", '="', ": '", " ", "\t", ":\n  ", '": "', "=>",
              ": |\n  ", '":"', "='", ': "', ' "']  # fmt: skip
_WORD_GLUE = ["", " ", ",", ";", "&", "\n", "\t", '" ', "' ", "\\n", " -p", "mysql -p",
              " --password ", "; mysql -u root -p", "|", ")", "]:", "@", "/", ". ", "<a>",
              "-", "_", '", "', "\n  "]  # fmt: skip
#: Before a key, as pieces: ``--`` with the separator `` `` is its flag form
#: (``_a_flag``); an address the sanitizer reads is a value.
_WORD_PRE = [[], [], [], [], [], [], [("g", "--")], [("g", "export ")], [("g", '{"')],
             [("g", "- ")], [("v", "me@example.com"), ("g", "--")],
             [("v", "10.0.0.5")]]  # fmt: skip


class Labelled(NamedTuple):
    """A ``words`` text, each character's label and the index of its piece."""

    text: str
    labels: str
    pieces: Tuple[int, ...]


def _labelled(pieces: list) -> Labelled:
    """Each piece's text, its label and its index repeated over it."""
    return Labelled(
        "".join(t for _, t in pieces),
        "".join(k * len(t) for k, t in pieces),
        tuple(n for n, (_, t) in enumerate(pieces) for _ in t),
    )


def words(seed: int, n: int = 3000) -> List[Labelled]:
    """Chained texts, 2-4 keyed fragments and loose values each, one key at
    least a word part A adds (``_ADDED``), every character labelled: ``k`` a
    key or a shape's word, ``s`` a separator, ``v`` a value, ``g`` glue, ``c``
    a command word, ``m`` a mark a pass writes. Each raw, and inside a JSON
    string literal (``{"log": "…"}``) escaped once and twice, piece by
    piece, so the labels follow."""
    rng, out = random.Random(f"3276-words-{seed}"), []
    for _ in range(n):
        pieces: list = []
        count = rng.randint(2, 4)
        new = rng.randrange(count)
        for i in range(count):
            pool = (
                _ADDED
                if i == new
                else rng.choice([_OLD_KEYS, _OLD_KEYS, _OLD_KEYS, _ADDED, _NEAR, None])
            )
            value = list(rng.choice(_VALUES))
            if rng.random() < 0.25:  # glued after an address
                value = [("v", "10.0.0.5"), *value]
            if pool is not None:
                pieces += [*rng.choice(_WORD_PRE), ("k", rng.choice(pool)),
                           ("s", rng.choice(_WORD_SEPS))]  # fmt: skip
            pieces += value
            if i < count - 1 or rng.random() < 0.2:
                pieces.append(("g", rng.choice(_WORD_GLUE)))
        out.append(_labelled(pieces))
        escaped = pieces
        for _depth in (1, 2):
            escaped = [(k, json.dumps(t)[1:-1]) for k, t in escaped]
            out.append(_labelled([("g", '{"log": "'), *escaped, ("g", '"}')]))
    return out


def fuzz(seed: int, n: int = 3000) -> dict:
    """Each family's texts, each raw and JSON-escaped once and twice:
    ``critique``, the round-134 critique's with #3212's and #3229's (#3257's
    16,575 at seed 12, unchanged by the families after it); ``lists``,
    ``vendor`` and ``judged`` (#3272), 2,250 each per seed; ``urls`` (#3303),
    3,000 per seed; ``commands`` and ``continued`` (#3355), 4,500 each per
    seed."""
    families = {
        "critique": _critic(seed, n)
        + _swallowing(seed, n // 4)
        + _escaped(seed, n // 8)
        + _corpus(seed),
        "lists": _lists(seed, n // 4),
        "vendor": _vendor(seed, n // 4),
        "judged": _judged(seed, n // 4),
        "urls": _urls(seed, n // 3),
        "commands": _commands(seed, n // 2),
        "continued": _continued(seed, n // 2),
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


#: A redirect-form attempt start after a client, its quote glued to `<` or
#: `>` (`mysql"<dump.sql`), which ends a command word (#3355); escaped as a
#: JSON string escapes it (`mysql\"<x`), where the decoded levels read it.
_REDIRECT_START = r"""\\*["'][<>]"""
#: What may follow a closed value's closing quote: quotes, backslashes and
#: closing punctuation.
_CLOSE_RUN = corpus._CLOSERS + "\\`\u201d\u2019"


def _cover(read, text: str, at: int) -> set:
    """The characters of ``text`` that ``read`` covers reading ``text[at:]``
    alone."""
    return {i + at for i in corpus.covered(read(text[at:]))}


def _word_end(base, text: str, a: int, lost: list, read_base, read_head) -> bool:
    """The word-end limit on the logical line at ``a``, one that does not
    tokenize (``grammar_corpus.tokenizes``; on one that does, the start's
    own read is the line's, #3379): a redirect-form start ``k`` before the
    first lost character, where neither grammar reading ``text[k:]`` alone
    covers a lost character, and main reading from some client before ``k``
    on the line covers them all: main's read began at an earlier client and
    stepped over ``k``."""
    if corpus.tokenizes(text[a : _logical_end(text, a)]):
        return False
    chars = set(lost)
    starts = re.compile(base._MYSQL_CLIENT + _REDIRECT_START)
    clients = re.compile(base._MYSQL_CLIENT)
    for k in starts.finditer(text, a, lost[0]):
        at = k.start()
        if chars & (_cover(read_base, text, at) | _cover(read_head, text, at)):
            continue
        if any(
            chars <= _cover(read_base, text, c.start())
            for c in clients.finditer(text, a, at)
        ):
            return True
    return False


def _closed_past_unpaired(text: str, a: int, lost: list, new: list) -> bool:
    """L-C on the line at ``a``: a span of head's ending at or before the
    first lost character, read as closed (``_CLOSE`` at its end), where only
    the run after its end of closing quotes, backslashes and closing
    punctuation is lost, and the line before the value's opener (or the span,
    with none) does not tokenize: the unpaired quote lies before the read."""
    for span in new:
        if not a <= span.start <= span.end <= lost[0]:
            continue
        if not corpus._CLOSE.match(text, span.end):
            continue
        end = span.end
        while end < len(text) and text[end] in _CLOSE_RUN:
            end += 1
        opener = corpus._OPEN.search(text, max(a, span.start - 8), span.start)
        before = text[a : opener.start() if opener else span.start]
        if set(lost) <= set(range(span.end, end)) and not corpus.tokenizes(before):
            return True
    return False


def _continues(text: str, newline: int) -> bool:
    """Whether the newline at ``newline`` continues its line: an odd run of
    `\\` before it (a `\\r` between them included); an even run is escaped
    backslashes (#3379)."""
    end = newline - 1 if text.endswith("\r", 0, newline) else newline
    start = end
    while start and text[start - 1] == "\\":
        start -= 1
    return (end - start) % 2 == 1


def _logical_start(text: str, i: int) -> int:
    """The start of the logical line holding ``i``: its line's start, walked
    back over every line that ends in a continuation (``_continues``), the
    command reader's own unit (#3355)."""
    a = text.rfind("\n", 0, i) + 1
    while a > 0 and _continues(text, a - 1):
        a = text.rfind("\n", 0, a - 1) + 1
    return a


def _logical_end(text: str, a: int) -> int:
    """The end of the logical line starting at ``a``: its first newline that
    does not continue it (``_continues``), or the end of the text."""
    end = text.find("\n", a)
    while end != -1 and _continues(text, end):
        end = text.find("\n", end + 1)
    return len(text) if end == -1 else end


#: One quote at its depth: the quote and the backslashes before it.
_QUOTE = re.compile(r"""\\*+["']""")
#: A spaced expression (`$(cat /x)`, `{{ .Values.pw }}`), through its closer
#: and across continuations, never past the next opening (linear).
_SPACED_PART = r"(?:\\\r?\n|(?!\$\(|\{\{)[^\r\n])"
_SPACED = re.compile(
    rf"\$\((?:(?!\)){_SPACED_PART})*+\)|\$?\{{\{{(?:(?!\}}\}}){_SPACED_PART})*+\}}\}}"
)
#: A `-p` word's flag: at the word's start, behind its opening quote if any.
_P_FLAG = re.compile(r"""(?:\\*+["'])?-p""")


def _words(line: str, at: int = 0) -> list:
    """The shell words of ``line`` from ``at``, each ``(start, end)``: a quote
    stays open until the same quote after as many backslashes, a blank
    outside one ends a word, and a spaced expression (``_SPACED``) is one
    run of its word (`-p$(cat /x)S3cret` is one word) (#3379)."""
    words, start, quote, i = [], None, "", at
    while i < len(line):
        spaced = None if quote else _SPACED.match(line, i)
        found = None if spaced else _QUOTE.match(line, i)
        if not (spaced or found or quote or not line[i].isspace()):
            if start is not None:
                words.append((start, i))
            start, i = None, i + 1
            continue
        start = i if start is None else start
        if found and not quote:
            quote = found.group()
        elif found and found.group() == quote:
            quote = ""
        i = (spaced or found).end() if spaced or found else i + 1
    if start is not None:
        words.append((start, len(line)))
    return words


def _exempt(base, value: str) -> bool:
    """Whether a `-p` word's ``value``, its quotes dropped, is whole a port, a
    status word or a reference in ``base``'s grammar, an opening (`$(cat`)
    only with its whole spaced expression; empty, a bare `-p`, it is."""
    plain = _QUOTE.sub("", value)
    shapes = (
        rf"(?:{base._PORT}|{base._STATUS}|(?!{base._OPENS}){base._REFERENCE}"
        rf"|{base._OPENS}(?:{_SPACED.pattern}))"
    )
    return not plain or re.fullmatch(shapes, plain, re.IGNORECASE) is not None


def _value_lost(base, text: str, a: int, lost: list) -> bool:
    """A lost value character on the logical line at ``a`` (#3379): the line
    tokenizes (``grammar_corpus.tokenizes``), and a lost character lies in
    the value of a `-p` word (``_words``) after a client, a value not whole
    exempt (``_exempt``). No class excuses it."""
    line = text[a : _logical_end(text, a)]
    client = re.compile(base._MYSQL_CLIENT).search(line)
    if not client or not corpus.tokenizes(line):
        return False
    chars = {i - a for i in lost}
    for start, end in _words(line, client.end()):
        flag = _P_FLAG.match(line, start, end)
        if flag and chars & set(range(flag.end(), end)):
            if not _exempt(base, line[flag.end() : end]):
                return True
    return False


def _runs(lost: list) -> list:
    """The maximal runs of consecutive indices in ``lost`` (sorted)."""
    runs = [[lost[0]]]
    for i in lost[1:]:
        if i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


#: A key and its separator, between optional blanks: what ``key before a
#: value`` may lose, by its own text.
_KEY_RUN = re.compile(r"[ \t]*+[A-Za-z_][\w.-]*+[=:][ \t]*+")


def _key_before_value(text: str, a: int, lost: list, new: list) -> bool:
    """``key before a value`` on the logical line at ``a`` (#3379): each run
    of lost characters is, by its own text, a key and its separator between
    optional blanks (``_KEY_RUN``), a span of head's starts where the run
    ends, and the text before the run, blanks dropped, does not end in `=` or
    `:` (the run is no value itself). It reads neither grammar."""
    starts = {s.start for s in new}
    for run in _runs(lost):
        end = run[-1] + 1
        if not _KEY_RUN.fullmatch(text, run[0], end) or end not in starts:
            return False
        if text[a : run[0]].rstrip(" \t").endswith(("=", ":")):
            return False
    return True


def _between_values(base, text: str, a: int, lost: list, new: list) -> bool:
    """``between values`` on the logical line at ``a``: head has a span on the
    line ending at or before the first lost character and one starting after
    the last, and each run of lost characters is, by its own text, only
    blanks and continuations, bare `-p` and `-p` words whole exempt
    (``_exempt``) (#3379)."""
    left = [s for s in new if a <= s.start and s.end <= lost[0]]
    right = [
        s for s in new if s.start > lost[-1] and _logical_start(text, s.start) == a
    ]
    if not left or not right:
        return False
    for run in _runs(lost):
        piece = text[run[0] : run[-1] + 1]
        for start, end in _words(piece):
            word = piece[start:end].rstrip("\\")
            flag = _P_FLAG.match(word)
            if word and not (flag and _exempt(base, word[flag.end() :])):
                return False
    return True


def _line_class(base, text: str, a: int, lost: list, new: list, read_base, read_head):
    """The first class of ``loss_classes`` that holds on the logical line at
    ``a``, or None."""
    if _closed_past_unpaired(text, a, lost, new):
        return "closed value past an unpaired quote"
    if _word_end(base, text, a, lost, read_base, read_head):
        return "word-end limit"
    if _between_values(base, text, a, lost, new):
        return "between values"
    if _key_before_value(text, a, lost, new):
        return "key before a value"
    return None


def loss_classes(
    base, text: str, old: list, new: list, gone: set, read_base, read_head
) -> list:
    """The declared classes of a generated text's loss ``gone``, the
    characters ``old`` (main's spans) covers that ``new`` (head's) leaves in
    clear; ``read_base`` and ``read_head`` read a text with each grammar on
    the set (#3355). ``edge delimiters`` (``grammar_corpus.edge_delimiters``)
    when that is all it is. Else none when a logical line (``_logical_start``)
    loses a value character (``_value_lost``, #3379); else each logical line
    holding a lost character other than an edge delimiter takes the first
    class that holds on it, and every line must take one: ``closed value
    past an unpaired quote`` (L-C, ``_closed_past_unpaired``) when only the
    closing quote, backslashes and closers after a value head reads as
    closed are lost, and the line before that value does not tokenize
    (``grammar_corpus.tokenizes``); ``word-end limit`` (``_word_end``) on a
    line that does not tokenize, when a redirect-form start before them
    reads none of them from itself, in either grammar, and main reads them
    all from an earlier client on the line; ``between values``
    (``_between_values``) when they lie between two of head's spans and are,
    by their own text, blanks, bare `-p` and exempt `-p` words; ``key before
    a value`` (``_key_before_value``) when each run is, by its own text, a
    key and its separator that a span of head's follows, not itself in value
    position. The classes of the lines, each once; empty: the loss is
    unclassed."""
    edges = corpus.edge_delimiters(text, old)
    if gone <= edges:
        return ["edge delimiters"]
    lines: dict = {}
    for i in sorted(gone - edges):
        lines.setdefault(_logical_start(text, i), []).append(i)
    if any(_value_lost(base, text, a, lost) for a, lost in lines.items()):
        return []
    classes: list = []
    for a, lost in lines.items():
        found = _line_class(base, text, a, lost, new, read_base, read_head)
        if found is None:
            return []
        if found not in classes:
            classes.append(found)
    return classes


def _compare(base, head, items: list, quote: bool, classed: bool = False) -> bool:
    """Print the counts over ``items`` (label, text, secrets), each text
    lost, and each text failing in a replace shape it did not fail in with
    ``base``'s grammar, with those shapes; whether any value character was lost
    or any such text was found. ``secrets`` None: stored or generated
    text, with no ground truth, whose edge-delimiter-only losses are counted
    apart for a person to read; else a corpus text, of which only a marked
    row's edge delimiters are excused (``grammar_corpus.excusable``), never a
    loss ``accepted_losses`` names. ``classed`` (the fuzz families): each
    loss is printed with its classes (``loss_classes``), the losses and the
    new replace-shape failures are counted apart by whether the text
    tokenizes (``grammar_corpus.tokenizes``, every line), and only an
    unclassed loss is a finding."""
    failed = False
    for name in SETS:
        old, new = _sets(base)[name], _sets(head)[name]
        same = added = 0
        lost, delimiters, idem, unclassed = [], [], [], 0
        readers = (
            lambda t, p=old: base.find_redaction_spans(t, p),
            lambda t, p=new: head.find_redaction_spans(t, p),
        )
        for label, text, secrets in items:
            a = base.find_redaction_spans(text, old)
            b = head.find_redaction_spans(text, new)
            gone = corpus.covered(a) - corpus.covered(b)
            if gone and classed:
                classes = loss_classes(base, text, a, b, gone, *readers)
                unclassed += not classes
                kind = "delimiters" if classes == ["edge delimiters"] else "lost"
                why = ", ".join(classes) or "UNCLASSED"
                (delimiters if kind == "delimiters" else lost).append(
                    (label, f" ({why})")
                )
            elif gone:
                edges = (
                    corpus.edge_delimiters(text, a)
                    if secrets is None
                    else corpus.excusable(text, a, secrets)
                    | corpus.closed_value_loss(text, a, b)
                    - corpus.occurrences(text, secrets)
                )
                (delimiters if gone <= edges else lost).append((label, ""))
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
        split = ""
        if classed:
            whole = sum(all(map(corpus.tokenizes, t.split("\n"))) for t, _ in lost)
            idem_whole = sum(all(map(corpus.tokenizes, t.split("\n"))) for t, _ in idem)
            split = (
                f" (tokenizing: {whole} lost, {idem_whole} newly failing; "
                f"{unclassed} lost unclassed)"
            )
        print(
            f"  {name}: {len(items)} texts, {same} same, {added} added, "
            f"{len(lost)} lost, {len(delimiters)} lost edge delimiters only, "
            f"{len(idem)} newly failing a replace shape{split}"
        )
        for kind, labels in (("lost", lost), ("delimiters", delimiters)):
            for label, why in labels:
                shown = repr(label) if quote else label
                print(f"    {kind}: {shown}{why}")
        for label, shapes in idem:
            shown = repr(label) if quote else label
            print(f"    replace shape: {shown} ({shapes})")
        failed |= bool(unclassed) if classed else bool(lost or idem)
    return failed


#: What a reading may leave in clear on ``words`` that main covered, besides
#: class 5: a key's own name, a separator, glue or a command word, and only
#: where main covered it as the tail of another key's run (``_a_runs_tail``).
#: Any other loss, a value included, fails.
_ACCEPTED = {"k": "key", "s": "separator", "g": "glue", "c": "command word"}
#: Class 5 (#3276 rulings 7458177871, 7499430790): a value main covered only
#: through a reading that any key at that place pre-empts. Main re-reads the
#: text with one added key at a time replaced by each twin, spelled in that
#: key's form (a flag, ``_a_flag``: ``_FLAG_TWINS``); the loss is accepted
#: where, for one added key, every lost value character stays clear under two
#: of the three twins. It extends to a value's own delimiters (7508280284): a
#: lost opening or closing quote (``_a_delimiter``) clear on main under two
#: twins, whose value stays covered and whose text fails in no new replace
#: shape (``_edges_hold``). A closing quote is main's own named limit on a
#: swallowed key (``case-scoped-pii-redaction.md``, #3257); an opening quote's
#: excuse rests on ruling 7508280284 alone.
_TWINS = ("user_token", "api_key", "user_password2")
_FLAG_TWINS = ("token", "api-key", "password")


def _a_runs_tail(spans: list, item: Labelled, index: int) -> bool:
    """Whether one of main's ``spans`` covers ``index`` as the tail of
    another key's run: it starts in an earlier piece, at a value character,
    at a piece in value position (``_in_value_position``), or at the quote
    that opens a value (``_opens_a_value``)."""
    own = item.pieces[index]
    return any(
        span.start <= index < span.end
        and item.pieces[span.start] < own
        and (
            item.labels[span.start] == "v"
            or _in_value_position(item, span.start)
            or _opens_a_value(item, span.start)
        )
        for span in spans
    )


def _piece_start(item: Labelled, index: int) -> int:
    start = index
    while start > 0 and item.pieces[start - 1] == item.pieces[index]:
        start -= 1
    return start


def _in_value_position(item: Labelled, index: int) -> bool:
    """Whether ``index`` starts a piece in value position: the first piece
    after a separator, or after glue ending in ``-p`` (a client's value),
    whatever its label (``Bearer``, ``mysql``, a mark, a key)."""
    if index == 0 or _piece_start(item, index) != index:
        return False
    before = _piece_start(item, index - 1)
    return item.labels[before] == "s" or (
        item.labels[before] == "g" and item.text[before:index].endswith("-p")
    )


def _opens_a_value(item: Labelled, index: int) -> bool:
    """Whether ``index`` is in the quote, escaped or not, that ends a
    separator, with a piece in value position after it."""
    end = index
    while end < len(item.text) and item.pieces[end] == item.pieces[index]:
        end += 1
    return (
        item.labels[index] == "s"
        and end < len(item.text)
        and _in_value_position(item, end)
        and re.fullmatch(r"\\*[\"']", item.text[index:end]) is not None
    )


def _closes_a_value(item: Labelled, index: int) -> bool:
    """Whether ``index`` is in the quote, escaped or not, that starts the
    glue after a value."""
    start = _piece_start(item, index)
    quote = re.match(r"\\*[\"']", item.text[start:])
    return (
        item.labels[index] == "g"
        and start > 0
        and item.labels[start - 1] in "vm"
        and quote is not None
        and index < start + quote.end()
    )


def _its_value(item: Labelled, index: int) -> range:
    """The value a delimiter at ``index`` opens or closes: up to the next
    glue, or back to the glue before."""
    if _opens_a_value(item, index):
        end = index
        while end < len(item.text) and item.labels[end] != "g":
            end += 1
        return range(index, end)
    start = _piece_start(item, index)
    while start > 0 and item.labels[start - 1] != "g":
        start -= 1
    return range(start, index)


def _a_flag(item: Labelled, key: "re.Match[str]") -> bool:
    """Whether the key ``key`` spans is a flag: ``--`` before it and one
    blank as its separator."""
    sep = re.match(r"s+", item.labels[key.end() :])
    return (
        item.text[max(0, key.start() - 2) : key.start()] == "--"
        and sep is not None
        and item.text[key.end() : key.end() + sep.end()] == " "
    )


def _twin_clear(base, old, item: Labelled, values: set) -> list:
    """The twins under which ``base`` leaves every index of ``values`` in
    clear, for the added key (``_ADDED``) that leaves the most clear, each
    twin standing in for that key alone, in its form."""
    runs = list(re.finditer(r"k+|[^k]+", item.labels))
    best: list = []
    for j, key in enumerate(runs):
        if key.group()[0] != "k" or item.text[key.start() : key.end()] not in _ADDED:
            continue
        clear = []
        for twin in _FLAG_TWINS if _a_flag(item, key) else _TWINS:
            pieces, moved, at = [], {}, 0
            for n, run in enumerate(runs):
                piece = item.text[run.start() : run.end()]
                if n == j:
                    piece = twin
                else:
                    moved.update((i, at + i - run.start()) for i in range(*run.span()))
                pieces.append(piece)
                at += len(piece)
            covered = corpus.covered(base.find_redaction_spans("".join(pieces), old))
            if not any(moved[i] in covered for i in values):
                clear.append(twin)
        if len(clear) > len(best):
            best = clear
    return best


def _a_delimiter(item: Labelled, index: int) -> bool:
    return _opens_a_value(item, index) or _closes_a_value(item, index)


def _edges_hold(base, head, old, new, item: Labelled, edges: set) -> bool:
    """Class 5, delimiter (#3276 7508280284): every value character of each value
    a lost delimiter opens or closes stays covered on ``head``, and the text
    fails in no replace shape it does not fail in on ``base``."""
    covered = corpus.covered(head.find_redaction_spans(item.text, new))
    values = {i for e in edges for i in _its_value(item, e) if item.labels[i] == "v"}
    if not values <= covered:
        return False
    was = corpus.failing_shapes(item.text, old, base.redact_spans)
    return set(corpus.failing_shapes(item.text, new, head.redact_spans)) <= set(was)


#: What a value a closed reading leaves in clear is replaced by, to ask
#: whether its place is read (``_its_place_is_read``).
_PLANTED = "S3cretQ9zzX"


def _its_place_is_read(base, old, head, new, item: Labelled, values: set) -> bool:
    """Whether each value holding an index of ``values`` that a closed
    reading left in clear (``corpus.closed_value_loss``) is in a place
    ``head`` reads, or in one ``base`` does not read on its own. With
    ``_PLANTED`` in the value's place, ``head`` covers it in the text (so the
    value itself is what the judge exempts), or ``base`` does not in the
    fragment from the value's own key (or the value, unkeyed) to its end
    (main covered it only as the tail of the run before). A value in a
    client's place (``-p`` glue before it, ``_in_value_position``) is never
    unkeyed."""
    for piece in sorted({item.pieces[i] for i in values}):
        start = item.pieces.index(piece)
        end = start
        while end < len(item.text) and item.pieces[end] == piece:
            end += 1
        text = item.text[:start] + _PLANTED + item.text[end:]
        planted = set(range(start, start + len(_PLANTED)))
        if planted & corpus.covered(head.find_redaction_spans(text, new)):
            continue
        if start and _in_value_position(item, start) and item.labels[start - 1] == "g":
            return False
        key = start
        while key > 0 and item.labels[key - 1] in "vs":
            key -= 1
        while key > 0 and item.labels[key - 1] == "k":
            key -= 1
        if item.labels[key] != "k":
            key = start
        alone = text[key : start + len(_PLANTED)]
        planted = set(range(start - key, len(alone)))
        if planted & corpus.covered(base.find_redaction_spans(alone, old)):
            return False
    return True


def holds_an_added_word(item: Labelled) -> bool:
    return any(
        item.text[run.start() : run.end()] in _ADDED
        for run in re.finditer(r"k+", item.labels)
    )


def compare_words(base, head, texts: List[Labelled], strict: bool = False) -> bool:
    """Print, per set, the counts over ``words`` texts, each text that loses
    a character outside the accepted classes, and each accepted loss by class
    (``_ACCEPTED``, a closed value (``corpus.closed_value_loss``, its values
    by ``_its_place_is_read``), and class 5 with its twins); whether any text
    lost one.
    ``strict`` accepts no class: every lost character fails. Every text holds
    a word part A adds, or the run is refused."""
    if not all(holds_an_added_word(item) for item in texts):
        raise UsageError("a words text holds no word part A adds")
    failed = False
    for name in SETS:
        old, new = _sets(base)[name], _sets(head)[name]
        lost, accepted, delimited = [], [], 0
        for item in texts:
            spans = base.find_redaction_spans(item.text, old)
            read = head.find_redaction_spans(item.text, new)
            gone = corpus.covered(spans) - corpus.covered(read)
            if strict and gone:
                lost.append((item.text, "".join(item.text[i] for i in sorted(gone))))
                continue
            closed = corpus.closed_value_loss(item.text, spans, read)
            values = {i for i in gone if item.labels[i] == "v"}
            if values & closed and _its_place_is_read(
                base, old, head, new, item, values & closed
            ):
                values -= closed
            others = gone - values - closed
            untailed = {
                i
                for i in others
                if item.labels[i] not in _ACCEPTED or not _a_runs_tail(spans, item, i)
            }
            edges = {i for i in untailed if _a_delimiter(item, i)}
            twins = _twin_clear(base, old, item, values) if values else []
            edge_twins = _twin_clear(base, old, item, edges) if edges else []
            if (
                untailed - edges
                or (values and len(twins) < 2)
                or (edges and not _edges_hold(base, head, old, new, item, edges))
                or (edges and len(edge_twins) < 2)
            ):
                chars = "".join(item.text[i] for i in sorted(gone))
                lost.append((item.text, chars))
                continue
            tails = sorted({_ACCEPTED[item.labels[i]] for i in others - edges})
            classes = [", ".join(tails)] if tails else []
            if gone & closed:
                classes.append("a closed value (#3272)")
            if values:
                classes.append(f"class 5: {', '.join(twins)} clear on main")
            if edges:
                delimited += 1
                classes.append(
                    f"class 5, delimiter: {', '.join(edge_twins)} clear on main"
                )
            if gone:
                accepted.append((item.text, "; ".join(classes)))
        print(
            f"  {name}: {len(texts)} texts, {len(lost)} lost outside the classes, "
            f"{len(accepted)} lost only a run's tail ({', '.join(_ACCEPTED.values())}), "
            f"a closed value or class 5, of which {delimited} a delimiter"
        )
        for text, chars in lost:
            print(f"    lost: {text!r} ({chars!r})")
        for text, classes in accepted:
            print(f"    accepted ({classes}): {text!r}")
        failed |= bool(lost)
    return failed


#: The ``words`` gate's seeds when ``--words`` is not given (#3276).
WORD_SEEDS = (12, 13, 21, 22, 1, 2, 3, 4, 5, 6)

#: The grammars a ``words`` worker compares, set before the pool forks.
_PAIR: list = []


def _words_seed(job: Tuple[int, bool]) -> Tuple[str, bool]:
    """One ``words`` seed compared (``compare_words``): its printout and
    whether it failed."""
    seed, strict = job
    chained = words(seed)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        print(
            f"words seed {seed}: {len(chained)} texts "
            f"({'any loss' if strict else 'a loss outside the classes'} fails)"
        )
        failed = compare_words(*_PAIR, chained, strict)
    return out.getvalue(), failed


def diff(
    base_ref: str,
    head_ref: str,
    stored: list,
    seeds: list,
    word_seeds: Tuple[int, ...] = WORD_SEEDS,
    strict: bool = False,
) -> int:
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
                "(an unclassed loss fails)"
            )
            items = [(t, t, None) for t in generated]
            failed |= _compare(base, head, items, quote=True, classed=True)
    _PAIR[:] = [base, head]
    jobs = [(seed, strict) for seed in word_seeds]
    with multiprocessing.get_context("fork").Pool(min(4, len(jobs) or 1)) as pool:
        for out, seed_failed in pool.imap(_words_seed, jobs):
            print(out, end="")
            failed |= seed_failed
    print(
        "FAIL: a value character lost, a text newly failing a replace shape "
        "or a fuzz loss unclassed"
        if failed
        else "ok"
    )
    return 1 if failed else 0


def arguments(argv=None) -> argparse.Namespace:
    """The command line. ``--fuzz`` extends: ``--fuzz 12 --fuzz 13`` runs
    both seeds; not given, seed 12; given bare, no fuzz. ``--words`` the same,
    ``WORD_SEEDS`` when not given."""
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
    diff_parser.add_argument("--words", type=int, nargs="*", action="extend")
    diff_parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "diff" and args.fuzz is None:
        args.fuzz = [12]
    if args.command == "diff" and args.words is None:
        args.words = list(WORD_SEEDS)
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
    return diff(args.base, args.head, args.stored, args.fuzz, args.words, args.strict)


if __name__ == "__main__":
    sys.exit(main())
