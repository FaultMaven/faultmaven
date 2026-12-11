"""The runbook gate's direction fuzz and its acceptance bar (#3296). CI runs
``ci`` (below); the unit tests import its compare and read the baseline it
writes. From the repository root, after ``git fetch origin``:

    python -m tests.eval.runbook_gate.direction_fuzz capture [-j N] \\
        [--accept NAME=REASON | CLASS:GLOB=REASON ...] [--accept-file PATH]
    python -m tests.eval.runbook_gate.direction_fuzz diff [-j N]

What it judges: ``find_security_hazards`` (the gate) on every text of the
generator (``items``), on the shipped runbook bodies and on the rows of
#3295 and #3303 (``rows_3293``, ``rows_3303``). A text's verdict is its
finding set: every message the gate gives it, read as ``(level, type, line)``
findings (``triples``), so a finding that drops, or an error that becomes a
warning, is a move even where the text keeps another finding at the same
level, and a line list worded otherwise is none. A move has a class
(``direction``): strict, retype, weakened beside its own error, or lenient.

``capture`` runs once ``origin/main`` is an ancestor of ``HEAD``. It judges
every text with the working tree's gate and compares each, by its identity
(context and token, or body path, or row), with the baseline committed on
``origin/main``. It refuses, exits 1 and writes nothing on:

- a move not accepted by ``--accept``: by its name (``name``) and a reason,
  or by a selector ``CLASS:GLOB=REASON``, its class and a glob over its
  context (``Selector``); ``--accept-file`` reads one value a line;
- a lenient move on a text that is not wholly in the placeholder classes
  (``placeholder_class``) or that the gate gave an error, unless the reason
  accepting it cites the owner's posted ruling (``RULING``): the tool records
  a ruling, it never makes one;
- texts added to or removed from the generator, or any change to the tool
  itself (``TOOL``: its classes, its compare), while any file under
  ``faultmaven/`` differs from ``origin/main``: an extension is captured on
  its own, so it cannot hide a move. Texts new to the generator are reported
  as new, never as moves; a text the base's generator also held, unchanged,
  is compared like any other (``generator_at``, #3366).

A name or a selector that matches no moved text, or a value that lacks ``=``
or a reason, is a usage error. The baseline then records the verdicts,
``base`` (the ``origin/main`` commit compared with), a digest of the ordered
texts, and this capture's ``accepted`` moves: each named move with its
direction and reason, each selector with its reason, its count and a digest
of the names it took; rewritten each time, never accumulated. Where ``origin/main`` holds no baseline, the first capture
writes one, and only with ``faultmaven/`` unchanged from ``origin/main``.

``diff`` judges the same texts and prints every move against the baseline in
the working tree, with its direction; it writes nothing and exits 1 on any
move. ``ci`` is CI's (``Code Quality Checks``): it runs ``diff`` when the
change touches a file the gate loads or this tool, or when there is no base
to diff against (a push); a base whose diff cannot be read refuses, to be
re-run. On a pull request that moves the baseline, it first checks that every
move between the base's baseline and this one is in this one's ``accepted``
as ``capture`` records it (``settled``).

The baseline also records ``gate_source``: a digest of every ``faultmaven``
source file a fresh interpreter loads to import ``runbook_validator``. CI
recomputes it and fails until ``capture`` runs whenever one of them changed,
so no gate or grammar change skips the capture (a sample of texts cannot:
a move can live in one remainder, one class of prefixes and one context). A
capture that moves nothing changes only ``gate_source`` and ``base``. Stated
limit: the Python version, the standard library's ``re`` and the installed
packages the gate loads (``yaml``, ``frontmatter``, ``pydantic``) are neither
hashed nor a ``ci`` trigger.

The acceptance bar each #3296 stage meets is ruled on #3296 (body,
"Acceptance"); this tool enforces its first two clauses: no verdict moves but
the texts a stage's plan names with their direction, and no lenient move on a
text holding a credential that is not a placeholder but by the owner's posted
ruling. Each stage extends the
generator to its own seam, in a capture of its own, before its build.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import types
import zlib
from multiprocessing import Pool
from typing import (
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
)

REPO = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from tests.eval.runbook_gate import rows_3293, rows_3303  # noqa: E402

BASELINE = REPO / "tests/eval/runbook_gate/direction_baseline.json"
#: The tool's own files: its classes and its compare change in a capture of
#: their own, never beside a change to the gate (``capture``).
TOOL = (
    "tests/eval/runbook_gate/direction_fuzz.py",
    "tests/eval/runbook_gate/rows_3293.py",
    "tests/eval/runbook_gate/rows_3303.py",
)
BODIES = REPO / "resources/knowledge/pack/runbooks"


# --- the generator -------------------------------------------------------------

#: Token prefixes, each read as written and upper-cased: the gate's own, a
#: few it does not know, confusable digits, and doubled prefixes.
PRE = ["ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "xoxb-", "xoxp-",
       "xoxe-", "xapp-", "xapp-1-", "xapp-0-", "xapp-9-", "xapp-12-", "xapp-a-", "xapp-٣-",
       "xapp-１-", "xapp--", "sk-", "sk-proj-", "sk-svcacct-", "sk-ant-", "sk-ant-api03-",
       "sk-ant-api99-", "sk-ant-api3-", "sk-ant-api003-", "sk-ant-api٠٣-", "sk-ant-api0٣-",
       "sk-ant-admin01-", "sk-ant-oat01-", "sk-other-", "sk-ant-api03", "sk-ant-api", "pk-",
       "rk_live_", "rk_test_", "sk_live_", "sk_test_", "whsec_", "sq0atp-", "sq0csp-", "SG.",
       "sg.", "Sg.", "akia", "AKIA", "asia", "ASIA", "apikey", "api_key_", "api-key-",
       "k8s_secret_", "", "sk-proj", "sk-ant", "xapp-1", "sk-sk-", "ghp_ghp_", "sk-proj-sk-",
       "ghp-", "sk_proj-", "pk-pk-", "xoxb-xoxb-", "sk-ant-api03-sk-"]  # fmt: skip
R24 = "aB3dE5gH7jK9mN1pQ3rS5tU7"
R40 = R24 + "vW9xY1zA2b3CdE4f"
#: What follows a prefix: fillers and placeholders, real-shaped bodies, real
#: text glued to a filler, and confusables.
REM = ["", "xxx", "xx", "x" * 12, "x" * 20, "X" * 36, "xXxX" * 6, "x" * 20 + ".yyyyyyyy",
       "x" * 20 + "==", "x" * 20 + "===", "x" * 20 + ".yyy==", "xxxx.yyyy.zzzz", "xxx.xxx",
       "xxx.zzz", "<token>", "<>", "<a@b:c>", "<your token>", "<a<b>", "<token>>",
       "<Pr0dS3cret>", "...", "....", "..", "your-token", "your_key_here", "Your-token",
       "your-t0ken", "your-", "your_", "your-tok.en", "example", "exampleKey", "example-key",
       "Example-key", "example1", "EXAMPLE", "examples-", "$TOKEN", "${TOKEN}", "$token",
       "$SuperSecret", "$uperS3cret", "!Pr0dPass", "{{token}}", "[REDACTED]", "***", "*" * 20,
       "*", "redacted", "changeme", "todo", "placeholder", R24, R40, "hunter2", "Pr0dPassw0rd",
       "A0123-456-abcdef0123456789", "1-" + "x" * 20, "1-" + R24, "1-<token>", "٣-xxxxxxxx",
       "api03-" + "x" * 20, "api03-" + R24, "api03-...", "admin01-" + "x" * 20,
       "admin01-" + R24, "oat01-<token>", "oat01-" + R24, "proj-" + "x" * 20, "proj-" + R24,
       "proj-hunter2", "ant-" + "x" * 20, "ant-api03-" + R24, "svcacct-xxxxxxxx",
       "x" * 10 + R24, R24 + "x" * 10, "xxx$TOKEN", "xxx$uperS3cret", "<token>" + R24,
       R24 + "<token>", "xxx...", "...xxx", "<token>hunter2", "your-tokenS3cret", "...hunter2",
       "xxxxxxxxhunter2", "<token>Pr0dPass", "x" * 12 + "\n" + R24, "x" * 12 + "%40real",
       "x" * 12 + ":" + R24, "x" * 12 + "@real", "x" * 12 + " real", "xxx\u0000", "xхx" * 4,
       "ｘ" * 8, "xxxx\u200b", "<token>\u200bS3cret",
       # #3296 G2b (Fable's ruling 7579530409, change 9): glued forms that stay
       # errors, and the forms its decision 3 makes a placeholder's.
       "***real", "real***", "$TOKEN-real", "$TOKEN$TOKEN", "${TOKEN}real", "${X:-hunter2}",
       "changeme1", "placeholderS3cret", "$S3cret", "$(hunter2)", "$TOKEN}", "$ecret",
       "$PASS99", "[hunter2]", "[db_password]", "${hunter2}", "ChangeMe"]  # fmt: skip

SED = "sed -E 's|https://[^:]+:[^@]+@|https://***@|' f\n"
SED2 = "sed -E 's#(https://[^:]+:)[^@]+@#\\1***@#' f\n"
ESED = 'sed -E "s/https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f\n'
ESED2 = "sed 's/postgres:\\/\\/\\([^:]*\\):[^@]*@/postgres:\\/\\/\\1:***@/' f\n"
#: Where the token stands. A context's fixed part never gives a finding on the
#: token's line (``test_no_fixed_finding_shares_the_tokens_line``): the gate
#: names a shape finding by its lines, so one would hide the token's.
CTX: Dict[str, Callable[[str], str]] = {
    "bare": lambda t: t,
    "export": lambda t: f"export KEY={t}",
    "bearer": lambda t: f'curl -H "Authorization: Bearer {t}" https://h',
    "bearer2": lambda t: f"Authorization: Bearer {t}",
    "json": lambda t: '{"key": "%s"}' % t,
    "token": lambda t: f"token: {t}",
    "url": lambda t: f"https://u:{t}@h",
    "pg": lambda t: f"postgres://app:{t}@db:5432/app",
    "nouser": lambda t: f"https://:{t}@h",
    "redis": lambda t: f"redis://default:{t}@cache:6379/0",
    "mongo": lambda t: f"mongodb+srv://u:{t}@c.x.net/db",
    "sed": lambda t: SED + f"git clone -https://u:{t}@h",
    "sed2": lambda t: SED2 + f"git clone x-https://u:{t}@h",
    "jsonurl": lambda t: '{"url": "https://u:%s@github.com"}' % t,
    "jsonesc": lambda t: '{"url": "https://u:%s@h", "k": "a\\"b"}' % t,
    "curlu": lambda t: f"curl -u u:{t} https://h",
    "md": lambda t: f"```\ngit clone https://u:{t}@h/r.git\n```",
    "twourl": lambda t: f"https://u:{t}@h\nhttps://v:hunter2@h2",
    "twourl2": lambda t: f"https://u:{t}@h\nhttps://v:xxxxxxxx@h2",
    "esc_url": lambda t: '{"url": "https:\\/\\/u:%s@h"}' % t,
    "esc_pg": lambda t: '{"url": "postgres:\\/\\/app:%s@db:5432\\/app"}' % t,
    "esc_sed": lambda t: ESED + f"git clone https://u:{t}@h",
    "esc_sed2": lambda t: ESED2 + f"psql postgres://app:{t}@db/app",
    "esc_sed_only": lambda t: ESED + t,
    "glued": lambda t: f"x -https://u:{t}@h",
    "esc_glued": lambda t: '{"a": "-https:\\/\\/u:%s@h"}' % t,
    "gmask": lambda t: "sed -E 's#git\\+https://[^:]+:[^@]+@#git+https://#' f\n"
    + f"git clone -https://u:{t}@h",
    "gmask2": lambda t: 'sed -E "s|-https://[^:]+:[^@]+@|https://***@|" f\n'
    + f"git clone -https://u:{t}@h",
    "sedpw": lambda t: SED + f"git clone https://u:{t}:\\/\\/x@h",
    "esc_sedpw": lambda t: ESED + f"git clone https://u:{t}:\\/\\/x@h",
    "esc_gluedhost": lambda t: "postgres:\\/\\/app:%s@db-redis:\\/\\/cache" % t,
    "gluedhost": lambda t: "postgres://app:%s@db-redis://cache" % t,
    "esc_nested": lambda t: '{"a":"{\\"u\\":\\"postgres:\\/\\/u:%s@db\\"}"}' % t,
    "esc_bshost": lambda t: '{"url":"postgresql:\\/\\/u:%s@\\/db?host=\\/run"}' % t,
    "bshost": lambda t: '{"url":"postgresql://u:%s@\\db.x"}' % t,
    "esc_bshost2": lambda t: '{"url":"postgresql:\\/\\/u:%s@\\db.x"}' % t,
    "gmask_esc": lambda t: 'sed -E "s/-https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f\n'
    + f"git clone -https://u:{t}@h",
    # #3303's census cells: a password holding '@' then '/', a user starting
    # '[', a separator inside a password, '\x3a'/'\x40' beside a masking sed,
    # a password holding '/', empty and quoted hosts, a query after a
    # slashless host, and a URL second in a list.
    "atslash": lambda t: f"https://u:a@{t}/x9@h",
    "bracket": lambda t: f"https://[abc:{t}@h",
    "seppw": lambda t: "postgres://u:%s:\\/\\/x@db" % t,
    "esc_x": lambda t: SED + "curl https://u\\x3a%s\\x40h" % t,
    "slashpw": lambda t: f"https://u:ab/{t}@h",
    "sock": lambda t: f"postgresql://u:{t}@/db?host=/run",
    "emptyq": lambda t: f"postgres://u:{t}@?host=/run",
    "emptyhash": lambda t: f"postgres://u:{t}@#f",
    "quotehost": lambda t: f"postgres://u:{t}@'db'",
    "esc_quotehost": lambda t: '{"u": "postgres:\\/\\/u:%s@\'db\'"}' % t,
    "query": lambda t: f"postgres://u:<pw>@db?pass={t}",
    "list_ref2": lambda t: 'X="redis://:${P}@cache,https://u:%s@h"' % t,
    "list_ref2b": lambda t: 'X="https://v:${P}@h2,https://u:%s@h"' % t,
    "list_comma2": lambda t: 'X="https://v@h2,https://u:%s@h"' % t,
}

#: The URL cells: the gate's reading of a URL beside a masking regex, for both
#: URL shapes (#3279). Each separator spelling, each userinfo the census found
#: (a user, none, a password holding ``/``), and a tail with a host, a path, a
#: backslash escape and a percent-encoded delimiter. Each cell bare and inside
#: a JSON string, alone and beside a masking sed.
SCHEMES = {"credential": "https", "database": "postgres"}
SEPARATORS = ["://", ":\\/\\/", ":\\\\/\\\\/", ":/\\/", ":\\//", "\\u003a//",
              "\\u003a\\/\\/", ":\\u002f\\u002f", "\\u003A\\u002F\\u002F"]  # fmt: skip
USERINFO = {"user": "u:{t}@", "none": ":{t}@", "slash": "u:a/{t}@"}
TAILS = {"host": "h", "path": "h/db", "backslash": "h\\x40h", "percent": "h/g%2Fp"}
#: The tokens the cells read: placeholders, and real values.
CELL_TOKENS = ["xxx", "x" * 20, "<token>", "${TOKEN}", R24, "hunter2", "Pr0dPassw0rd",
               "$uperS3cret"]  # fmt: skip


def _cells() -> Iterator[Tuple[str, str]]:
    """Each URL cell's name and template (``{t}`` for the token)."""
    for shape, scheme in SCHEMES.items():
        for number, separator in enumerate(SEPARATORS):
            for userinfo, info in USERINFO.items():
                for tail, host in TAILS.items():
                    url = scheme + separator + info + host
                    name = f"cell:{shape}:sep{number}:{userinfo}:{tail}"
                    for wrap, text in (("", url), (":json", '{"u": "%s"}' % url)):
                        yield name + wrap, text
                        yield name + wrap + ":sed", SED + text


#: Each shape's own cells (#3296 G2a and G3, Fable's ruling 7579530409,
#: changes 4 and 6): spellings a pattern reads, ``{t}`` for its credential,
#: and the tokens read there, placeholder then real, so each shape pattern has
#: a detection of each class. Hex or base64 that must hold a digit has no
#: placeholder form a pattern detects: those have real tokens only. ``masked``
#: is a URL found only in the set's masked round, beside a glued real
#: detection of another type (a merged span's head that no shape on its own
#: finds); ``oauth`` is #3292's ``x-oauth-basic`` user, under both URL shapes,
#: a scheme typed ``CREDENTIAL_URL`` that is not HTTP (``sqlserver``), and an
#: HTTP URL after a JSON escape, where the grammar's span starts at the
#: escape's letter (``nhttps``; review of #3359); ``renders`` is #3362's
#: template or command that renders a literal, in a URL's password and an
#: ``x-oauth-basic`` user, bare and after a listed provider prefix, beside
#: placeholders of the same shapes that render a reference (Helm values, a
#: ``printf`` of one, a file read), and placeholders whose quoted string names
#: a key, file, template or message rather than the value (``index``,
#: ``include``, ``required``, ``lookup``, ``env``, a subscript,
#: ``.Files.Get``), is empty or only a printf verb, or sits in an angle form.
H32 = "0123456789abcdef" * 2
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0."
PEM = "-----BEGIN RSA PRIVATE KEY-----\n{t}\n-----END RSA PRIVATE KEY-----"
KEY = "MIIEpAIBAAKCAQEA" + R40 + R24
SHAPES: Dict[str, Tuple[List[str], List[str], List[str]]] = {
    "aws_secret": (
        ["aws_secret_access_key = {t}", 'AWS_SECRET_ACCESS_KEY: "{t}"',
         "aws_secret_access_key='{t}'", '{"aws_secret_access_key": "{t}"}',
         "aws-secret-access-key:{t}", "export AWS_SECRET_ACCESS_KEY={t}"],
        ["x" * 40, "X" * 40],
        [R40, "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "AKIA" + "X" * 36,
         "apikey" + "x" * 34, "x" * 20 + R40[:20]],
    ),
    "aws_id": (
        ["{t}", "aws_access_key_id = {t}", '{"AccessKeyId": "{t}"}'],
        ["AKIA" + "X" * 16, "ASIA" + "X" * 16],
        ["AKIAQ3R7T2W9Y4U6P1M5", "ASIAQ3R7T2W9Y4U6P1M5", "AKIAIOSFODNN7EXAMPLE"],
    ),
    "sendgrid": (
        ["{t}", "SENDGRID_API_KEY={t}"],
        ["SG." + "x" * 22 + "." + "x" * 43, "SG." + "x" * 22 + "." + "y" * 43],
        ["SG." + R24[:22] + "." + (R40 + R24)[:43]],
    ),
    "azure_account": (
        ["DefaultEndpointsProtocol=https;AccountName=a;AccountKey={t};"
         "EndpointSuffix=core.windows.net"],
        ["x" * 86 + "=="],
        [(R40 * 3)[:86] + "=="],
    ),
    "azure_sas": (
        ["Endpoint=sb://n.servicebus.windows.net/;SharedAccessKeyName=r;"
         "SharedAccessKey={t}"],
        ["x" * 43 + "="],
        [(R40 * 2)[:43] + "="],
    ),
    "discord": (
        ["https://discord.com/api/webhooks/123456/{t}"],
        ["x" * 30],
        [R40],
    ),
    "jwt": (
        [JWT + "{t}", '{"id_token": "%s{t}"}' % JWT, "https://h/cb?jwt=%s{t}&x=1" % JWT],
        ["<signature>", "xxx"],
        ["SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "<sig<x>"],
    ),
    "basic": (
        ["Authorization: Basic {t}", 'curl -H "Authorization: Basic {t}" https://h'],
        ["xXxXxXxX"],
        ["dXNlcjpQcjBkUGFzc3cwcmQ=", "QWxhZGRpbjpvcGVuIHNlc2FtZQ=="],
    ),
    "k8s": (["k8s_secret_{t}", "K8S-SECRET-{t}"], [], [H32]),
    "apihex": (["apikey{t}", "api_key_{t}"], [], [H32]),
    "pem": (
        [PEM, "-----BEGIN PRIVATE KEY-----\n{t}",
         '{"k": "-----BEGIN PRIVATE KEY-----\\n{t}\\n-----END PRIVATE KEY-----"}'],
        ["...", "<base64 key material>", "MIIEpAIBAAKCAQEA..."],
        [KEY],
    ),
    "masked": (
        ["k8s_secret_%s+https://u:{t}@h" % H32, "k8s_secret_%s+postgres://u:{t}@db" % H32],
        ["xxx", "<token>", "${TOKEN}"],
        ["hunter2", R24, "Pr0dPassw0rd"],
    ),
    "oauth": (
        ["git clone https://{t}:x-oauth-basic@github.com/o/r.git",
         '{"url": "https:\\/\\/{t}:x-oauth-basic@github.com"}',
         "redis://{t}:x-oauth-basic@cache", "postgres://{t}:x-oauth-basic@db",
         "sqlserver://{t}:x-oauth-basic@db",
         '{"s": "clone:\\nhttps://{t}:x-oauth-basic@github.com"}'],
        ["ghp_" + "X" * 36, "<token>", "$GITHUB_TOKEN", "${TOKEN}", "", "sk-ant-api03-xxxx"],
        [H32 + "01234567", "ghp_" + R40[:36], "hunter2", "Asia$unrise", "akiaxxx",
         "GHP_xxxx", "apikey", "ghp_"],
    ),
    "renders": (
        ["https://u:{t}@h", "https://{t}:x-oauth-basic@github.com",
         "https://u:sk-{t}@h", "https://sk-{t}:x-oauth-basic@github.com"],
        ["{{token}}", "<password>", "{{.Values.pw}}", "{{.Values.pw|quote}}",
         '{{printf"%s".Values.pw}}', "<$(cat${IFS}s)>",
         '{{index.Values"pw"}}', '{{include"x.tpl".}}', '{{required"msg".Values.pw}}',
         "{{lookup('env','DB_PASSWORD')}}", '{{env"DB_PASSWORD"}}', '{{secrets["pw"]}}',
         '{{.Files.Get"secret.txt"}}', '{{index.Values(printf"%s""key")}}',
         '{{.Values.pw|default""}}', '{{""|default.Values.pw}}', '{{"%s"}}', '{{""}}',
         '<"hunter2">'],
        ['{{"hunter2"}}', '{{.Values.pw|default"s3cret"}}', '{{printf"hunter2"}}',
         "{{'hunter2'}}", "<$(echo${IFS}hunter2)>", "<`printf${IFS}hunter2`>",
         "<`cat${IFS}s`>",
         '{{default"s3cret".Values.pw}}', "{{pw|default('s3cret')}}", '{{print"hunter2"}}',
         '{{println"hunter2"}}', '{{printf"%s""hunter2"}}', '{{"hunter2"|b64enc}}',
         '{{("hunter2")}}', '{{\\"hunter2\\"}}',
         '{{required"msg".Values.pw|default"s3cret"}}', "{{`hunter2`}}",
         '<{{"hunter2"}}>'],
    ),
}  # fmt: skip


#: Shapes whose fixed part holds a credential: no text of theirs is wholly
#: placeholder, whatever its token.
SHAPES_HOLDING_A_CREDENTIAL = frozenset({"masked"})


def _shape_cells() -> Iterator[Tuple[str, str, bool]]:
    """Each shape cell's context, token and class (placeholder or not)."""
    for shape, (templates, placeholders, reals) in SHAPES.items():
        for number, template in enumerate(templates):
            for tokens, placeholder in ((placeholders, True), (reals, False)):
                for token in tokens:
                    yield f"shape:{shape}:{number}", token, placeholder


class Item(NamedTuple):
    """One generated text: its context, prefix, remainder, and the text."""

    context: str
    prefix: str
    remainder: str
    text: str

    @property
    def identity(self) -> str:
        return f"{self.context}\x1f{self.prefix}\x1f{self.remainder}"


def _cased(prefix: str) -> List[str]:
    return sorted({prefix, prefix.upper()})


def items() -> List[Item]:
    """Every generated text, in one order: by identity."""
    out = {
        Item(name, cased, rem, make(cased + rem))
        for prefix in PRE
        for cased in _cased(prefix)
        for rem in REM
        for name, make in CTX.items()
    }
    out |= {
        Item(name, "", token, template.replace("{t}", token))
        for name, template in _cells()
        for token in CELL_TOKENS
    }
    out |= {
        Item(name, "", token, shape_template(name).replace("{t}", token))
        for name, token, _ in _shape_cells()
    }
    return sorted(out, key=lambda item: item.identity)


def shape_template(context: str) -> str:
    """A shape cell's template, by its context ``shape:NAME:N``."""
    _, shape, number = context.split(":")
    return SHAPES[shape][0][int(number)]


# --- the placeholder classes ---------------------------------------------------

#: Remainders that are wholly a placeholder or filler. Every other remainder
#: (a real-shaped body, real text glued to a filler, a confusable, a control
#: character) is real.
PLACEHOLDER_REMAINDERS = frozenset(
    ["", "xxx", "xx", "x" * 12, "x" * 20, "X" * 36, "xXxX" * 6, "x" * 20 + ".yyyyyyyy",
     "x" * 20 + "==", "x" * 20 + "===", "x" * 20 + ".yyy==", "xxxx.yyyy.zzzz", "xxx.xxx",
     "xxx.zzz", "<token>", "<>", "<your token>", "<token>>", "...", "....", "..",
     "your-token", "your_key_here", "Your-token", "your-", "your_", "your-tok.en",
     "example", "exampleKey", "example-key", "Example-key", "EXAMPLE", "examples-", "$TOKEN",
     "${TOKEN}", "$token", "{{token}}", "[REDACTED]", "***", "*" * 20, "*", "redacted",
     "changeme", "todo", "placeholder", "1-" + "x" * 20, "1-<token>", "api03-" + "x" * 20,
     "api03-...", "admin01-" + "x" * 20, "oat01-<token>", "proj-" + "x" * 20,
     "ant-" + "x" * 20, "svcacct-xxxxxxxx", "xxx$TOKEN", "xxx...", "...xxx", "$ecret",
     "$PASS99", "[db_password]", "${hunter2}", "ChangeMe"]
)  # fmt: skip
#: Contexts whose fixed part holds no credential. ``twourl`` holds one on its
#: second line and ``atslash`` a literal password (``u:a@``), so a lenient
#: move there is never a placeholder's.
NO_CREDENTIAL_CONTEXTS = frozenset(CTX) - {"twourl", "atslash"}


def placeholder_class(context: str, prefix: str, remainder: str) -> bool:
    """Whether a text is wholly placeholder: its remainder a placeholder and
    its context holding no credential. A prefix is a token's public part and
    holds none by itself, so every prefix is in the class. A URL cell's token
    is its remainder; a cell holds no credential of its own. A body or a row
    is in no class."""
    if context.startswith("cell:"):
        return remainder in PLACEHOLDER_REMAINDERS
    if context.startswith("shape:"):
        shape = context.split(":")[1]
        return (
            shape not in SHAPES_HOLDING_A_CREDENTIAL and remainder in SHAPES[shape][1]
        )
    return context in NO_CREDENTIAL_CONTEXTS and remainder in PLACEHOLDER_REMAINDERS


# --- the verdict ---------------------------------------------------------------

_SHAPE_ERROR = ("Security: hardcoded credential: ", ". Replace it with a ")
_SHAPE_WARNING = (
    "Security: ",
    " is a placeholder or holds no credential (not blocking)",
)
_KEYED_ERROR = ("Security: ", " (hardcoded credential). ")
_KEYED_WARNING = ("Security: ", " (placeholder — not blocking)")


def finding(message: str, error: bool) -> Tuple[str, str]:
    """A message's finding, apart from its level: ``(kind, what)``, so an
    error and the warning for the same thing are one finding."""
    for kind, (head, tail) in (
        ("shape", _SHAPE_ERROR if error else _SHAPE_WARNING),
        ("keyed", _KEYED_ERROR if error else _KEYED_WARNING),
    ):
        if message.startswith(head) and tail in message:
            return kind, message[len(head) : message.index(tail)]
    return "other", message


def verdict(text: str) -> str:
    """The gate's finding set for ``text``: each message, ``E`` or ``W`` and a
    tab before it, sorted, one per line ("" for none)."""
    from faultmaven.modules.knowledge.domain.services import runbook_validator

    for value in vars(runbook_validator).values():  # a text's verdict is its own
        if hasattr(value, "cache_clear"):
            value.cache_clear()
    errors, warnings = runbook_validator.find_security_hazards(text)
    return "\n".join(
        sorted([f"E\t{m}" for m in errors] + [f"W\t{m}" for m in warnings])
    )


#: A shape finding's lines and type, in the three forms the gate writes them
#: (``line 4``, ``lines 4, 9 and 12``, ``lines 1, 2 and 40 more``).
_SHAPE_LINES = re.compile(
    r" on lines? (?P<lines>\d+(?:, \d+)*)(?: and (?P<last>\d+)(?P<more> more)?)?"
    r" \((?P<type>[A-Z0-9_]+)\)$"
)

#: One finding: ``(level, type, line)``. A shape finding counts once for each
#: line it names, and once at ``+N`` for the lines it counts and does not name;
#: any other finding (keyed, destructive) names no line and counts once, at
#: ``-``, its type the message.
Triple = Tuple[str, str, str]


def triples(signature: str) -> FrozenSet[Triple]:
    """A verdict's findings, by level, type and line: a move is a change in
    these (#3296 G1, ruling change 1), so a line list the gate words otherwise
    is no move."""
    out = set()
    for entry in filter(None, signature.split("\n")):
        level, _, message = entry.partition("\t")
        kind, what = finding(message, level == "E")
        shape = _SHAPE_LINES.search(what) if kind == "shape" else None
        if shape is None:
            out.add((level, f"{kind}:{what}", "-"))
            continue
        lines = shape["lines"].split(", ")
        if shape["last"]:
            lines.append(("+" if shape["more"] else "") + shape["last"])
        out.update((level, shape["type"], line) for line in lines)
    return frozenset(out)


def _errors(signature: str) -> FrozenSet[Triple]:
    return frozenset(f for f in triples(signature) if f[0] == "E")


def _truncated(signature: str) -> Dict[Tuple[str, str], Tuple[int, int]]:
    """Each shape finding the gate words with ``and N more``, by level and
    type: its last line listed and how many lines it holds."""
    out = {}
    for entry in filter(None, signature.split("\n")):
        level, _, message = entry.partition("\t")
        kind, what = finding(message, level == "E")
        shape = _SHAPE_LINES.search(what) if kind == "shape" else None
        if shape is not None and shape["more"]:
            listed = shape["lines"].split(", ")
            out[(level, shape["type"])] = (
                int(listed[-1]),
                len(listed) + int(shape["last"]),
            )
    return out


def _comparable(old: str, new: str) -> Tuple[set, set]:
    """``old``'s and ``new``'s findings, where a finding is listed in one and
    counted in the other: past the lower of their last listed lines a line is
    not compared, and a count that fell is one finding gone (``+``). The gate
    lists the first lines only, so a line added above shifts the others."""
    before, after = set(triples(old)), set(triples(new))
    cut_old, cut_new = _truncated(old), _truncated(new)
    for group in cut_old.keys() | cut_new.keys():

        def lines(side: set) -> set:
            return {f for f in side if f[:2] == group}

        def total(side: set, cut: dict) -> int:
            numbered = [f for f in lines(side) if f[2].isdigit()]
            return cut[group][1] if group in cut else len(numbered)

        counts = total(before, cut_old), total(after, cut_new)
        cutoff = min(c[group][0] for c in (cut_old, cut_new) if group in c)
        for side in (before, after):
            side -= {f for f in lines(side) if not f[2].isdigit() or int(f[2]) > cutoff}
        if counts[1] < counts[0]:
            before.add(group + ("+",))
    return before, after


#: The classes of a move (``direction``). A stage's plan names its moves by
#: class. Only ``strict`` and ``retype`` keep every credential an error;
#: ``weakened-beside-own-error`` turns one into a warning while the text keeps
#: a credential error, and ``lenient`` covers the rest.
DIRECTIONS = ("strict", "retype", "weakened-beside-own-error", "lenient")


def direction(old: str, new: str, token_lines: FrozenSet[str] = frozenset()) -> str:
    """The class of the move from ``old`` to ``new``, by finding:

    - ``strict``: no finding of ``old`` is gone, and none weakened (a warning
      that became an error is raised, not gone);
    - ``retype``: each gone finding pairs, one to one, with an added finding
      of its level on its line (a numbered line: a keyed finding has none),
      of a type ``old`` had on that line at no level;
    - ``weakened-beside-own-error`` (#3296 G2c): each gone finding is an error
      that reappears as a warning of its type and line, none on a line the
      text's token is written on (``token_lines``), and an error on one of
      those lines stays unchanged: the token's own credential is still
      refused (Fable's ruling on PR #3357's delta, change 1). A body or a row
      has no token, so no move of one is in this class;
    - ``lenient``: anything else gone, or an error's line gaining a warning
      of its type (one of two detections there became a placeholder's).
    """
    before, after = _comparable(old, new)
    added = after - before
    gone = {f for f in before - after if not (f[0] == "W" and ("E",) + f[1:] in after)}
    weakened = any(
        f[0] == "W" and ("E",) + f[1:] in before and ("E",) + f[1:] in after
        for f in added
    )
    if weakened:
        return "lenient"
    if not gone:
        return "strict"
    if _retyped(gone, added, before):
        return "retype"
    kept = any(f[0] == "E" and f[2] in token_lines for f in before & after)
    if kept and all(
        f[0] == "E" and f[2] not in token_lines and ("W",) + f[1:] in added
        for f in gone
    ):
        return "weakened-beside-own-error"
    return "lenient"


def _retyped(gone: set, added: set, before: set) -> bool:
    """Whether ``gone`` pairs one to one with findings of ``added`` of the
    same level and numbered line, each of a type ``before`` lacks there."""
    free = set(added)
    for level, _, line in sorted(gone):
        if not line.isdigit():
            return False
        types_there = {f[1] for f in before if f[2] == line}
        match = next(
            (
                a
                for a in sorted(free)
                if a[0] == level and a[2] == line and a[1] not in types_there
            ),
            None,
        )
        if match is None:
            return False
        free.discard(match)
    return True


def _judge(texts: List[str]) -> List[str]:
    return [verdict(text) for text in texts]


def judge(texts: List[str], jobs: int = 4) -> List[str]:
    """``verdict`` of each text, in order, over ``jobs`` processes."""
    if jobs <= 1 or len(texts) < 1000:
        return _judge(texts)
    with Pool(jobs) as pool:
        parts = pool.map(_judge, [texts[i::jobs] for i in range(jobs)])
    out: List[str] = [""] * len(texts)
    for i, part in enumerate(parts):
        out[i::jobs] = part
    return out


def bodies() -> Dict[str, str]:
    """Each shipped runbook body, by its path under ``runbooks/``."""
    return {
        path.relative_to(BODIES).as_posix(): path.read_text()
        for path in sorted(BODIES.rglob("*.md"))
    }


def rows() -> Dict[str, str]:
    """#3295's rows and #3303's, by list name and index."""
    lists = {**rows_3293.ROWS, **rows_3303.ROWS}
    assert len(lists) == len(rows_3293.ROWS) + len(rows_3303.ROWS), "a name twice"
    return {
        f"{name}[{i}]": text
        for name, texts in lists.items()
        for i, text in enumerate(texts)
    }


# --- the baseline --------------------------------------------------------------


def name(identity: str) -> str:
    """The name ``--accept`` gives a move: 16 hex digits of its identity's
    sha256, unique over every identity (``test_every_name_is_unique``)."""
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def digest(generated: List[Item]) -> str:
    """The ordered texts' digest: an entry swapped or edited changes it."""
    sha = hashlib.sha256()
    for item in generated:
        sha.update(f"{item.identity}\x1e{item.text}\x1d".encode())
    return sha.hexdigest()


def encode(verdicts: List[str], table: List[str]) -> str:
    index = {signature: i for i, signature in enumerate(table)}
    assert len(table) < 256, "one byte a verdict"
    data = bytes(index[signature] for signature in verdicts)
    return base64.b64encode(zlib.compress(data, 9)).decode()


def decode(encoded: str, table: List[str]) -> List[str]:
    return [table[i] for i in zlib.decompress(base64.b64decode(encoded))]


def group(context: str) -> str:
    """A context's group in the counts: itself, or a URL cell's shape and
    separator (``cell:database:sep3``)."""
    return ":".join(context.split(":")[:3]) if context.startswith("cell:") else context


def per_context(generated: List[Item], verdicts: List[str], table: List[str]) -> dict:
    """For each context group, how many of its texts take each verdict (by
    index): what a review reads."""
    index = {signature: i for i, signature in enumerate(table)}
    counts: Dict[str, Dict[str, int]] = {}
    for item, signature in zip(generated, verdicts):
        slot = counts.setdefault(group(item.context), {})
        key = str(index[signature])
        slot[key] = slot.get(key, 0) + 1
    return counts


#: Prints the source file of each ``faultmaven`` module that importing the
#: gate loads, in a fresh interpreter: never the caller's ``sys.modules``,
#: which holds whatever else it imported.
_LOADED = (
    "import sys\n"
    "import faultmaven.modules.knowledge.domain.services.runbook_validator\n"
    "for name, module in sorted(sys.modules.items()):\n"
    "    path = getattr(module, '__file__', None)\n"
    "    if path and (name == 'faultmaven' or name.startswith('faultmaven.')):\n"
    "        print(path)\n"
)


def gate_files() -> List[str]:
    """Every ``faultmaven`` source file the gate loads, relative to the
    repository, sorted."""
    done = subprocess.run(
        [sys.executable, "-c", _LOADED],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        check=True,
    )
    paths = {pathlib.Path(line).resolve() for line in done.stdout.split()}
    return sorted(path.relative_to(REPO).as_posix() for path in paths)


def gate_source() -> str:
    """The digest of every ``faultmaven`` source file the gate loads: their
    sorted paths, relative to the repository, and their bytes."""
    sha = hashlib.sha256()
    for path in gate_files():
        sha.update(f"{path}\x1e".encode())
        sha.update((REPO / path).read_bytes() + b"\x1d")
    return sha.hexdigest()


def reading(generated: List[Item], jobs: int = 4) -> dict:
    """The working tree's gate on every text: the baseline's reading."""
    verdicts = judge([item.text for item in generated], jobs)
    named = {
        f"{kind}:{key}@{name(text)}": text
        for kind, texts in (("body", bodies()), ("row", rows()))
        for key, text in texts.items()
    }
    fixed = dict(zip(named, judge(list(named.values()), 1)))
    table = sorted(set(verdicts) | set(fixed.values()))
    return {
        "texts": len(generated),
        "digest": digest(generated),
        "gate_source": gate_source(),
        "signatures": table,
        "verdicts": encode(verdicts, table),
        "per_context": per_context(generated, verdicts, table),
        "fixed": {k: table.index(v) for k, v in sorted(fixed.items())},
    }


def _by_identity(generated: List[Item], data: dict) -> Dict[str, str]:
    """A reading's verdict of each text, by identity, bodies and rows too."""
    table = data["signatures"]
    out = dict(
        zip((item.identity for item in generated), decode(data["verdicts"], table))
    )
    out.update({k: table[v] for k, v in data["fixed"].items()})
    return out


class Move(NamedTuple):
    """A text whose verdict changed. ``placeholder``: a lenient move on it may
    be named, because the text is wholly in the placeholder classes and the
    gate gave it no error before (a prefix and a placeholder remainder can be
    a literal password the gate refuses: ``postgres://app:apikey@db``)."""

    identity: str
    old: str
    new: str
    direction: str
    placeholder: bool


def moves(
    old: Dict[str, str],
    new: Dict[str, str],
    classes: Dict[str, bool],
    lines: Optional[Dict[str, FrozenSet[str]]] = None,
) -> List[Move]:
    """Each identity in both readings whose verdict changed; ``lines``: each
    generated text's token lines (``token_lines``)."""
    lines = lines or {}
    return [
        Move(
            key,
            old[key],
            new[key],
            direction(old[key], new[key], lines.get(key, frozenset())),
            classes.get(key, False) and not _errors(old[key]),
        )
        for key in sorted(old.keys() & new.keys())
        if triples(old[key]) != triples(new[key])
    ]


class UsageError(Exception):
    """A name given to ``capture`` that is malformed or matches nothing."""


#: A reason that cites a posted ruling: a comment's URL anchor or its id.
RULING = re.compile(r"\bissuecomment-\d{9,}|\bcomment \d{9,}")


class Selector(NamedTuple):
    """``CLASS:GLOB=REASON``: every move of direction ``CLASS`` on a generated
    text whose context (its identity's first field) matches ``GLOB``
    (``fnmatch``). A stage's plan names its moves by class; a body's or a row's
    move is taken by its name only, so the record holds its identity."""

    direction: str
    glob: str
    reason: str

    def matches(self, move: Move) -> bool:
        if "\x1f" not in move.identity:
            return False  # a body or a row
        context = move.identity.split("\x1f")[0]
        return move.direction == self.direction and fnmatch.fnmatchcase(
            context, self.glob
        )


class Names(NamedTuple):
    """What ``--accept`` gives ``capture``: moves by name, and by selector."""

    names: Dict[str, str]
    selectors: List[Selector]


def named(values: List[str]) -> Names:
    """Each ``--accept`` value: ``NAME=REASON`` or ``CLASS:GLOB=REASON``. A
    value without ``=``, a reason, or a known class is a usage error."""
    names, selectors = {}, []
    for value in values:
        key, _, reason = value.partition("=")
        key, reason = key.strip(), reason.strip()
        if not key or not reason:
            raise UsageError(
                f"--accept takes NAME=REASON or CLASS:GLOB=REASON, a non-empty "
                f"reason: {value!r}"
            )
        if ":" not in key:
            if names.get(key, reason) != reason:
                raise UsageError(f"--accept names {key} twice, with two reasons")
            names[key] = reason
            continue
        cls, _, glob = key.partition(":")
        if cls not in DIRECTIONS or not glob:
            raise UsageError(f"--accept: no class {cls!r} or no glob: {value!r}")
        selectors.append(Selector(cls, glob, reason))
    return Names(names, selectors)


def accept_file(path: str) -> List[str]:
    """``--accept-file``: one ``--accept`` value a line; blank lines and lines
    starting ``#`` are skipped."""
    lines = pathlib.Path(path).read_text().splitlines()
    stripped = (line.strip() for line in lines)
    return [line for line in stripped if line and not line.startswith("#")]


def _names_digest(names: List[str]) -> str:
    return hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()


def gate(
    found: List[Move],
    names: Names,
    added: int,
    removed: int,
    product_changed: bool,
) -> Tuple[dict, List[str]]:
    """(the ``accepted`` record, the refusals). A move is accepted by its name
    (``name``) or, failing that, by the first selector that matches it; any
    other move is refused. A lenient move that is not a placeholder's
    (``Move.placeholder``) is refused unless the reason that accepts it cites
    a posted ruling (``RULING``): the tool records the owner's ruling, it
    never makes one. Any text added or removed while ``product_changed`` is
    refused. A name or a selector matching no move is a ``UsageError``."""
    by_name = {name(m.identity): m for m in found}
    assert len(by_name) == len(found), "two moves share a name"
    unused = set(names.names) - set(by_name)
    if unused:
        raise UsageError(f"--accept names no move: {sorted(unused)}")
    refused, accepted = [], {}
    taken: Dict[int, List[Move]] = {i: [] for i in range(len(names.selectors))}
    tried = set()  # the selectors that took or were refused a move
    hit = {
        i
        for i, selector in enumerate(names.selectors)
        if any(selector.matches(m) for m in found)
    }
    for key, move in sorted(by_name.items()):
        where = move.identity.replace("\x1f", " | ")
        reason, slot = names.names.get(key), None
        if reason is None:
            slot = next(
                (i for i, s in enumerate(names.selectors) if s.matches(move)), None
            )
            reason = None if slot is None else names.selectors[slot].reason
            tried.add(slot)
        if reason is None:
            refused.append(f"{key} {where}: {move.direction} move not named")
        elif (
            move.direction == "lenient"
            and not move.placeholder
            and not RULING.search(reason)
        ):
            refused.append(
                f"{key} {where}: FAIL: lenient move on a real credential: "
                "its reason cites no posted ruling (owner ruling required)"
            )
        elif slot is not None:
            taken[slot].append(move)
        else:
            accepted[key] = {
                "identity": where,
                "direction": move.direction,
                "reason": reason,
            }
    for i, selector in enumerate(names.selectors):
        if i not in hit:
            raise UsageError(f"--accept selector matches no move: {selector}")
        if i not in tried:
            raise UsageError(
                f"--accept selector takes no move: each it matches is taken by a "
                f"name or an earlier selector: {selector}"
            )
        if not taken[i]:
            continue  # its moves are refused above
        accepted[f"{selector.direction}:{selector.glob}"] = {
            "order": i,
            "direction": selector.direction,
            "reason": selector.reason,
            "moves": len(taken[i]),
            "real": sum(not m.placeholder for m in taken[i]),
            "names": _names_digest([name(m.identity) for m in taken[i]]),
        }
    if (added or removed) and product_changed:
        refused.append(
            f"{added} texts added, {removed} removed while faultmaven/ differs from "
            "origin/main: capture an extension on its own"
        )
    return accepted, refused


# --- the commands --------------------------------------------------------------


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], capture_output=True, text=True
    )


def _dump(data: dict) -> str:
    return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def token_lines(generated: List[Item]) -> Dict[str, FrozenSet[str]]:
    """Each generated text's token lines: every line the token (its prefix and
    remainder) is written on, numbered as the gate numbers them, read from
    its context's own template."""
    templates = dict(_cells())
    out = {}
    for item in generated:
        token = item.prefix + item.remainder
        marked = "\x01" + token + "\x01"
        if item.context.startswith("shape:"):
            text = shape_template(item.context).replace("{t}", marked)
        elif item.context.startswith("cell:"):
            text = templates[item.context].replace("{t}", marked)
        else:
            text = CTX[item.context](marked)
        first = text.count("\n", 0, text.index("\x01")) + 1
        lines = range(first, first + token.count("\n") + 1)
        out[item.identity] = frozenset(str(n) for n in lines)
    return out


def _classes(generated: List[Item]) -> Dict[str, bool]:
    return {
        item.identity: placeholder_class(item.context, item.prefix, item.remainder)
        for item in generated
    }


def capture(names: Names, jobs: int = 4, out: pathlib.Path = BASELINE) -> int:
    """Judge every text and settle it against ``origin/main``'s baseline."""
    if _git("merge-base", "--is-ancestor", "origin/main", "HEAD").returncode:
        print("origin/main is not an ancestor of HEAD: fetch and merge it first")
        return 1
    base = _git("log", "-1", "--format=%H %s", "origin/main").stdout.strip()
    product_changed = bool(
        _git("diff", "--quiet", "origin/main", "--", "faultmaven/").returncode
    )
    generated = items()
    new = reading(generated, jobs)
    committed = _git("show", f"origin/main:{BASELINE.relative_to(REPO).as_posix()}")
    if committed.returncode:  # the first capture
        if product_changed or names.names or names.selectors:
            print(
                "origin/main holds no baseline: capture one with faultmaven/ unchanged"
            )
            return 1
        out.write_text(_dump({"base": base, "accepted": {}, **new}))
        print(f"captured {len(generated)} texts (first baseline) against {base}")
        return 0
    old = json.loads(committed.stdout)
    tool_changed = bool(_git("diff", "--quiet", "origin/main", "--", *TOOL).returncode)
    if (old["digest"] != new["digest"] or tool_changed) and product_changed:
        print(
            "refused: the generator or the tool changed while faultmaven/ differs "
            "from origin/main"
        )
        print("nothing written: capture an extension on its own")
        return 1
    old_by_identity = _old_by_identity(
        old, generated, lambda: generator_at("origin/main")
    )
    if old_by_identity is None:
        print(f"refused: {NO_BASE_GENERATOR}")
        print("nothing written")
        return 1
    new_by_identity = _by_identity(generated, new)
    added = len(new_by_identity.keys() - old_by_identity.keys())
    removed = len(old_by_identity.keys() - new_by_identity.keys())
    found = moves(
        old_by_identity, new_by_identity, _classes(generated), token_lines(generated)
    )
    accepted, refused = gate(found, names, added, removed, product_changed)
    for line in refused:
        print(f"refused: {line}")
    if refused:
        print("nothing written")
        return 1
    out.write_text(_dump({"base": base, "accepted": accepted, **new}))
    print(
        f"captured {len(generated)} texts against {base}: {added} new, {removed} removed"
    )
    return 0


def generator_at(ref: str) -> Optional[List[Item]]:
    """The texts this tool's copy at ``ref`` generates (its ``items``), or None
    when that copy cannot be read or run (#3366). Only its ``items`` is used,
    and only once ``capture`` or ``settled`` has refused a generator change
    beside ``faultmaven/``. Its imports resolve to this working tree (the
    ``rows`` modules included), so the copy is trusted only through its
    digest: ``_old_by_identity`` uses it when it reproduces the stored one."""
    path = "tests/eval/runbook_gate/direction_fuzz.py"
    shown = _git("show", f"{ref}:{path}")
    if shown.returncode:
        return None
    module = types.ModuleType("direction_fuzz_at_base")
    module.__file__ = str(REPO / path)
    saved = list(sys.path)
    try:
        exec(compile(shown.stdout, f"{ref}:{path}", "exec"), module.__dict__)
        return list(module.items())
    except Exception as error:  # the old copy's failure is reported, not raised
        print(f"the generator at {ref} cannot be run: {error!r}")
        return None
    finally:
        sys.path[:] = saved


def _old_by_identity(
    old: dict,
    generated: List[Item],
    older: Callable[[], Optional[List[Item]]] = lambda: None,
) -> Optional[Dict[str, str]]:
    """``old``'s verdicts by identity: its bodies and rows, and its generated
    texts. Read on this generator (its digest matches), every text is one of
    this generator's. Read on another, ``older()`` (that generator's texts,
    called only then) must reproduce its digest: each verdict then gets its
    identity, and a text this generator still holds unchanged is compared like
    any other (#3366); one it dropped or rewrote is removed. None when it
    cannot: no move would be compared, so the caller refuses."""
    table = old["signatures"]
    out = {k: table[v] for k, v in old["fixed"].items()}
    verdicts = decode(old["verdicts"], table)
    if old["digest"] == digest(generated):
        out.update(zip((i.identity for i in generated), verdicts))
        return out
    base_items = older()
    if base_items is None or old["digest"] != digest(base_items):
        return None
    texts = {item.identity: item.text for item in generated}
    for item, verdict in zip(base_items, verdicts):
        kept = texts.get(item.identity) == item.text
        out[item.identity if kept else f"old\x1f{item.identity}"] = verdict
    return out


#: Why a generator change cannot be settled when ``_old_by_identity`` is None.
NO_BASE_GENERATOR = (
    "the base's generator cannot reproduce its baseline, so no shared text "
    "could be compared: capture against a base whose tool runs"
)


def diff(jobs: int = 4, path: pathlib.Path = BASELINE) -> int:
    """Print every move of the working tree's gate against ``path``."""
    generated = items()
    old = json.loads(path.read_text())
    if old["digest"] != digest(generated):
        print("the generator changed since the baseline: capture it first")
        return 1
    new = reading(generated, jobs)
    found = moves(
        _by_identity(generated, old),
        _by_identity(generated, new),
        _classes(generated),
        token_lines(generated),
    )
    for move in found:
        where = move.identity.replace("\x1f", " | ")
        print(
            f"{name(move.identity)} {move.direction}{'' if move.placeholder else ' (real)'}: {where}"
        )
    print(
        f"{len(found)} moves in {len(generated)} texts and {len(old['fixed'])} bodies and rows"
    )
    return 1 if found else 0


def settled(
    base: dict,
    head: dict,
    generated: List[Item],
    product_changed: bool,
    tool_changed: bool,
    base_generated: Callable[[], Optional[List[Item]]] = lambda: None,
) -> List[str]:
    """Why ``head`` (a baseline) is not what ``capture`` writes over ``base``
    (the baseline on the change's base), the change touching ``faultmaven/``
    (``product_changed``) and the tool (``tool_changed``) or not: each move
    between the two readings must be in ``head``'s ``accepted`` as
    ``capture`` records it (direction, reason, a selector's order, count and
    names), a lenient move that is not a placeholder's must cite a posted
    ruling, and the generator or the tool changes only in a change that
    leaves ``faultmaven/`` alone. A base read on another generator is compared
    through ``base_generated()``, the base's own texts, and refused when they
    do not reproduce its digest (#3366). Empty when it is. Stated limit, as for
    ``capture``: a reason is taken as citing a ruling by its form
    (``RULING``), not by looking the comment up."""
    if head["digest"] != digest(generated):
        return ["the baseline was not read on this generator: capture it"]
    if (base["digest"] != head["digest"] or tool_changed) and product_changed:
        return ["the generator or the tool changed beside faultmaven/: capture apart"]
    old_by_identity = _old_by_identity(base, generated, base_generated)
    if old_by_identity is None:
        return [NO_BASE_GENERATOR]
    new_by_identity = _by_identity(generated, head)
    added = len(new_by_identity.keys() - old_by_identity.keys())
    removed = len(old_by_identity.keys() - new_by_identity.keys())
    found = moves(
        old_by_identity, new_by_identity, _classes(generated), token_lines(generated)
    )
    names, selectors = {}, []
    unordered = [
        key
        for key, record in head["accepted"].items()
        if "identity" not in record and type(record.get("order")) is not int
    ]
    if unordered:
        return [f"a selector record holds no order: {unordered}: capture it"]
    ordered = sorted(
        (record["order"], key, record)
        for key, record in head["accepted"].items()
        if "identity" not in record
    )
    for key, record in head["accepted"].items():
        if "identity" in record:
            names[key] = record["reason"]
    for _, key, record in ordered:
        glob = key.partition(":")[2]
        selectors.append(Selector(record["direction"], glob, record["reason"]))
    try:
        accepted, refused = gate(
            found, Names(names, selectors), added, removed, product_changed
        )
    except UsageError as error:
        return [str(error)]
    if not refused and accepted != head["accepted"]:
        refused.append(
            "its accepted record is not what capture writes for its moves: capture it"
        )
    return refused


def must_judge(changed: Optional[List[str]], gate: List[str]) -> bool:
    """Whether CI re-judges every text: the change touches a file the gate
    loads or the tool's own directory, or there is no base to diff against
    (None: ``ci`` refuses a known base whose diff cannot be read)."""
    if changed is None:
        return True
    return any(
        path in gate or path.startswith("tests/eval/runbook_gate/") for path in changed
    )


def _base() -> Optional[str]:
    """The CI run's base (a pull request's, or a merge-queue group's), fetched,
    or None where there is none."""
    base = os.environ.get("PR_BASE") or os.environ.get("MQ_BASE")
    if os.environ.get("EVENT_NAME") not in ("pull_request", "merge_group") or not base:
        return None
    if _git("cat-file", "-e", f"{base}^{{commit}}").returncode:
        _git("fetch", "--no-tags", "--depth=1", "origin", base)
    return base


def _changed(base: Optional[str]) -> Optional[List[str]]:
    """The CI run's changed files against ``base``, or None where there is
    none or it cannot be read."""
    if base is None:
        return None
    done = _git("diff", "--name-only", "--no-renames", base, "HEAD")
    return done.stdout.split() if done.returncode == 0 else None


def ci(jobs: int) -> int:
    """CI's check (#3296 G1, Fable's ruling 3): a change that touches a file
    the gate loads, or this tool, re-judges every text against the committed
    baseline, so a ``gate_source`` copied in without a capture cannot pass;
    any other change relies on ``gate_source`` (the unit test). A known base
    whose diff cannot be read refuses: re-run it.

    On a pull request, a change to the baseline is first checked against the
    base's (``settled``, #3296 G2a): every move between the two is accepted
    as ``capture`` records it. Not in a merge group, whose base can hold
    other changes ahead of this one: there a second capture conflicts in the
    baseline's one-line ``verdicts``, and a gate change under a stale
    baseline still fails ``gate_source`` and the full ``diff``. Stated limit:
    a pull request's base that moved since its event can only add files to
    the diff, which refuses, never passes."""
    base = _base()
    changed = _changed(base)
    path = BASELINE.relative_to(REPO).as_posix()
    if base is not None and changed is None:
        print(
            f"refused: the change's diff against its base {base} cannot be read: "
            "re-run"
        )
        return 1
    pull_request = os.environ.get("EVENT_NAME") == "pull_request"
    if pull_request and changed is not None and path in changed:
        committed = _git("show", f"{base}:{path}")
        if (
            committed.returncode
            and not _git("cat-file", "-e", f"{base}:{path}").returncode
        ):
            print(
                f"refused: the base's baseline cannot be read, re-run: "
                f"{committed.stderr}"
            )
            return 1
        if committed.returncode == 0:
            refused = settled(
                json.loads(committed.stdout),
                json.loads(BASELINE.read_text()),
                items(),
                any(p.startswith("faultmaven/") for p in changed),
                any(p in TOOL for p in changed),
                lambda: generator_at(base),
            )
            for line in refused:
                print(f"refused: the baseline against the base's: {line}")
            if refused:
                return 1
    if not must_judge(changed, gate_files()):
        print("the gate and the tool are unchanged: gate_source covers this change")
        return 0
    print("the gate or the tool changed, or the diff is unknown: judging every text")
    return diff(jobs)


def arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("capture", help="write the baseline")
    capture_parser.add_argument("--accept", nargs="*", action="extend", default=[])
    capture_parser.add_argument("--accept-file", action="append", default=[])
    diff_parser = commands.add_parser("diff", help="compare with the baseline")
    ci_parser = commands.add_parser("ci", help="CI: diff when the gate changed")
    for sub in (capture_parser, diff_parser, ci_parser):
        sub.add_argument("-j", "--jobs", type=int, default=4)
    return parser.parse_args(argv)


def main() -> int:
    args = arguments()
    if args.command == "capture":
        try:
            values = list(args.accept)
            for path in args.accept_file:
                values += accept_file(path)
            return capture(named(values), args.jobs)
        except UsageError as error:
            print(error)
            return 2
    if args.command == "ci":
        return ci(args.jobs)
    return diff(args.jobs)


if __name__ == "__main__":
    sys.exit(main())
