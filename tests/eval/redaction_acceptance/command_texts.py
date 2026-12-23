"""Random command-line texts (plan 7, stage B5), and what must hold on each.

A text is one to thirteen words drawn from what a shell line, a redis session
or an argv list is made of, put together at random and then wrapped as a
paste may hold it (a shell string, a JSON value, a list item, a log line). It
means nothing; it is where two readings of a word disagree. On each text, in
the six mark styles (``styles.STYLES``):

- ``idem``: a second pass over the redacted text finds nothing;
- ``cap``: so with a cap that cuts the text;
- ``charge``: the redacted text is charged no more.

    python -m tests.eval.redaction_acceptance.command_texts 0 100000
"""

from __future__ import annotations

import argparse
import json
import random
from concurrent.futures import ProcessPoolExecutor

from faultmaven.infrastructure.security.secrets.engine import find_secrets, steps
from tests.eval.redaction_acceptance.styles import STYLES, apply

WORDS = [
    "mysql",
    "mysql.exe",
    "/usr/bin/mysql",
    "redis-cli",
    "curl",
    "sshpass",
    "docker",
    "login",
    "run",
    "kubectl",
    "exec",
    "logs",
    "ssh",
    "ls",
    "cp",
    "sudo",
    "env",
    "export",
    "psql",
    "vault",
    "htpasswd",
    "rabbitmqctl",
    "add_user",
    "AUTH",
    "redis",
    "helm",
    "mongo",
    "ldapsearch",
    "smbclient",
    "-p",
    "-pS3x",
    "-p'a b'",
    '-p"a b"',
    "-p$(cat /x)Y",
    "-p${PW}",
    "-p3306",
    "-p 9x",
    "-a",
    "-a k9",
    "-u",
    "-u bob:pw9",
    "-u b:",
    "-U d%p9",
    "-w",
    "-w z9",
    "-e",
    "-nb",
    "-b",
    "-C",
    "-h",
    "-h db",
    "--",
    "--password",
    "--password x9",
    "--password=x9",
    "--token",
    "--token 'x y'",
    "--api-key",
    "--name",
    "--password-stdin",
    "-password q7",
    "PASSWORD=x9",
    "PASSWORD='a b'",
    "PASSWORD=$'a b'",
    "TOKEN=",
    "password: x9",
    "password: x9 y",
    "token==x9",
    "secret=true for 3",
    "A=b",
    "cmd=mysql",
    'args="-uroot -pX9"',
    'cmd="mysql -pX9"',
    "root@mysql",
    "mysql-client",
    "image:mysql",
    "db",
    "x",
    "can't",
    "'em",
    '5"',
    "10.0.0.5",
    "10.0.0.5mysql",
    "me@h.com--password",
    "http://u:p9@h/x",
    "ghp_" + "a1" * 18,
    "Zz9k",
    "rejected:",
    "flag",
    "is",
    "$",
    "#",
    "[root@h",
    "~]#",
    "u@h:~$",
    "*",
    "0",
    "2",
    "+",
    "-",
    "@mysql",
    "./run",
    "/opt/x",
    "|",
    "||",
    "&&",
    ";",
    "&",
    "(",
    ")",
    ">",
    "<",
    "2>&1",
    "<host>",
    "> f",
    "< f",
    "'",
    '"',
    "`",
    '\\"',
    "\\",
    "$(",
    "{{ x }}",
    "{{",
    "}}",
    "[",
    "]",
    ",",
    "{",
    "}",
    '"mysql",',
    '"-pX9",',
    '["mysql", "-pX9"]',
    "[mysql, -pX9]",
    "['mysql','-p' + pw]",
    "- mysql",
    "- -pX9",
    '"--password",',
    '"x9",',
    "[REDACTED]",
    "<PASSWORD_0123456789abcdef>",
    "[PASSWORD_REDACTED]",
    # From the holistic review of B5: a value an address opens, a key block a
    # word is glued to, flags and prompts, a string in a string.
    "-p10.0.0.5pw",
    '-p"10.0.0.5pw"',
    "-a 10.0.0.5pw",
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----mysql",
    "--db-password=x9",
    "-Ddb.password=x9",
    'password="x=9".',
    'password="x9"abc',
    '"password="x9" z"',
    "password=~x9",
    "https://x-access-token:pw9@h/x",
    "10.0.0.5:6379>",
    "redis>",
    "auth",
    "u@10.0.0.5:~$",
]
SEPARATORS = [" "] * 14 + [
    "",
    "",
    "  ",
    "\t",
    " \\\n",
    "\\\n",
    "\n",
    "\n",
    "\r\n",
    " \\\r\n",
    "\n- ",
    "\n  ",
]
WRAPS = [lambda t: t] * 6 + [
    lambda t: 'sh -c "' + t + '"',
    lambda t: "sh -c '" + t + "'",
    lambda t: json.dumps({"cmd": t}),
    lambda t: "cmd: " + t,
    lambda t: "- " + t,
    lambda t: "x $(" + t + ") y",
    lambda t: "a  | " + t,
    lambda t: "2026-12-22T10:00:00Z " + t,
    lambda t: '"cmd": "' + t.replace('"', '\\"') + '", "x": 1',
]


def text(seed: int) -> str:
    r = random.Random(seed)
    parts: list[str] = []
    for _ in range(r.randrange(1, 14)):
        parts += [r.choice(WORDS), r.choice(SEPARATORS)]
    return r.choice(WRAPS)("".join(parts))


def _marked(source: str, style, cap: int | None = None) -> str:
    found = find_secrets(source) if cap is None else find_secrets(source, cap)
    return apply(source, [(s.start, s.end, s.type) for s in found], style)


def failures(seed: int) -> list[tuple[int, str, str]]:
    """The properties the seed's text breaks: ``(seed, property, style)``."""
    source, out = text(seed), []
    cap = int(steps(source) * random.Random(seed).choice((0.2, 0.4, 0.6, 0.8, 0.95)))
    for name, style in STYLES.items():
        one = _marked(source, style)
        if _marked(one, style) != one:
            out.append((seed, "idem", name))
        if steps(one) > steps(source):
            out.append((seed, "charge", name))
        cut = _marked(source, style, cap)
        if _marked(cut, style, cap) != cut:
            out.append((seed, "cap", name))
    return out


def _over(seeds: range) -> list[tuple[int, str, str]]:
    return [f for seed in seeds for f in failures(seed)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("lo", type=int)
    ap.add_argument("hi", type=int)
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)
    size = max((args.hi - args.lo) // (args.workers * 8), 1)
    parts = [range(at, min(at + size, args.hi)) for at in range(args.lo, args.hi, size)]
    with ProcessPoolExecutor(args.workers) as pool:
        bad = [f for part in pool.map(_over, parts) for f in part]
    for seed in sorted({f[0] for f in bad}):
        print(seed, sorted({f[1] for f in bad if f[0] == seed}), repr(text(seed)))
    print(json.dumps({"texts": args.hi - args.lo, "failing": len({f[0] for f in bad})}))
    return bool(bad)


if __name__ == "__main__":
    raise SystemExit(main())
