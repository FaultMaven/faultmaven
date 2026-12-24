"""Adversarial bounds: every hostile shape grows linearly (plan 7 §3 BD, §5.5).

    python -m tests.eval.redaction_acceptance.bounds --engine main [--only SUBSTR]

The shapes are main's own (every ``_HOSTILE`` table its redactor tests keep,
146 + 30 shapes from review) plus the ones plan 7 names for the new readers:
an alias bomb, XML blank runs, trim runs, lexer runs, an unclosed JSON scan,
a per-line lead, nesting past 16k levels, long command lines and a long
unparsed line of ``key=`` pairs.

Growth is read serially in 4x steps. An engine that exposes ``steps(text)``
(its whole-call cap's counter) is judged on that count, which is exact: the
count at 4x must be under 4x * 1.5 the count at 1x, at every step, as well as
on time. Every engine is judged on time by ``tests.wallclock.growth.measure_growth``, the
helper main's own linear-cost tests use, at its calibrated defaults (8x steps).
"""

from __future__ import annotations

import argparse
import importlib
import json
import random
import statistics
import sys
import time
from typing import Callable

from tests.eval.redaction_acceptance.engines import Engine, load

Shape = tuple[Callable[[int], str], int]

#: Main's hostile tables, by module: each maps a name to ``(fn, small, esc)``
#: or to ``fn`` alone (small 64).
_MAIN_TABLES = (
    "tests.unit.infrastructure.security.test_secret_patterns_1980",
    "tests.unit.infrastructure.security.test_provider_token_shapes_3174",
    "tests.unit.infrastructure.security.test_url_reading_3303",
    "tests.unit.infrastructure.security.test_escaped_url_separator_3291",
)


def _nest(n: int) -> str:
    return '{"a":' * n + '"password=x"' + "}" * n


#: Plan 7's own shapes for the readers it adds (§3: ST, LN, AV, BD).
PLAN7: dict[str, Shape] = {
    "yaml-alias-bomb": (
        lambda n: "a: &a [x, x]\n"
        + "".join(
            f"b{i}: &b{i} [*{'a' if i == 0 else f'b{i - 1}'}, *{'a' if i == 0 else f'b{i - 1}'}]\n"
            for i in range(n)
        )
        + "password: x\n",
        4,
    ),
    "yaml-anchor-run": (
        lambda n: "".join(f"k{i}: &a{i} v\n" for i in range(n)) + "password: x\n",
        64,
    ),
    "xml-blank-run": (
        lambda n: "<config><password>" + " " * n + "x</password></config>",
        512,
    ),
    "xml-attr-run": (lambda n: "<user " + 'a="1" ' * n + 'password="x"/>', 64),
    "xml-unclosed-tags": (lambda n: "<a>" * n + "password=x", 64),
    "trim-trailing-blanks": (lambda n: "password: x" + " " * n + "\n", 512),
    "trim-leading-blanks": (lambda n: " " * n + "password: x\n", 512),
    # Found by ``composed`` (seeds 6160, 6296, 19702, 25788, 17584,
    # 29649, 28850, 13386, 5396 and 5345) at the weights before theirs.
    "joined-lines-of-keys": (lambda n: "secret: \\\n<add password=-->" * n, 64),
    "pairs-after-where": (lambda n: "WHERE " + "value=v " * n, 1_000),
    "quotes-closed-in-values": (
        lambda n: 'value="x"/>value={"name":"DB_PASSWORD","value":"v"},'
        "name=token !w2 WHERE &token=$t$ " * n,
        16,
    ),
    "values-in-one-word": (
        lambda n: '$t$\t\\"' + "````````password=!t )" * n,
        16,
    ),
    "escapes-in-a-word": (lambda n: "key" + "\\n" * n, 1_000),
    "words-parted-by-angles": (
        lambda n: "FROM {a:b},?password=" + "-->" * n + "{$t$ #<add password=;",
        1_000,
    ),
    "marks-parted-by-angles": (
        lambda n: "{<add password=" + "]]>'x'[REDACTED]Bearer value=" * n,
        100,
    ),
    "closers-before-a-pair": (
        lambda n: "{a:b}," + "]" * n + 'password=password: [\'{"a": "b"}\'',
        4_000,
    ),
    "blank-lines-alone": (lambda n: "<value>$$" + "\n" * n, 8_000),
    "keys-over-flow-lists": (lambda n: "  secret:\n{a:b},<redacted>" * n, 400),
    "trim-blank-lines": (lambda n: "password:\n" + "\n" * n + "  x\n", 512),
    "lexer-quote-run": (lambda n: "mysql -p" + "'" * n + "x", 512),
    "lexer-backslash-run": (lambda n: "mysql -p" + "\\" * n + "x", 512),
    "lexer-dollar-paren": (lambda n: "export PASSWORD=" + "$(" * n + "x", 512),
    "lexer-heredoc-run": (lambda n: "cat <<EOF\n" + "password=x\n" * n + "EOF\n", 32),
    "json-unclosed-string": (lambda n: '{"password": "' + "a" * n, 512),
    "json-unclosed-objects": (lambda n: '{"a": ' * n + '"x"', 64),
    "json-many-short-docs": (lambda n: '{"password": "x"}\n' * n, 32),
    "json-escape-run": (lambda n: '{"password": "' + "\\u0041" * n + '"}', 128),
    "json-nesting-past-16k": (_nest, 4096),
    "line-lead-run": (
        lambda n: ("2026-12-20T10:00:00Z INFO " * n) + "password=x\n",
        64,
    ),
    "line-many-keys": (lambda n: "password=a " * n + "\n", 64),
    "line-key-sep-run": (lambda n: "password" + "=" * n + "x\n", 512),
    "line-hash-run": (lambda n: "password=x" + " #" * n + "\n", 256),
    "argv-long-command": (lambda n: "mysql " + "--host=db " * n + "-px\n", 64),
    "argv-client-run": (lambda n: "mysql " * n + "-px\n", 64),
    "argv-pipe-run": (lambda n: "echo x | " * n + "mysql -px\n", 64),
    "toml-many-sections": (
        lambda n: "".join(f"[s{i}]\nk = 1\n" for i in range(n)) + 'password = "x"\n',
        32,
    ),
    "ini-many-sections": (
        lambda n: "".join(f"[s{i}]\nk=1\n" for i in range(n)) + "password=x\n",
        32,
    ),
    "dotenv-many-lines": (
        lambda n: "".join(f"K{i}=v{i}\n" for i in range(n)) + "PASSWORD=x\n",
        32,
    ),
    # Stage B3's structure readers: libyaml past the guard, error splits,
    # JSON false starts, string descent.
    # Measured from past the depth bound (32): below it the nesting parses,
    # past it each bracket is a search that stops there.
    "yaml-deep-flow": (lambda n: "a: " + "[" * n + "x" + "]" * n + "\n", 128),
    "yaml-error-every-line": (lambda n: "k: v\nbad: @x\n" * n, 32),
    "yaml-error-then-blocks": (lambda n: "a:\n  b: @x\n" + "c:\n  d: e\n" * n, 32),
    "yaml-unclosed-flow": (lambda n: "a: {\n" + "  k: v,\n" * n, 64),
    "yaml-quoted-lines": (lambda n: 'note: "' + "line\n  " * n + '"\n', 64),
    "yaml-block-descent": (lambda n: "a: |\n" + '  {"password": "x"}\n' * n, 32),
    "json-false-starts": (lambda n: '["x", ' * n, 64),
    # A value past the depth bound, repeated: the search goes on inside each.
    "json-deep-siblings": (
        lambda n: "[" + ("[" * 40 + "1" + "]" * 40 + ", ") * n + "1]",
        16,
    ),
    # Flow collections opening lines and running over lines.
    "flow-lines-closed": (lambda n: "{'k': 'v',\n 'p': 'x'}\n" * n, 32),
    "flow-openers-unclosed": (lambda n: "{'k': v,\n" * n, 32),
    "flow-unclosed-quotes": (lambda n: "{a: 'x\n" * n, 32),
    "yaml-deep-lines": (lambda n: ("k: " + "[" * 40 + "x" + "]" * 40 + "\n") * n, 16),
    "json-key-false-starts": (lambda n: '{"a": [' * n + "\n", 64),
    "json-descent-run": (
        lambda n: "".join(
            f'{{"k{i}": "{{\\"password\\": \\"x\\"}}"}}\n' for i in range(n)
        ),
        32,
    ),
    "json-descent-in-one": (
        lambda n: '{"a": "' + '{\\"b\\": 1, ' * n + '\\"password\\": \\"x\\"}"}',
        64,
    ),
    "marks-run": (lambda n: "password: " + "[REDACTED]" * n + "x\n", 64),
    # Stage B4's line reader: a pair, statement, tag or reference per few
    # characters of one line; short triggered lines; rule 3a's culprits.
    # Each line holds a trigger word, or no reader would open it.
    "ln-sql-heads": (lambda n: "SELECT " * n + "password=x\n", 64),
    "ln-sql-clauses": (lambda n: "UPDATE t SET a=1, password=f('x') " * n + "\n", 64),
    # A secret key's unclosed reference: its close is asked for each time.
    "ln-unclosed-units": (lambda n: "pw=${a " * n + "\n", 512),
    # YAML-run keys holding a pair each: one bisect a value, not a scan.
    "ln-yaml-run-keys": (lambda n: "a=password:b: v " * n + "\n", 64),
    # Rule 3a's JSON stand-in on many failing lines: the stop's line, and the
    # spans holding it, are found by a bisect, never a walk per attempt.
    "rule3a-json-backslash-lines": (lambda n: "a [1,\\ b\n" * n, 64),
    "rule3a-json-pair-lines": (lambda n: ('\\"token\\":[1,' * 50 + "\n") * n, 4),
    "ln-unclosed-lists": (lambda n: "password: [" * n + "\n", 64),
    # Many brackets of one line stop a scan where nothing can yield.
    "json-stops-on-one-line": (lambda n: "[1,\\ b " * n + "\n", 64),
    "ln-open-tags": (lambda n: "<password>" * n + "\n", 64),
    "ln-open-quotes": (lambda n: 'password: "' * n + "\n", 64),
    "ln-glued-keys": (lambda n: "x.password:" * n + "\n", 64),
    "ln-grant-run": (lambda n: "GRANT x " * n + "IDENTIFIED BY 'x'\n", 64),
    "ln-grant-to-run": (lambda n: "GRANT x TO y " * n + "IDENTIFIED BY 'x'\n", 64),
    "ln-create-run": (lambda n: "CREATE USER a IDENTIFIED " * n + "\n", 64),
    # A trigger word and what glues to it, with no separator (the pre-check
    # measures each run once).
    "ln-trigger-commas": (lambda n: "pass," * n, 512),
    "ln-trigger-pipes": (lambda n: "key|" * n, 512),
    "ln-trigger-semis": (lambda n: "token;" * n, 512),
    "ln-trigger-quotes": (lambda n: "'pass" * n, 512),
    # Forms that lost a window: a unit, an element, an opener never closed.
    "ln-units-in-quotes": (lambda n: "'password=$( '" * n, 64),
    "ln-elements-unclosed": (lambda n: "<password>x " * n, 64),
    "ln-element-then-text": (lambda n: "<password>" + "x y\n" * n, 256),
    "ln-elements-nested": (lambda n: "<secret><b>" * n + "password=x", 64),
    "ln-comments-unclosed": (lambda n: "<password><!-- " * n, 64),
    "ln-dollar-tags": (lambda n: "password=$a$ " * n, 64),
    "json-false-start-keyed": (lambda n: " [ password" * n, 64),
    "json-false-key-starts": (lambda n: '{"password":' * n, 64),
    # Rule 3a past its rounds: many breaking values in one value or run.
    "rule3a-json-many": (
        lambda n: '{"a":1,' + '"password": @x9,' * n + '"b":2}',
        16,
    ),
    "rule3a-yaml-many": (
        lambda n: "".join(f"password{i}: @x{i}\n" for i in range(n)) + "b: 1\n",
        16,
    ),
    # A pair in a quoted key, in a quoted key.
    "ln-quoted-key-pairs": (lambda n: "'a \"password=x\" b': " * n, 64),
    "yaml-empty-blocks": (lambda n: "x_key: >\nplain text\n" * n, 32),
    "ln-xml-attrs": (lambda n: "<a name='password' " * n + "\n", 64),
    "ln-name-pairs": (lambda n: "name: DB_PASSWORD " * n + "\n", 64),
    # The same behind a container log's gutter, where no YAML run stands.
    "ln-next-line-values": (lambda n: "a  | password:\na  |   x\n" * n, 64),
    "ln-items-below": (lambda n: "a  | password:\n" + "a  |   - x\n" * n, 64),
    "ln-block-staircase": (
        lambda n: "".join(f"a  | {' ' * (i % 32)}password: |\n" for i in range(n)),
        16,
    ),
    "ln-escaped-quotes": (lambda n: 'key "a=\\"' * n + "\n", 64),
    "ln-short-triggered": (lambda n: "<password>a\n" * n, 64),
    "ln-short-keyed": (lambda n: "pw=x\n" * n, 64),
    "yaml-next-line-values": (lambda n: "password:\n  x\n" * n, 64),
    "ln-dml-binds": (lambda n: "UPDATE t SET password = ? WHERE id = ?\n" * n, 32),
    "ln-rule3a-breakers": (lambda n: "a:\n" + "  password: @x\n" * n, 32),
    "ln-json-rule3a": (
        lambda n: "".join(
            f'{{"u": "postgres://u:p"s@h/db", "password": "x{i}"}}\n' for i in range(n)
        ),
        32,
    ),
    "ln-comments-in-block": (lambda n: "db:\n" + "  # password: x\n  k: v\n" * n, 32),
    # A keyed line with a value of its own each (no memo hit): the reading a
    # line costs, against the steps it is charged.
    "ln-distinct-keyed": (lambda n: "".join(f"password=x{i}q\n" for i in range(n)), 64),
    # S-H2: a value's enders are found once a line and bisected, never
    # scanned per value.
    "ln-brace-pairs": (lambda n: "{" * n + "pw=x}+" * n + "\n", 64),
    # S-M7: a clause opening its line looks back for its statement head,
    # the last answer kept.
    "ln-clause-identified": (lambda n: "identified by 'x'\n" * n, 32),
    "ln-clause-password": (lambda n: "with password 'x'\n" * n, 32),
    # S-L1: lines below a key (a block scalar's, a list's), whatever the
    # indentation: each line is one block's.
    "yaml-block-staircase": (
        lambda n: "".join(" " * (i % 32) + "password: |\n" for i in range(n)),
        32,
    ),
    "yaml-items-below": (lambda n: "password:\n" + "  - x\n" * n, 64),
    # Quotes and keys side by side: the string each key stands in.
    "ln-strings-of-keys": (lambda n: "''''' token=x " * n + "\n", 256),
    "ln-strings-unclosed": (lambda n: "'a \"b password=v ' " * n + "\n", 256),
    "ln-doubled-quotes": (lambda n: "password=v ''" * n + "\n", 256),
    "yaml-nested-dashes": (lambda n: "password:\n- - - x\n" * n, 32),
    # The cap's per-step cost (B1 review F4): many spans on one line, each
    # making a gap; short records; marks alone, which are charged nothing.
    "spans-dense-line": (lambda n: "10.1.2.3 " * n, 64),
    "short-records-blank": (lambda n: "\n" * n, 512),
    # Many short records before the one the cap cuts at (B5 finding 1): the
    # cut is found by halves, never by weighing each record.
    "blank-lines-over-cap": (lambda n: "\n" * (100 * n) + "[{" * n, 64),
    "short-lines-over-cap": (lambda n: "a\n" * (50 * n) + "[{" * n, 64),
    # One short document or bracket a line: what a start costs, whichever way
    # it ends.
    "json-short-docs": (lambda n: '{"a":1}\n' * n, 128),
    "json-pair-lines": (lambda n: "[1,2],\n" * n, 128),
    "json-word-lists": (lambda n: "[x]\n" * n, 128),
    "json-openers-by-line": (lambda n: "[\n" * n, 128),
    "json-mixed-openers-by-line": (lambda n: "[{\n" * n, 128),
    "json-closers-by-line": (lambda n: "](\n" * n, 128),
    "short-records-letter": (lambda n: "a\n" * n, 256),
    "atoms-only": (lambda n: "[ip]" * n, 128),
    "trigger-hit-runs": (lambda n: "[ip]10." * n, 128),
    "marks-in-url": (
        lambda n: "https://" + "<PASSWORD_0123456789abcdef>" * n + "@h/",
        32,
    ),
    # B5: a command's words, an argv list, a client named again and again, a
    # string in a word, records joined by a `\\`, and the header pair.
    "cmd-flags": (lambda n: "mysql -pA " * n + "\n", 64),
    "cmd-clients": (lambda n: "mysql " * n + "\n", 128),
    "cmd-assignments": (lambda n: "PASSWORD=x " * n + "\n", 64),
    "cmd-ends": (lambda n: "mysql a;b;" * n + "\n", 64),
    "cmd-substitutions": (lambda n: "$(mysql -pa " * n + "\n", 64),
    "cmd-quotes-unclosed": (lambda n: 'mysql -p"a ' * n + "\n", 64),
    "cmd-userinfo-quotes": (lambda n: "curl -u a:b '" * n + "\n", 64),
    "cmd-joined-records": (lambda n: "mysql -pX \\\n" * n + "\n", 64),
    "cmd-records": (lambda n: "mysql -pX\n" * n, 64),
    "cmd-escaped-backslashes": (lambda n: "mysql " + "\\\\" * n, 512),
    "cmd-generic-flags": (lambda n: "--password x " * n + "\n", 64),
    "cmd-auth-words": (lambda n: "redis AUTH Zz9 " * n + "\n", 64),
    "cmd-prompts": (lambda n: "h:6379> AUTH Zz9\n" * n, 64),
    "argv-lists": (lambda n: "[mysql,-pa]" * n, 64),
    "argv-lists-nested": (lambda n: "[a,-p[a," * n, 64),
    "argv-lists-json": (lambda n: '["mysql","-pX"],' * n, 64),
    "argv-items": (lambda n: "- mysql\n- -px9\n" * n, 64),
    "argv-items-broken": (lambda n: "a: }\n" + "- mysql\n- -px9\n" * n, 64),
    "header-pairs": (lambda n: "name: Authorization, value: Basic " * n, 32),
    "url-users": (lambda n: "https://a1b2:" * n + "x@h", 64),
    # Stage B6: one word over many joined records, a flag scan, code, the forms.
    "cmd-joined-flags": (lambda n: "curl \\\n" + "-u10.0.0.5\\\n" * n + "x", 64),
    "cmd-joined-pairs": (lambda n: "curl \\\n" + "a=1password=x9\\\n" * n, 64),
    "cmd-glued-dashes": (lambda n: "mysql " + "--a" * n + "#", 256),
    "code-calls": (lambda n: "password = " + "a(" * n, 256),
    "code-closed-calls": (lambda n: "password = " + "f(x." * n + ")" * n, 128),
    "code-alternatives": (
        lambda n: "password = " + "(a.b() or " * n + "x" + ")" * n,
        64,
    ),
    "code-last-calls": (lambda n: "f(password=" * n + ")" * n, 256),
    "command-outputs": (lambda n: "T_TOKEN=$(a) && " * n, 256),
    "code-arguments": (lambda n: "f(" + "password=x, " * n, 64),
    "mask-runs": (lambda n: "token: " + "****a " * n, 128),
    "said-words": (lambda n: "password was " * n, 64),
    "said-from-to": (lambda n: "password from 'a!' to 'b!' " * n, 32),
    "cookie-pairs": (lambda n: "cookie: a=b; " * n, 64),
    "table-rows": (lambda n: "token | ab12x\n" * n, 64),
    "table-rows-ruled": (lambda n: "a  value\n--  --\n" + "token  ab12x\n" * n, 64),
    "netrc-lines": (lambda n: "login a\npassword b9\n" * n, 32),
    "piped-passwords": (lambda n: "echo abcd --password-stdin" * n, 32),
    "setters": (lambda n: 'setPassword("' * n, 64),
    "directive-keys": (lambda n: "requirepass a%:\n" * n, 64),
    "title-marks": (lambda n: "password: =" + "[password]" * n, 64),
    "queries": (lambda n: "sig=a&key=b&" * n, 64),
    "messages": (lambda n: "no such token: not found here now " * n, 32),
}


def main_shapes() -> dict[str, Shape]:
    out: dict[str, Shape] = {}
    for mod in _MAIN_TABLES:
        table = importlib.import_module(mod)._HOSTILE
        short = mod.rsplit("_", 1)[-1]
        for name, v in table.items():
            fn, small = (v[0], v[1]) if isinstance(v, tuple) else (v, 64)
            out[f"{short}:{name}"] = (fn, small)
    return out


def _steps_growth(
    steps: Callable[[str], int], fn: Callable[[int], str], small: int
) -> tuple[str, list[int]]:
    counts, n = [], small
    for _ in range(4):
        counts.append(steps(fn(n)))
        n *= 4
    # judged from the first non-zero count: a shape may do no work at `small`
    pairs = [(a, b) for a, b in zip(counts, counts[1:]) if a]
    worst = max((b / a for a, b in pairs), default=1.0)
    return ("linear" if worst <= 6.0 else "superlinear"), counts


def run(engine: Engine, shapes: dict[str, Shape]) -> list[dict]:
    from tests.wallclock.growth import LINEAR, measure_growth

    out = []
    for name, (fn, small) in shapes.items():
        try:
            g = measure_growth(engine.find, fn, small=small)  # calibrated defaults
            verdict = "linear" if g.verdict == LINEAR else g.verdict
            res = dict(
                shape=name,
                verdict=verdict,
                by="time",
                ratio=round(g.ratio, 2),
                sizes=list(g.sizes),
            )
            if engine.steps is not None:
                # The counter is the engine's own report: judged as well as
                # time, never instead of it.
                by_steps, counts = _steps_growth(engine.steps, fn, small)
                res.update(steps=by_steps, counts=counts, by="time+steps")
                if by_steps != "linear":
                    res["verdict"] = by_steps
            out.append(res)
        except Exception as exc:  # a crash is a finding, not a harness stop
            out.append(
                dict(
                    shape=name,
                    verdict="error",
                    by="-",
                    error=f"{type(exc).__name__}: {exc}"[:200],
                )
            )
    return out


#: How far a realistic class's charge per second may stand from their median.
REALISTIC_SPREAD = 4.0
#: The largest upload a deployment takes by default (``MAX_UPLOAD_SIZE_MB``).
LIMIT_BYTES = 10_000_000
#: What the dearest shape costs at that size or at the cap, whichever comes
#: first, in times the slowest realistic megabyte: a ratchet, not a bound. The
#: cap's weights cannot bring it near 1 (`13-stage-B5-design.md` §9), a call's
#: ``deadline`` does; this keeps it from growing. Over it by a tenth fails;
#: lower it when a build earns it.
AT_LIMIT = 28.0
#: The time a text the counter barely charges (mostly marks) may take, per
#: MB: the 1 MB floor (D8).
UNCHARGED_S_PER_MB = 2.0


def _best(fn: Callable[[str], object], text: str, reps: int = 3) -> float:
    best = float("inf")
    for _ in range(reps):
        t0 = time.perf_counter()
        fn(text)
        best = min(best, time.perf_counter() - t0)
    return best


def _charged(engine: Engine, text: str) -> int:
    """What the text is charged; 0 when under what as many plain characters
    are: only written marks, charged nothing, bring a text there."""
    count = engine.steps(text)
    return count if count >= engine.steps("a" * len(text)) else 0


def _at_size(engine: Engine, fn: Callable[[int], str], small: int) -> str:
    """The shape where the cap matters: grown until it is charged a quarter of
    the cap, or is 1 MB long."""
    n = small
    while True:
        text = fn(n)
        if len(text) >= 1_000_000 or engine.steps(text) >= engine.cap // 4:
            return text
        n *= 2


def per_step(engine: Engine, shapes: dict[str, Shape]) -> dict:
    """Each shape's time per unit charged, against the realistic 1 MB texts'
    median (``large.py``): the counter bounds time only as far as this ratio
    does, so a shape's time at the cap is the cap's realistic time times its
    ratio. A shape charged less than plain characters are is mostly marks
    (charged nothing): it is judged by time per MB. ``realistic`` is the other side: a
    class charged far more than its time would be withheld while cheap."""
    from tests.eval.redaction_acceptance import large

    costs, slowest = {}, 0.0
    for r in large.rows(sizes_kb=(1024,)):
        seconds = _best(engine.find, r.text)
        costs[r.extra["fmt"]] = engine.steps(r.text) / seconds
        slowest = max(slowest, seconds * 1_048_576 / len(r.text))
    base = statistics.median(costs.values())
    out = {}
    for name, (fn, small) in shapes.items():
        text = _at_size(engine, fn, small)
        count, charged = engine.steps(text), _charged(engine, text)
        reps = 3 if count < engine.cap // 20 else 1
        seconds = _best(engine.find, text, reps)
        if charged and seconds / count * base > 8:
            seconds = min(seconds, _best(engine.find, text))  # near: again
        out[name] = (
            dict(ratio=round(seconds / count * base, 1))
            if charged
            else dict(uncharged_s_per_mb=round(seconds / len(text) * 1e6, 2))
        )
        times = min(engine.cap / max(count, 1), LIMIT_BYTES / len(text))
        out[name]["at_limit_s"] = round(seconds * times, 1)
    return dict(
        base_ns_per_step=round(1e9 / base, 1),
        shapes=out,
        slowest_realistic_mb_s=round(slowest, 2),
        realistic={k: round(v / base, 2) for k, v in costs.items()},
    )


#: Texts timed past the cap (``--at-cap``): what a call costs once the cap
#: stops it, which no per-step ratio shows (work past the budget is not a
#: dearer step). The criterion for B5 is about 8 s (plan 7 §3 BD).
AT_CAP: dict[str, Callable[[int], str]] = {
    "short-yaml-lines": lambda n: "a: b\n" * n,
    "kubectl-like-yaml": lambda n: "".join(
        f"- name: pod-{i}\n  namespace: default\n  status: Running\n" for i in range(n)
    ),
}


def at_cap(engine: Engine) -> dict:
    """Each ``AT_CAP`` text at 2x and 4x the size that first reaches the
    cap: its size and seconds."""
    out = {}
    for name, fn in AT_CAP.items():
        n = 1024
        while not engine.reached_cap(fn(n)):  # type: ignore[misc]
            n *= 2
        for times in (2, 4):
            text = fn(n * times)
            seconds = _best(engine.find, text, reps=1)
            out[f"{name} x{times}"] = dict(
                mb=round(len(text) / 1e6, 2), seconds=round(seconds, 2)
            )
    return out


#: What the readers' grammars are written with, for ``search``.
VOCABULARY = (
    "password|password=|password:|password: |token=x|secret:\n|- |  |    |\n|\n|\n| | |{|}"
    '|[|]|"|\'|`|\\"|<password>|</password>|<value>|</value>|<name>secret</name>|<a>'
    "|<!--|-->|<![CDATA[|]]>|CREATE USER a |ALTER USER a\n|IDENTIFIED BY |PASSWORD |$$|$t$"
    "|'x'|;|UPDATE t SET |WHERE |SELECT |FROM |INSERT INTO |GRANT ALL TO a |,|(|)"
    '|setenv("TOKEN", "|name: |value: |name=password |value=|x|abc|1|#| #|: |=|=>|:='
    "|>\n|&a |!t |${|$(|{{|}}|://u:p@h|[REDACTED]|<redacted>|[password]|\\|\\n|\t|\r\n|?password="
    "|&token=|api key|credentials|secrets:\n|kind: Secret\n|data:\n|key|Bearer "
    '|Authorization: |&x1 |!w2 |name=token |value=v |[x]|<e name="password"| value="x"/>'
    '|<p name="db.secret">|</p>|<add password=|<a |/>|\'a: b\'|\'{"a": "b"}\'|{{ x }}'
    '|{"name":"DB_PASSWORD","value":"v"},|"token":"a1",|[1,2,|a,|"b",|{a:b},|password: ['
    '|cookie: |; a=|?sig=|password was |"Zq9!"| on >|setToken("|f(x)| or |token  |--  --\\n'
    '|xmlns:a="u" |<ns:password |key[0]=|secret: \\|\n|it\'s |aaaaaaaaaaaa|Zq9|\tv\n'
).split("|") + ["|", "|\n", "ghp_" + "a1" * 18, "-----BEGIN PRIVATE " + "KEY-----"]
#: How many of a search's texts, those that grew most, are judged for growth.
JUDGED = 5


def composed(seed: int, size: int) -> str:
    """About ``size`` characters of one or two short random units, repeated,
    with a random head and tail: the same units at every size."""
    r = random.Random(seed)

    def some(least: int, most: int) -> str:
        return "".join(r.choice(VOCABULARY) for _ in range(r.randint(least, most)))

    # One short unit in four: a long run of one token.
    head, u = some(0, 3), some(1, 1 if r.random() < 0.25 else 6)
    v = some(1, 6) if r.random() < 0.4 else ""
    tail, mode = some(1, 6) if r.random() < 0.5 else "", r.random()
    n = max(1, size // (len(u) + len(v)))
    if mode < 0.5:
        body = (u + v) * n
    elif mode < 0.75:
        body = u * n + v * n
    else:
        body = (u * 8 + v) * (n // 8 + 1)
    return head + body + tail


def search(engine: Engine, seeds: range) -> dict:
    """Random compositions (``composed``): the shapes above are past findings,
    and this looks for the next one. Each is timed at two sizes; those that
    grew most are judged by ``measure_growth``, and the dearest per unit
    charged is reported against the realistic time (one that is mostly marks,
    ``_charged``, per MB, as ``per_step``)."""
    from tests.eval.redaction_acceptance import large
    from tests.wallclock.growth import measure_growth

    base = statistics.median(
        _best(engine.find, r.text) / engine.steps(r.text)
        for r in large.rows(sizes_kb=(1024,))
    )
    read, marks = [], 0.0
    for seed in seeds:
        small, big = composed(seed, 8_000), composed(seed, 32_000)
        s, b = _best(engine.find, small, 1), _best(engine.find, big, 1)
        charged = _charged(engine, big)
        read.append((b / s, b / charged if charged else 0.0, seed))
        marks = max(marks, 0.0 if charged else b / len(big) * 1e6)
    grew = []
    for _, _, seed in sorted(read, reverse=True)[:JUDGED]:
        g = measure_growth(engine.find, lambda n: composed(seed, n), small=2_000)
        grew.append(dict(seed=seed, verdict=g.verdict, ratio=round(g.ratio, 2)))
    dearest = max(read, key=lambda r: r[1])[2]
    text = composed(dearest, 32_000)  # again, the best of three
    charged = _charged(engine, text)
    cost = _best(engine.find, text) / charged / base if charged else 0.0
    return dict(
        searched=len(seeds),
        grew=grew,
        dearest=dict(seed=dearest, ratio=round(cost, 1)),
        uncharged_s_per_mb=round(marks, 2),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="main")
    ap.add_argument("--only", help="run only shapes whose name contains this")
    ap.add_argument("--plan7-only", action="store_true")
    ap.add_argument(
        "--per-step",
        type=float,
        metavar="CEILING",
        help="also judge time per step: fail a shape over CEILING times the "
        "realistic texts' (an engine that reports steps), or a text it "
        "charges less than plain characters over UNCHARGED_S_PER_MB",
    )
    ap.add_argument(
        "--at-cap",
        action="store_true",
        help="only time texts past the cap (AT_CAP) and print the seconds",
    )
    ap.add_argument(
        "--shard", default="0/1", metavar="I/N", help="every Nth shape, from the Ith"
    )
    ap.add_argument("--skip-growth", action="store_true", help="judge --per-step alone")
    ap.add_argument(
        "--search",
        metavar="LO:HI",
        help="only time random compositions, by seed (--per-step's ceiling, or 10)",
    )
    args = ap.parse_args(argv)
    if args.search:
        lo, hi = map(int, args.search.split(":"))
        got = search(load(args.engine), range(lo, hi))
        print(json.dumps(got))
        linear = all(g["verdict"] == "linear" for g in got["grew"])
        return 0 if linear and got["dearest"]["ratio"] <= (args.per_step or 10) else 1
    if args.at_cap:
        print(json.dumps(at_cap(load(args.engine))))
        return 0
    shapes = dict(PLAN7) if args.plan7_only else {**main_shapes(), **PLAN7}
    if args.only:
        shapes = {k: v for k, v in shapes.items() if args.only in k}
    shard, shards = map(int, args.shard.split("/"))
    shapes = dict(list(shapes.items())[shard::shards])
    results = [] if args.skip_growth else run(load(args.engine), shapes)
    for r in results:
        if r["verdict"] != "linear":
            print(json.dumps(r))
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print(json.dumps(dict(shapes=len(results), verdicts=counts)))
    over = []
    if args.per_step is not None:
        engine = load(args.engine)
        report = per_step(engine, shapes)
        over = [
            k
            for k, v in report["shapes"].items()
            if v.get("ratio", 0) > args.per_step
            or v.get("uncharged_s_per_mb", 0) > UNCHARGED_S_PER_MB
        ] + [
            k
            for k, v in report["realistic"].items()
            if not 1 / REALISTIC_SPREAD <= v <= REALISTIC_SPREAD
        ]
        dearest = max(report["shapes"], key=lambda k: report["shapes"][k]["at_limit_s"])
        at_limit = (
            report["shapes"][dearest]["at_limit_s"] / report["slowest_realistic_mb_s"]
        )
        if at_limit > 1.1 * AT_LIMIT:
            over.append(f"at the limit: {dearest}")
        worst = sorted(report["shapes"].items(), key=lambda kv: -kv[1].get("ratio", 0))[
            :8
        ]
        uncharged = {k: v for k, v in report["shapes"].items() if "ratio" not in v}
        print(
            json.dumps(
                dict(
                    base_ns_per_step=report["base_ns_per_step"],
                    ceiling=args.per_step,
                    # What the ratio stands for: the realistic time at the
                    # cap, and the most a shape under the ceiling may take.
                    cap=engine.cap,
                    seconds_at_cap=engine.cap
                    and round(report["base_ns_per_step"] * engine.cap / 1e9, 2),
                    ceiling_seconds_at_cap=engine.cap
                    and round(
                        args.per_step * report["base_ns_per_step"] * engine.cap / 1e9,
                        1,
                    ),
                    over=over,
                    at_limit=dict(
                        shape=dearest,
                        seconds=report["shapes"][dearest]["at_limit_s"],
                        times_a_realistic_mb=round(at_limit, 1),
                        ratchet=AT_LIMIT,
                    ),
                    worst=dict(worst),
                    uncharged=uncharged,
                    realistic=report["realistic"],
                )
            )
        )
    return 0 if set(counts) <= {"linear"} and not over else 1


if __name__ == "__main__":
    sys.exit(main())
