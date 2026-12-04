"""The secret grammar's acceptance bar, for a grammar lane (#3268). Not run in
CI: the tests read only the baseline this writes. From the repository root,
after ``git fetch origin``:

    python -m tests.eval.secret_grammar.grammar_bar capture [--ref worktree] \\
        [--accept-loss CRC=REASON ...]
    python -m tests.eval.secret_grammar.grammar_bar diff --base origin/main \\
        [--head worktree] [--stored DIR ...] [--fuzz SEED ...]

``capture`` reads the corpus (``grammar_corpus.corpus_texts``) with
``--ref``'s grammar: for each pattern set and text, the spans it finds and
whether it is idempotent there. It compares that reading with the baseline
committed on ``origin/main``, never the file on disk, and refuses any text
that loses a character the base covered: it exits 1 and writes nothing. On a
marked row a loss of edge delimiters only is accepted (``excusable``); any
other loss is accepted only when ``--accept-loss`` names its CRC with a
reason. ``grammar_baseline.json`` then records the reading, ``base`` (the
``origin/main`` commit compared against) and ``accepted_losses``, this
capture's only: rewritten each time, never accumulated.

``diff`` compares ``--head``'s grammar (a ref, or the working tree) with
``--base``'s on the corpus, on every file under each ``--stored`` directory
(read only), and on the round-134 critique's fuzz generator per seed: it
prints the counts, and every text that loses a character or turns
non-idempotent. On the corpus it excuses what ``capture`` excuses. It exits
1 on a value loss or a new idempotency failure in the corpus or stored text;
fuzz findings are printed for the PR to list.

Stored and generated text has no ground truth: a real secret can end in
``)`` or ``.``. So a loss there made only of edge delimiters is counted
apart and does not fail the run, and every one printed for stored text is
listed in the PR body for a person to read. On the corpus only a marked
row's edge delimiters are excused; an unmarked text's loss fails.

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
from tests.unit.infrastructure.security.test_swallowed_keys_3229 import (  # noqa: E402
    _swallowing,
)

GRAMMAR = "faultmaven/infrastructure/security/secret_patterns.py"
BASELINE = REPO / "tests/unit/infrastructure/security/grammar_baseline.json"
SETS = ("secret", "sanitizer")


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True
    ).stdout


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


def _dump(data: dict) -> str:
    """JSON with each text's spans on one line."""
    flat = re.compile(r"\[(?:[^\[\]{}]|\[[^\[\]{}]*\])*\]")
    text = json.dumps(data, indent=1, sort_keys=True)
    return flat.sub(lambda m: json.dumps(json.loads(m.group())), text) + "\n"


def reading(module: types.ModuleType, texts: list) -> dict:
    """``module``'s spans of each text, per set, and the texts it is not
    idempotent on."""
    data: dict = {"spans": {}, "not_idempotent": {}}
    for name, patterns in _sets(module).items():
        spans = data["spans"][name] = {}
        failing = data["not_idempotent"][name] = []
        for text in texts:
            found = module.find_redaction_spans(text, patterns)
            spans[corpus.crc(text)] = [[s.start, s.end] for s in found]
            if not corpus.idempotent(text, patterns, module.redact_spans):
                failing.append(corpus.crc(text))
        failing.sort()
    return data


class _Span:
    def __init__(self, start: int, end: int) -> None:
        self.start, self.end = start, end


def gate(base: dict, new: dict, accept: dict) -> tuple:
    """(accepted losses, refused texts) of ``new`` against ``base``, by CRC:
    each text that loses a character ``base`` covered, in either set. On a
    marked row a loss of edge delimiters only is accepted as "edge
    delimiters"; any other loss is accepted only when ``accept`` names it."""
    texts = {corpus.crc(t): t for t in corpus.corpus_texts()}
    marks = {corpus.crc(r.text): r.secrets for r in corpus.ROWS}
    accepted, refused = {}, []
    for key in sorted(set(texts) & set(new["spans"]["secret"])):
        lost = False
        for name in SETS:
            old = [_Span(a, b) for a, b in base["spans"].get(name, {}).get(key, [])]
            now = [_Span(a, b) for a, b in new["spans"][name][key]]
            gone = corpus.covered(old) - corpus.covered(now)
            if gone - corpus.excusable(texts[key], old, marks.get(key, ())):
                lost = True
            elif gone:
                accepted.setdefault(key, "edge delimiters")
        if lost and key in accept:
            accepted[key] = accept[key]
        elif lost:
            refused.append(key)
    return accepted, refused


def settle(path: pathlib.Path, base: dict, new: dict, accept: dict, name: str):
    """Write ``new`` to ``path`` with its accepted losses and ``name`` as its
    base; write nothing and return the refused texts if any loss is not
    accepted."""
    accepted, refused = gate(base, new, accept)
    if refused:
        return refused
    path.write_text(_dump({"base": name, "accepted_losses": accepted, **new}))
    return []


def _base() -> tuple:
    """``origin/main``'s committed baseline and its name. Until the baseline
    is on ``origin/main``, its grammar's reading of the corpus."""
    name = _git("rev-parse", "--verify", "origin/main^{commit}").strip()
    name += " " + _git("log", "-1", "--format=%s", name).strip()
    path = BASELINE.relative_to(REPO).as_posix()
    shown = subprocess.run(
        ["git", "-C", str(REPO), "show", f"origin/main:{path}"],
        capture_output=True,
        text=True,
    )
    if shown.returncode == 0:
        return json.loads(shown.stdout), name
    print(f"no {path} on origin/main: comparing with its grammar's reading")
    return reading(load("origin/main"), corpus.corpus_texts()), name


def capture(ref: str, accept: dict) -> int:
    texts = corpus.corpus_texts()
    by_crc = {corpus.crc(t): t for t in texts}
    assert len(by_crc) == len(texts), "a CRC collides"
    base, name = _base()
    module = load(ref)
    refused = settle(BASELINE, base, reading(module, texts), accept, name)
    for key in refused:
        print(f"refused: {key} loses a character the base covered: {by_crc[key]!r}")
    if refused:
        print("nothing written: name each accepted loss with --accept-loss CRC=REASON")
        return 1
    print(f"captured {len(texts)} texts at {module.ref} against {name}")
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


def fuzz(seed: int, n: int = 3000) -> list:
    """Each text raw and JSON-escaped once and twice (#3257's 16,575 at 12)."""
    base = _critic(seed, n) + _swallowing(seed, n // 4) + _escaped(seed, n // 8)
    return [v for t in base + _corpus(seed) for v in (t, _esc(t, 1), _esc(t, 2))]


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
    """Print the counts over ``items`` (label, text, secrets) and each text
    lost or newly non-idempotent; whether any value character was lost or
    any text turned non-idempotent. ``secrets`` None: stored or generated
    text, with no ground truth, whose edge-delimiter-only losses are counted
    apart for a person to read; else a corpus text, excused as the capture
    gate excuses it (``grammar_corpus.excusable``, marked rows only)."""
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
            if not corpus.idempotent(text, new, head.redact_spans):
                if corpus.idempotent(text, old, base.redact_spans):
                    idem.append(label)
        print(
            f"  {name}: {len(items)} texts, {same} same, {added} added, "
            f"{len(lost)} lost, {len(delimiters)} lost edge delimiters only, "
            f"{len(idem)} newly not idempotent"
        )
        for kind, labels in (("lost", lost), ("delimiters", delimiters)):
            for label in labels:
                print(f"    {kind}: {label!r}" if quote else f"    {kind}: {label}")
        for label in idem:
            print(
                f"    idempotency: {label!r}" if quote else f"    idempotency: {label}"
            )
        failed |= bool(lost or idem)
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
        generated = fuzz(seed)
        print(f"fuzz seed {seed}: {len(generated)} texts (printed, never failing)")
        _compare(base, head, [(t, t, None) for t in generated], quote=True)
    print(
        "FAIL: a value character lost or a new idempotency failure" if failed else "ok"
    )
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("capture", help="write the baseline")
    capture_parser.add_argument("--ref", default="worktree")
    capture_parser.add_argument(
        "--accept-loss", action="append", default=[], metavar="CRC=REASON"
    )
    diff_parser = commands.add_parser("diff", help="compare two grammars")
    diff_parser.add_argument("--base", required=True)
    diff_parser.add_argument("--head", default="worktree")
    diff_parser.add_argument("--stored", action="append", default=[])
    diff_parser.add_argument("--fuzz", type=int, nargs="*", default=[12])
    args = parser.parse_args()
    if args.command == "capture":
        accept = dict(item.split("=", 1) for item in args.accept_loss)
        return capture(args.ref, accept)
    return diff(args.base, args.head, args.stored, args.fuzz)


if __name__ == "__main__":
    sys.exit(main())
