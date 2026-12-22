"""Property checks over an engine (plan 7 §2.3 and §5.4), in all six styles.

    python -m tests.eval.redaction_acceptance.properties --engine main \\
        [--tiers issue,review,corpus,blind] [--local DIR] [--only NAME,...]
        [--excuse cap_stable]  (main has no whole-call cap)

Each property returns its failures as ``(property, case, style, detail)``;
none is excused. The properties:

- ``idempotent``: a second pass over the first pass's output changes nothing;
- ``atom_never_key``: a written mark in a key position names nothing, whatever
  type word it carries, so the value after it is left as it was;
- ``atoms_in_readers``: a written mark inside or beside a value is never read
  as part of a credential by any reader, shapes included;
- ``ownership_redacted_neighbour`` / ``ownership_breaking_neighbour``: the
  decision about every original byte is the same after a line holding a
  written mark, or a secret whose value breaks its region's parse, is inserted
  next to it;
- ``mark_like_whole_only``: mark-like text (``***``, ``xxxx``, ``WITHHELD``,
  ``[FILTERED]``) exempts a value only when it is the whole value;
- ``no_delimiter_in_parsed_span``: in text that parses as JSON or YAML, no span
  covers a structural character or the quotes enclosing a scalar;
- ``comment_in_parsed_block``: a credential in a ``#`` comment inside a parsed
  YAML block is read;
- ``shape_spans``: each token shape is covered exactly, alone, keyed and in a
  URL, and the runbook gate's prefix rule names its prefix;
- ``glued_neighbours``: two shape exemplars glued together, with or without
  a separator, are redacted idempotently in all six styles.
- ``cap_stable``: an engine that takes a cap (``find_secrets(text, cap=N)``)
  writes the same fail-closed spans on its own output, at caps of 64 and
  1024 steps and of a quarter, half and three quarters of the text's own.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Callable, Iterable

import yaml

from tests.eval.redaction_acceptance import rowset
from tests.eval.redaction_acceptance.engines import Engine, load
from tests.eval.redaction_acceptance.styles import STYLES

Failure = tuple[str, str, str, str]
#: Mark types a written mark can carry: every consumer type word.
MARK_TYPES = (
    "PASSWORD",
    "GITHUB_TOKEN",
    "API_KEY",
    "SECRET",
    "TOKEN",
    "AWS_ACCESS_KEY",
)


def _covered(spans: Iterable[tuple[int, int, str]]) -> set[int]:
    out: set[int] = set()
    for a, b, _ in spans:
        out.update(range(a, b))
    return out


# ------------------------------------------------------------------ idempotency
def idempotent(engine: Engine, cases: list[tuple[str, str]]) -> list[Failure]:
    fails = []
    for cid, text in cases:
        for name, mark in STYLES.items():
            once = engine.redact(text, mark)
            twice = engine.redact(once, mark)
            if once != twice:
                fails.append(
                    ("idempotent", cid, name, f"{once[:80]!r} -> {twice[:80]!r}")
                )
    return fails


# ------------------------------------------------------------------ atoms
_KEY_FORMS = (
    '{{"{m}": "deploy-key-name"}}',
    "{m}: deploy-key-name",
    "{m}=deploy-key-name",
    "- name: {m}\n  value: deploy-key-name",
)


def atom_never_key(engine: Engine) -> list[Failure]:
    fails = []
    for name, mark in STYLES.items():
        for kind in MARK_TYPES:
            m = mark(kind, "x9-secret-value")
            for form in _KEY_FORMS:
                text = form.format(m=m)
                at = text.index("deploy-key-name")
                hit = _covered(engine.credential_spans(text)) & set(range(at, at + 15))
                if hit:
                    fails.append(
                        ("atom_never_key", form.split(":")[0][:12], name, text[:80])
                    )
    return fails


_ATOM_NEIGHBOURS = (
    "user {m}:{m}@db.example.com",  # URL userinfo of two marks (#3270's class)
    "https://{m}:{m}@db.example.com/app",
    "Authorization: Bearer {m}",
    "mysql -u {m} -p{m} orders",
    "password: {m} {m}",
    '{{"token": "{m}", "user": "bob"}}',
)


def atoms_in_readers(engine: Engine) -> list[Failure]:
    fails = []
    for name, mark in STYLES.items():
        for kind in MARK_TYPES:
            m = mark(kind, "x9-secret-value")
            for form in _ATOM_NEIGHBOURS:
                text = form.format(m=m)
                spans = engine.credential_spans(text)
                if spans:
                    a, b, _ = spans[0]
                    fails.append(
                        (
                            "atoms_in_readers",
                            form[:20],
                            name,
                            f"{text[a:b]!r} in {text[:60]!r}",
                        )
                    )
    return fails


# ------------------------------------------------------------------ ownership invariance
_BREAKERS = tuple(f"{c}Brk9xQ" for c in "@%&*!|>{[\"'`") + ("Brk: 9xQ",)
#: The breakers that open a quote they never close: a raw one turns every
#: line after it into the string's text, which no bounded second parse
#: undoes (B4's named limit N3).
QUOTE_BREAKERS = tuple(b for b in _BREAKERS if b[0] in "\"'`")
OTHER_BREAKERS = tuple(b for b in _BREAKERS if b not in QUOTE_BREAKERS)


_OPENS_NEXT = (":", "\\", "|", ">", "|-", ">-", "|+", ">+", ",", "[", "{", "(")


def _insertions(text: str) -> list[int]:
    """Where a neighbour line goes: before the first line, at the end, and
    before one middle line that starts a new top-level construct (outermost
    indentation, the line before it opening nothing), so the insertion never
    splits a key from its next-line value or a continued line."""
    lines = text.split("\n")
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line) + 1
    body = [ln for ln in lines if ln.strip()]
    base = min((len(ln) - len(ln.lstrip(" ")) for ln in body), default=0)
    safe = [
        starts[i]
        for i in range(1, len(lines))
        if lines[i].strip()
        and not lines[i].startswith("\t")
        and len(lines[i]) - len(lines[i].lstrip(" ")) == base
        and not lines[i].lstrip().startswith(("-", "}", "]", ")"))
        and not lines[i - 1].rstrip().endswith(_OPENS_NEXT)
    ]
    picks = {0, len(text)}
    if safe:
        picks.add(safe[len(safe) // 2])
    return sorted(picks)


def _indent_at(text: str, at: int) -> str:
    """The indentation of the line a neighbour goes before; at the end, the
    text's outermost indentation (so it never joins a block scalar)."""
    if at < len(text):
        line = text[at:].split("\n", 1)[0]
        return line[: len(line) - len(line.lstrip(" "))]
    body = [ln for ln in text.split("\n") if ln.strip()]
    return " " * min((len(ln) - len(ln.lstrip(" ")) for ln in body), default=0)


def _ownership(
    engine: Engine, cases, pairs: Callable[[str], list[tuple[str, str]]], prop: str
) -> list[Failure]:
    """For each neighbour line and its first-pass form (the value replaced by
    a written mark, in each style), the decision about every byte outside the
    neighbour is the same in both texts (plan 7 §2.3, rule 3)."""
    fails = []
    for cid, text in cases:
        if "\n" not in text.strip():
            continue
        for at in _insertions(text):
            indent = _indent_at(text, at)
            for raw, redacted in pairs(indent):
                spans = []
                for line in (raw, redacted):
                    ins = (
                        line + "\n"
                        if at < len(text) or text.endswith("\n")
                        else "\n" + line
                    )
                    new = text[:at] + ins + text[at:]
                    cov = _covered(engine.credential_spans(new))
                    shift = len(ins)
                    spans.append(
                        {
                            k - shift if k >= at + shift else k
                            for k in cov
                            if not (at <= k < at + shift)
                        }
                    )
                diff = sorted(
                    _unexcused(text, spans[0] ^ spans[1], spans[0] & spans[1])
                )
                if diff:
                    k = diff[0]
                    which = "only raw" if k in spans[0] else "only redacted"
                    fails.append(
                        (
                            prop,
                            cid,
                            redacted.strip()[:24],
                            f"{which} covers {text[max(0, k - 10):k + 10]!r}",
                        )
                    )
                    break
    return fails


def _unexcused(text: str, diff: set[int], both: set[int]) -> set[int]:
    """The bytes two owners decide differently, less a value's trailing run
    of `,` and `;`, wholly in ``diff``, after a byte ``both`` owners cover: a
    parsed block mapping's value holds it, the line reader's does not (plan
    rule 3; both are right)."""
    out = set()
    for k in diff:
        if text[k] in ",;":
            a = b = k
            while a > 0 and text[a - 1] in ",;":
                a -= 1
            while b < len(text) and text[b] in ",;":
                b += 1
            if (
                a > 0
                and a - 1 in both
                and (b == len(text) or text[b] in " \t\r\n")
                and all(x in diff for x in range(a, b))
            ):
                continue
        out.add(k)
    return out


_NEIGHBOUR_BODY = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
_NEIGHBOUR_TOKEN = "gh" + "p_" + _NEIGHBOUR_BODY


def ownership_redacted_neighbour(engine: Engine, cases) -> list[Failure]:
    def pairs(indent: str) -> list[tuple[str, str]]:
        raw = f"{indent}note: {_NEIGHBOUR_TOKEN} (old)"
        return [
            (raw, f"{indent}note: {mark('GITHUB_TOKEN', _NEIGHBOUR_TOKEN)} (old)")
            for mark in STYLES.values()
        ]

    return _ownership(engine, cases, pairs, "ownership_redacted_neighbour")


def ownership_breaking_neighbour(
    engine: Engine, cases, breakers: tuple[str, ...] = _BREAKERS
) -> list[Failure]:
    def pairs(indent: str) -> list[tuple[str, str]]:
        return [
            (f"{indent}password: {b}", f"{indent}password: {mark('PASSWORD', b)}")
            for b in breakers
            for mark in STYLES.values()
        ]

    return _ownership(engine, cases, pairs, "ownership_breaking_neighbour")


# ------------------------------------------------------------------ mark-like text
_MARK_LIKE = ("***", "xxxx", "WITHHELD", "[FILTERED]", "********")


def mark_like_whole_only(engine: Engine) -> list[Failure]:
    fails = []
    for like in _MARK_LIKE:
        for key in ("password", "token", "api_key"):
            whole = f"{key}: {like}"
            if engine.credential_spans(whole):
                fails.append(
                    (
                        "mark_like_whole_only",
                        whole,
                        "-",
                        "a whole mark-like value was covered",
                    )
                )
            glued = f"{key}: {like}Hunter2x9"
            at = glued.index("Hunter2x9")
            if not set(range(at, at + 9)) <= _covered(engine.credential_spans(glued)):
                fails.append(
                    (
                        "mark_like_whole_only",
                        glued,
                        "-",
                        "the text after mark-like text was not covered",
                    )
                )
    return fails


# ------------------------------------------------------------------ delimiters
def _json_structure(text: str) -> set[int] | None:
    try:
        json.loads(text)
    except ValueError:
        return None
    out: set[int] = set()
    in_str = esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
                out.add(i)
        elif ch == '"':
            in_str = True
            out.add(i)
        elif ch in "{}[],:":
            out.add(i)
    return out


def _yaml_structure(text: str) -> tuple[set[int], dict[int, int]] | None:
    """The structural characters of ``text``, and the closing quote of each
    quoted scalar after a tag or anchor, by where the property starts: part
    of a value only with the property, which may be a password's first word
    (A5)."""
    from faultmaven.utils.yaml_scan import refuse_unbounded_yaml

    try:
        refuse_unbounded_yaml(text, 32)  # the product's guard: aliases, depth
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    if node is None or isinstance(node, yaml.ScalarNode):
        return None
    inside: set[int] = set()
    after_property: dict[int, int] = {}
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, yaml.ScalarNode):
            a, b = n.start_mark.index, n.end_mark.index
            if n.style in ("'", '"'):
                if text[a] in "&!":
                    after_property[b - 1] = a
                else:
                    a, b = a + 1, b - 1
            inside.update(range(a, b))
        elif isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                if isinstance(k, yaml.ScalarNode) and k.style is None:
                    key = text[k.start_mark.index : k.end_mark.index]
                    if any(key.count(q) % 2 for q in "\"'"):
                        return None  # a string opens in it: no YAML key
                stack += [k, v]
        else:
            stack += list(n.value)
    # A comment is text, not structure: a credential in it may be covered
    # (comment_in_parsed_block); only its `#` is a delimiter.
    comment: set[int] = set()
    for m in re.finditer(r"(?m)(?:^|(?<=[ \t]))#[^\n]*", text):
        if m.start() not in inside:
            comment.update(range(m.start() + 1, m.end()))
    structure = {
        i
        for i, ch in enumerate(text)
        if not ch.isspace() and i not in inside and i not in comment
    }
    return structure, after_property


def no_delimiter_in_parsed_span(engine: Engine, cases) -> list[Failure]:
    fails = []
    for cid, text in cases:
        if len(text) > 200_000:
            continue
        structure, after_property = _json_structure(text), {}
        if structure is None and len(text) <= 50_000:
            structure, after_property = _yaml_structure(text) or (None, {})
        if not structure:
            continue
        covered = _covered(engine.credential_spans(text))
        structure |= {q for q, a in after_property.items() if a not in covered}
        hit = sorted(covered & structure)
        if hit:
            k = hit[0]
            fails.append(
                (
                    "no_delimiter_in_parsed_span",
                    cid,
                    "-",
                    f"covers {text[k]!r} in {text[max(0, k - 12):k + 12]!r}",
                )
            )
    return fails


# ------------------------------------------------------------------ comments
_COMMENTED = (
    "db:\n  host: db1\n  # password: Hunter2x9Q\n  user: app\n",
    "env:\n  - name: LOG_LEVEL  # token: Hunter2x9Q\n    value: info\n",
    "services:\n  api:\n    environment:\n      # API_KEY=Hunter2x9Q\n      - LOG_LEVEL=info\n",
)


def comment_in_parsed_block(engine: Engine) -> list[Failure]:
    fails = []
    for text in _COMMENTED:
        at = text.index("Hunter2x9Q")
        if not set(range(at, at + 10)) <= _covered(engine.credential_spans(text)):
            fails.append(
                ("comment_in_parsed_block", text.split("\n")[0], "-", repr(text[:60]))
            )
    return fails


# ------------------------------------------------------------------ shapes
def _token(
    prefix: str,
    n: int,
    alphabet: str = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0",  # pragma: allowlist secret
) -> str:
    return prefix + (alphabet * 4)[:n]


#: (name, token, secret portion): synthetic, built here so no file holds a
#: literal token a scanner reads as live.
SHAPES = (
    ("github classic", _token("gh" + "p_", 36), None),
    ("github oauth", _token("gh" + "o_", 36), None),
    ("github fine-grained", _token("github" + "_pat_11", 71), None),
    ("gitlab", _token("gl" + "pat-", 20), None),
    ("slack bot", "xo" + "xb-123456789012-1234567890123-" + _token("", 24), None),
    ("stripe live", _token("sk" + "_live_", 24), None),
    ("aws key id", "AK" + "IA" + "Q7RXZ2M4N6P8T3VW", None),
    ("google api", _token("AI" + "za", 35), None),
    ("openai project", _token("sk" + "-proj-", 48), None),
    ("anthropic", _token("sk" + "-ant-api03-", 40), None),
    ("hugging face", _token("h" + "f_", 34), None),
    (
        "jwt",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",  # pragma: allowlist secret
        None,
    ),
)
_SHAPE_CONTEXTS = (
    "{t}",
    "token: {t}",
    "curl -H 'Authorization: Bearer {t}' https://api.example.com",
    "see {t} here",
)


def shape_spans(engine: Engine) -> list[Failure]:
    """The shape table and the spans agree: a token the runbook gate's prefix
    rule names is covered whole in every context, and a token covered in
    every context is one the prefix rule names (JWTs aside: the gate reads
    them by their own rule). A shape neither knows is no disagreement."""
    from faultmaven.infrastructure.security import secret_patterns

    prefix_re = engine.token_prefix_re or secret_patterns.TOKEN_PREFIX_RE
    parts = (
        engine.shape_parts
        if engine.shape_parts is not None
        else secret_patterns.SHAPE_PARTS
    )
    fails = []
    for name, token, portion in SHAPES:
        for ctx in _SHAPE_CONTEXTS:
            text = ctx.format(t=token)
            for a, b, kind in engine.credential_spans(text):
                if kind in parts and not parts[kind].fullmatch(text[a:b]):
                    fails.append(
                        (
                            "shape_spans",
                            name,
                            ctx[:16],
                            f"a {kind} span is not read by its parts",
                        )
                    )
        want = portion or token
        missed = []
        for ctx in _SHAPE_CONTEXTS:
            text = ctx.format(t=token)
            at = text.index(token) + token.index(want)
            if not set(range(at, at + len(want))) <= _covered(
                engine.credential_spans(text)
            ):
                missed.append(ctx[:16])
        gate = name == "jwt" or bool(prefix_re.match(token))
        if gate and missed:
            fails.append(
                (
                    "shape_spans",
                    name,
                    ",".join(missed),
                    "the gate names it; the spans miss it",
                )
            )
        elif not gate and len(missed) < len(_SHAPE_CONTEXTS):
            fails.append(
                (
                    "shape_spans",
                    name,
                    "-",
                    "the spans read it; the gate's prefix rule does not",
                )
            )
    return fails


# ------------------------------------------------------------------ glued
#: Shape exemplars beyond ``SHAPES`` for the glued-neighbour property:
#: network identifiers, URLs, a key block and the vendor shapes with no
#: prefix rule.
_GLUED_EXTRA = (
    "10.1.2.3",
    "00:1A:2B:3C:4D:5E",
    "https://u:" + "Pw9x@db.example.com",
    "postgres://app:" + "pw@db",
    "-----BEGIN "
    + "PRIVATE KEY-----\nMIIEowIBAAKCAQEAx1\n-----END "
    + "PRIVATE KEY-----",
    "5123456789:AA" + _token("", 33),  # pragma: allowlist secret
    "7bc4612476c0efecf6c2f708dfc3832c" + "-us12",  # pragma: allowlist secret
    "Bearer " + "abc123def456",  # pragma: allowlist secret
)
#: What may sit between two glued neighbours.
_GLUE = ("", "_", "-", ".", ":", "/", "=", "\n", "%3D")


def glued_neighbours(engine: Engine) -> list[Failure]:
    """Two shape exemplars side by side, with or without a separator, are
    redacted idempotently in every style: a shape's boundary sees a mark's
    edge on the second pass, so the first must read as if it already did."""
    tokens = [t for _n, t, _p in SHAPES] + list(_GLUED_EXTRA)
    fails = []
    for i, a in enumerate(tokens):
        for j, b in enumerate(tokens):
            for glue in _GLUE:
                text = a + glue + b
                for name, mark in STYLES.items():
                    once = engine.redact(text, mark)
                    if engine.redact(once, mark) != once:
                        fails.append(("glued_neighbours", f"{i}+{j}", name, repr(glue)))
    return fails


# ------------------------------------------------------------------ cap
def cap_stable(engine: Engine, cases) -> list[Failure]:
    find = engine.find_capped
    if find is None:
        return [
            ("cap_stable", "-", "-", f"engine {engine.name} takes no cap: not checked")
        ]
    from tests.eval.redaction_acceptance.styles import apply

    fails = []
    for cid, text in cases:
        caps = [64, 1024]
        if engine.steps is not None:
            # A cut inside every multi-record text, whatever the step unit.
            whole = engine.steps(text)
            # Pass 1's own steps too: a pass 2 charged more than pass 1
            # (rule 5) withholds there and nowhere below it.
            caps += [whole // 4, whole // 2, 3 * whole // 4, whole]
        for cap in caps:
            for name, mark in STYLES.items():
                once = apply(text, find(text, cap), mark)
                twice = apply(once, find(once, cap), mark)
                if once != twice:
                    fails.append(("cap_stable", cid, name, f"cap {cap}"))
    return fails


# ------------------------------------------------------------------ gate
def committed_row_failures(engine: Engine, prop: str) -> list[Failure]:
    """``prop`` over every committed row (rule 3a's rows included since B4
    built it)."""
    from tests.eval.redaction_acceptance import rowset

    cases = [(r.id, r.text) for r in rowset.load() if r.text]
    return run(engine, cases, {prop})


# ------------------------------------------------------------------ runner
def run(
    engine: Engine, cases: list[tuple[str, str]], only: set[str] | None = None
) -> list[Failure]:
    props: dict[str, Callable[[], list[Failure]]] = {
        "idempotent": lambda: idempotent(engine, cases),
        "atom_never_key": lambda: atom_never_key(engine),
        "atoms_in_readers": lambda: atoms_in_readers(engine),
        "ownership_redacted_neighbour": lambda: ownership_redacted_neighbour(
            engine, cases
        ),
        "ownership_breaking_neighbour": lambda: ownership_breaking_neighbour(
            engine, cases
        ),
        "mark_like_whole_only": lambda: mark_like_whole_only(engine),
        "no_delimiter_in_parsed_span": lambda: no_delimiter_in_parsed_span(
            engine, cases
        ),
        "comment_in_parsed_block": lambda: comment_in_parsed_block(engine),
        "shape_spans": lambda: shape_spans(engine),
        "glued_neighbours": lambda: glued_neighbours(engine),
        "cap_stable": lambda: cap_stable(engine, cases),
    }
    unknown = sorted((only or set()) - set(props))
    if unknown:
        raise ValueError(f"no such property: {', '.join(unknown)}")
    out: list[Failure] = []
    for name, fn in props.items():
        if only is None or name in only:
            out.extend(fn())
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="main")
    ap.add_argument("--tiers", default=",".join(rowset.COMMITTED_TIERS))
    ap.add_argument("--local", type=pathlib.Path)
    ap.add_argument("--only")
    ap.add_argument(
        "--excuse",
        default="",
        help="properties whose 'not checked' does not fail the run "
        "(main has no whole-call cap: --excuse cap_stable)",
    )
    ap.add_argument("--out", type=pathlib.Path)
    args = ap.parse_args(argv)
    loaded = rowset.load(args.tiers.split(","), args.local)
    missing = rowset.incomplete(loaded, args.tiers.split(","))
    rows = [r for r in loaded if r.text]
    if missing or not rows:
        print(json.dumps(dict(incomplete=missing or ["no cases"]), indent=1))
        return 1
    cases = [(r.id, r.text) for r in rows]
    failures = run(
        load(args.engine), cases, set(args.only.split(",")) if args.only else None
    )
    excused = set(filter(None, args.excuse.split(",")))
    notes = [f for f in failures if "not checked" in f[3] and f[0] in excused]
    failures = [f for f in failures if f not in notes]
    counts: dict[str, int] = {}
    for f in failures:
        counts[f[0]] = counts.get(f[0], 0) + 1
    if args.out:
        args.out.write_text("".join(json.dumps(f) + "\n" for f in failures))
    json.dump(
        dict(
            cases=len(cases),
            failures=counts,
            not_checked=[f"{n[0]}: {n[3]}" for n in notes],
        ),
        sys.stdout,
        indent=1,
    )
    print()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
