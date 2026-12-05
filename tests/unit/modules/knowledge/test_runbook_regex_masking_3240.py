"""#3240: a credential URL whose raw userinfo is a masking regex (a ``sed``
that masks connection strings, a ``grep`` for them) holds no credential: a
warning, never a block.

The rule (``_masks``, ``_escapes_its_url``, ``_holds_a_real_url``) is
narrow. The userinfo of the URL the shape reads raw at the span's start
(``main``'s own reading, not what #3229's view glues on) is ``USER:PASS`` or ``:PASS``, PASS made only of
``[^C]+``/``[^C]*`` (C one to four of ``@:/``), ``.*``/``.+`` (each optionally
lazy), ``\\1``-``\\9``, or one of these in a group; USER the same or a plain
name. The exemption holds only if no URL window of the text (from each
``://``, in any JSON spelling, through the next whitespace or ``://``'s colon,
read under a stand-in scheme) holds a credential, and no window of the
regex's own URL holds a backslash but a backreference or a separator spelled
with one. A window written with a backslash is also read JSON-decoded, and
then holds no credential, no backslash outside ``\\s \\S \\d \\w \\.`` and
``\\1``-``\\9`` (decoding takes the JSON escapes), and no ``%3A``/``%40``/
``%2F`` (#3279): a glued scheme can hide a URL the regex was all ``main``
blocked by.

The property, against ``main`` (``_on_main``): a text ``main`` passes never
blocks, and one ``main`` blocks warns only if its blocking span's own URL is a
masking regex and no URL in it is one ``main`` would block standing alone."""

from __future__ import annotations

import itertools
import json
import random
import re
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Tuple

import pytest

from faultmaven.modules.knowledge.domain.services import runbook_validator as rv
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]

B = "\\"
Q = '"'
PW = "S3cretPw9"


@contextmanager
def _on_main() -> Iterator[None]:
    """``main``: no URL masks with a regex, and so nothing else changes."""
    saved = rv._masks
    rv._masks = lambda *_: False
    try:
        yield
    finally:
        rv._masks = saved


def _blocks(text: str) -> bool:
    return bool(find_security_hazards(text)[0])


def _main_blocks(text: str) -> bool:
    with _on_main():
        return _blocks(text)


def _json_sed(script: str) -> str:
    """A sed quoted with ``\\"`` in a JSON string, which the scan decodes."""
    return '{"c":"sed ' + B + Q + "s|" + script + "|g" + B + Q + ' f"}'


def _body(line: str) -> str:
    return f"# Mask credentials\n\nRun:\n\n```bash\n{line}\n```\n"


def test_the_main_oracle_gives_mains_verdicts():
    """The oracle is ``main``: it refuses the issue's sed, as #3229's view
    glues the replacement URL on; it refuses a placeholder swallowing a real
    URL; it passes the compact config."""
    assert _main_blocks(_body(MASKING[0]))
    assert _main_blocks(_body(SWALLOWED[-1]))
    assert not _main_blocks(_body(CONFIGS[-1]))
    assert not _blocks(_body(MASKING[0]))


# --- P2: masking regexes are warnings; a real password past one is refused ---

MASKING = [
    "sed -E 's|postgres://([^:]+):([^@]+)@|postgres://" + B + "1:***@|g' app.log",
    "sed -E 's|redis://:[^@]*@|redis://:***@|' app.log",
    "grep -E 'postgres://[^:@/]+:[^@]+@' app.log",
    "grep -oE 'mysql://[^:]+:[^@]+@[^/]+/prod' app.log",
    "sed -E 's|mysql://([^:]+):(.*)@|mysql://" + B + "1:REDACTED@|' app.log",
    "perl -pe 's|postgres://.*?:.*?@|postgres://***@|' app.log",
    "sed -E 's#redis://[^:]+:[^@]+@#redis://***@#' app.log",
    "sed -E 's|amqp://" + B + "1:([^@/]+)@|amqp://***@|' app.log",
    "re.sub(r'redis://:(.*)@', 'redis://:***@', line)",
    # The issue's sed inside a shell string that holds ``\"`` (#3237).
    'sh -c "sed -E '
    + "'s|postgres://([^:]+):([^@]+)@|postgres://"
    + B
    + "1:***@|g' app.log | grep "
    + B
    + '"ERROR'
    + B
    + '""',
    # The accepted trade: a user that is a token, beside a regex password.
    "psql postgres://S3cretUs3rT0ken:.*@db",
]


@pytest.mark.parametrize("line", MASKING)
def test_a_masking_regex_is_a_warning_never_a_block(line):
    errors, warnings = find_security_hazards(_body(line))
    assert errors == []
    assert warnings


#: A real password the regex URL swallows (its host takes the next
#: ``scheme:``), raw, half-escaped, behind a backslash, holding ``//``, down a
#: chain; with an empty host (``@://``, delta 1's review); and the same past a
#: placeholder URL, which ``main``'s view (#3229) reads.
SWALLOWED = [
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + "@db|g' f",
    "sed -E 's|postgres://([^:]+):([^@]+)@|postgres://" + B + "1:hunter2pw@|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa//" + PW + "@db|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + "//@db|g' f",
    "sed 's|https://[^:]+:[^@]+@|https:/" + B + "/admin:" + PW + "@h|g' f",
    _json_sed("https://[^:]+:[^@]+@|https:/" + B + "/admin:" + PW + "@h"),
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + B + "u0040h|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://[^:]+:[^@]+@|postgres://admin:"
    + PW
    + "@h|' f",
    "sed 's|redis://:[^@]*@redis://:" + PW + "@h|' f",
    "sed 's|postgres://[^:]+:[^@]+@-https://u:" + PW + "@h|g' f",
    "sed 's|redis://:[^@]*@h" + B + "1https://u:" + PW + "@h|g' f",
    _json_sed("redis://:[^@]*@-https://[^:]+:[^@]+@-https://u:" + PW + "@h"),
    "sed 's|postgres://[^:]+:[^@]+@|https://admin:" + PW + "@://x|' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + "@://x|' f",
    _json_sed("postgres://[^:]+:[^@]+@|https://admin:" + PW + "@://x"),
    '{"o":"{'
    + B
    + Q
    + "c"
    + B
    + Q
    + ":"
    + B
    + Q
    + "sed "
    + B * 3
    + Q
    + "s|postgres://[^:]+:[^@]+@|https://admin:"
    + PW
    + "@://x|g"
    + B * 3
    + Q
    + " f"
    + B
    + Q
    + '}"}',
    # A separator spelled with a backslash inside the password (delta 1, F2).
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa:" + B + "/" + B + "/ss@db|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa" + B + "u003a//ss@db|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa:"
    + B
    + "u002f"
    + B
    + "u002fss@db|g' f",
    "sed 's|postgres://u:***@|postgres://admin:" + PW + "@h|g' f",
]


@pytest.mark.parametrize("line", SWALLOWED)
def test_a_real_password_past_a_regex_or_placeholder_is_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: A URL whose scheme is glued on (``-``, ``.``, ``+``, a digit), which the
#: shapes do not see, beside a masking regex: ``main`` blocked it through the
#: regex alone, so it stays a block, on the regex's line or the next, raw or
#: JSON-escaped (F1 of the review).
GLUED = [
    line
    for glue in ("-", ".", "+", "1")
    for line in (
        "sed 's|postgres://[^:]+:[^@]+@|https://h/"
        + glue
        + "https://admin:"
        + PW
        + "@h|g' f",
        MASKING[0] + " && curl -s " + glue + "https://admin:" + PW + "@h/x",
        MASKING[0] + "\ncurl -s " + glue + "https://admin:" + PW + "@h/x",
        MASKING[2]
        + '\n{"c":"'
        + glue
        + "https:"
        + B
        + "/"
        + B
        + "/admin:"
        + PW
        + '@h"}',
    )
]


@pytest.mark.parametrize("line", GLUED)
def test_a_glued_url_beside_a_masking_regex_is_refused(line):
    assert _main_blocks(_body(line))
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: Compact JSON configs with no masking regex: a user-only or placeholder URL
#: whose host runs on through the next field's ``scheme:``, a backslash or a
#: ``host:port/path@`` after it. Each keeps ``main``'s verdict (delta 1, F3).
CONFIGS = [
    '{"database_url":"postgres://app' + userinfo + '@db:5432","health":'
    '"http://localhost:8080/health","log_dir":"C:' + B + B + 'logs"}'
    for userinfo in ("", ":<DB_PASSWORD>")
] + [
    # A ``host:port/path@`` is no userinfo (delta 1, F3).
    '{"database_url":"postgres://app@db:5432","api":"http://localhost:8080/users/@me"}',
    '{"database_url":"postgres://app@db:5432","registry":'
    '"https://registry.npmjs.org/@scope/pkg"}',
]


@pytest.mark.parametrize("config", CONFIGS)
def test_a_config_keeps_mains_verdict(config):
    assert find_security_hazards(_body(config))[0] == []
    assert not _main_blocks(_body(config))


#: The stated limit: a userinfo no shape reads raw standing alone (split by
#: ``://`` or whitespace, or with no host) warns after a masking regex, as it
#: does alone on ``main``, which blocked these through the regex span only.
UNREAD = [
    (
        "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa://ss@db|g' f",
        "echo postgres://admin:pa://ss@db",
    ),
    (
        "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa ss@db|g' f",
        "echo postgres://admin:pa ss@db",
    ),
    (
        "grep -E 'postgres://[^:]+:[^@]+@' f; echo postgres://admin:" + PW + "@ x",
        "echo postgres://admin:" + PW + "@ x",
    ),
]


@pytest.mark.parametrize("line, alone", UNREAD)
def test_a_userinfo_no_shape_reads_alone_warns_after_a_masking_regex(line, alone):
    assert _main_blocks(_body(line)) and not _main_blocks(_body(alone))
    errors, warnings = find_security_hazards(_body(line))
    assert errors == [] and warnings


#: Passwords that look like a regex and are not one by the grammar: a literal
#: beside a token, a bracketed word in any script, a class that is not ``[^``
#: over ``@:/``, a group of a literal. Each a block, as on main.
LOOK_ALIKES = [
    "app:p@ss(w0rd)",
    "app:[hunter2]x",
    "app:S3cr3t!(x)",
    "app:a.b+c",
    "app:Pa$$[w0rd]+",
    "app:[hunter2]+",
    "app:(secret)+",
    "app:.*x",
    "us[er:pa]ss",
    "app:[^@]+hunter2",
    "app:[^hunter2]+",
    "app:[^pw]+",
    "app:[^пароль]+",
    "app:[0-9密码]+",
    "app:[^@‍]+",
    "app:[^@́]+",
    "app:[^@]{8}",
    "app:" + B + "u0040[^@]+",
]


@pytest.mark.parametrize("scheme", ["postgres", "redis", "https"])
@pytest.mark.parametrize("userinfo", LOOK_ALIKES)
def test_a_password_look_alike_is_refused(scheme, userinfo):
    errors, _warnings = find_security_hazards(
        _body(f"export URL={scheme}://{userinfo}@db/x")
    )
    assert errors


# --- P4: the stated limits stay blocks ----------------------------------------


#: Masking forms outside the grammar, refused as on main: a BRE group, a class
#: that is not ``[^`` over ``@:/`` (``[a-z]+``, ``\S+``, ``\w+``), an escaped
#: host dot, a URL inside a group (its span runs into the replacement),
#: ``\K`` with a lookahead, and every escaped spelling: ``\/\/``, ``\\1``, a
#: non-ASCII class.
LIMITS = [
    "sed 's|postgres://" + B + "([^:]*" + B + "):[^@]*@|postgres://" + B + "1:***@|' f",
    "grep -E 'postgres://[a-z]+:[^@]+@' f",
    "grep -E 'postgres://u:[a-z]+@' f",
    "grep -E 'postgres://" + B + "S+:" + B + "S+@' f",
    "grep -E 'postgres://" + B + "w+:" + B + "w+@' f",
    "grep -E 'postgres://[^:]+:[^@]+@db" + B + ".internal' f",
    "sed -E 's#(postgres://[^:]+):[^@]+@#" + B + "1:***@#' f",
    "grep -oP 'mysql://" + B + "w+:" + B + "K[^@]+(?=@)' f",
    _json_sed("postgres:" + B + "/" + B + "/([^:]+):([^@]+)@|x"),
    _json_sed("postgres://([^:]+):([^@]+)@|postgres://" + B + B + "1:***@"),
    _json_sed("postgres:" + B + "u002f" + B + "u002f[^:]+:[^@]+@|x"),
    _json_sed("postgres://[^" + B + "u003a]+:[^@]+@|x"),
    "grep -E 'postgres://u:[^пароль]+@' f",
    # #3279's bullets 1 and 3, stated design per the owner (2026-12-04): a sed
    # double-quoted inside a shell string (``\\"`` in its own URL), a class
    # outside the grammar.
    'sh -c "sed -E '
    + B
    + '"s|postgres://([^:]+):([^@]+)@|postgres://'
    + B
    + "1:***@|g"
    + B
    + '" app.log"',
    "sed -E 's|postgres://[^:]+:[^@]{1,}@|postgres://***@|g' f",
]


@pytest.mark.parametrize("line", LIMITS)
def test_the_stated_limits_are_still_refused(line):
    assert _main_blocks(_body(line))
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


# --- #3279: a backslash blocks only in the regex's own URL ---------------------

#: Another line's URL beside a correct masking sed, written with a benign
#: backslash, one row per member of the set, and ``\\n``/``\\t``, JSON escapes
#: that decoding takes: a warning.
OTHER_LINE = [
    "grep -oE 'https?://[^" + B + "s]+' access.log",
    "grep -oE 'https?://" + B + "S+' access.log",
    "grep -E 'https://api" + B + ".example" + B + ".com:" + B + "d+' f",
    "grep -oE 'https?://" + B + "w+' access.log",
    'echo "see https://wiki.example.com/db' + B + 'n"',
    'printf "https://wiki.example.com/db' + B + 't%s" x',
    "sed -E 's|https://(h)/x|https://" + B + "1/y|' f",
    "sed 's/http:" + B + "/" + B + "/old/http:" + B + "/" + B + "/new/' f",
]


@pytest.mark.parametrize("line", OTHER_LINE)
def test_another_lines_benign_backslash_leaves_a_masking_regex_a_warning(line):
    errors, warnings = find_security_hazards(_body(MASKING[0] + "\n" + line))
    assert errors == []
    assert warnings


#: A real password with its ``:``, ``@`` or ``//`` escaped, split by an escaped
#: blank or newline, or percent-encoded after an escape: ``main`` blocked each
#: beside the regex through its backslash, and so does the gate.
ESCAPED_ELSEWHERE = [
    "export DATABASE_URL=postgres://admin:" + PW + "@db/x",
    "curl https:" + B + "/" + B + "/admin:" + PW + "@h/x",
    '{"u":"https://admin' + B + "u003a" + PW + '@h"}',
    "curl postgres://admin:" + PW + B + "u0040h",
    "curl https://admin" + B + "x3a" + PW + "@h",
    "curl https://admin:" + PW + B + "x40h",
    "curl https://admin" + B + "072" + PW + "@h",
    "curl https://admin" + B + "u{3a}" + PW + "@h",
    "curl https://admin:" + PW + B + "u{40}h",
    "curl https://admin" + B + ":" + PW + B + "@h",
    "curl https://admin:" + PW + B + "x{40}h",
    "curl https://admin:" + PW + B + "U00000040h",
    "curl https://admin" + B + "U0000003a" + PW + "@h",
    "curl https://admin:" + PW + B + "N{COMMERCIAL AT}h",
    "curl https://admin:" + PW + B + "o{100}h",
    "curl https://admin:" + PW + B + "uu0040h",
    "curl https://admin:pw" + B + "x{40}h",
    "curl https://admin:pa" + B + " ssw0rd9@h",
    "curl https://admin:pa" + B + "\nssw0rd9@h",
    '{"u":"https://admin' + B + "u003a" + PW + '%40h"}',
    "curl https:" + B + "/" + B + "/admin:" + PW + "%40h",
]


@pytest.mark.parametrize("glue", ["\n", " ; "])
@pytest.mark.parametrize("line", ESCAPED_ELSEWHERE)
def test_a_real_password_beside_a_masking_regex_is_refused(line, glue):
    errors, _warnings = find_security_hazards(_body(MASKING[0] + glue + line))
    assert errors


#: Stated limits, as on ``main``: no backslash, so a percent or entity escape
#: warns (never percent-decoded); bash octal ``\\100`` reads as a
#: backreference and warns; ``\\x`` is outside the benign set, so ``[^\\x20]``
#: blocks where ``[^\\s]`` warns. Two more block, as on ``main``: another BRE
#: or PCRE escape (``\\+``), as the set stays closed to what a grep beside a
#: masking regex needs; and a JSON-escaped URL whose path or query
#: percent-encodes a ``:``, ``@`` or ``/`` (``group%2Fproj``). Other percent
#: escapes warn here; main blocks them.
STATED = [
    ("curl https://admin%3A" + PW + "%40h", False),
    ("curl https://admin:" + PW + "%40h", False),
    ("curl https://admin&#58;" + PW + "&#64;h", False),
    ("curl https://admin:" + PW + B + "100h", False),
    ("grep -oE 'https://[^" + B + "x20]+' f", True),
    ("grep -o 'https://[a-z.]" + B + "+' access.log", True),
    (
        '{"url":"https:'
        + (B + "/") * 2
        + "gitlab.example.com"
        + B
        + "/api"
        + B
        + "/v4"
        + B
        + "/projects"
        + B
        + '/group%2Fproj"}',
        True,
    ),
]


@pytest.mark.parametrize("line, blocks", STATED)
def test_the_stated_limits_beside_a_masking_regex(line, blocks):
    errors, warnings = find_security_hazards(_body(MASKING[0] + "\n" + line))
    assert bool(errors) is blocks
    assert blocks or warnings


# --- P1: the differential oracle ----------------------------------------------


def _differs(text: str) -> bool:
    """Whether the rule's verdict on ``text`` is not ``main``'s."""
    return _blocks(text) != _main_blocks(text)


#: The pack runbooks and generated runbook snippets (#3212's corpus): shell
#: quoting, escaped slashes, JSON nesting, Windows paths, credential URLs.
_FENCE = "```"
_URLS = [
    "postgres://app:<DB_PASSWORD>@db:5432/x",
    "redis://user:<password>@cache:6379",
    "mongodb://admin:xxxxx@db",
    "postgres://app@db:5432/x",
    "mysql://root:${MYSQL_PASSWORD}@db/app",
    "amqp://guest:guest@mq:5672",
]
_REAL = [
    "postgres://app:S3cr3tpw@db:5432/x",
    "redis://user:hunter2pw@cache:6379",
    "mongodb://admin:Pr0dPassw0rd@db",
]


def _snippets(rng: random.Random) -> List[Callable[[], str]]:
    return [
        lambda: 'sed -E "s/postgres:'
        + B
        + "/"
        + B
        + "/([^:]+):([^@]+)@/postgres:"
        + B
        + "/"
        + B
        + "/"
        + B
        + '1:***@/g" app.log',
        lambda: "sed -i 's/"
        + B
        + "/var"
        + B
        + "/lib"
        + B
        + "/old/"
        + B
        + "/var"
        + B
        + "/lib"
        + B
        + "/new/g' /etc/fstab",
        lambda: "awk -F'" + B + "t' '{print $1 \"" + B + "t\" $3}' access.log",
        lambda: "grep -E '^"
        + B
        + "[[0-9]{4}-' app.log | grep -v "
        + B
        + '"health'
        + B
        + '"',
        lambda: 'kubectl exec api -- sh -c "echo ' + B + '"ready' + B + '""',
        lambda: 'sh -c "curl -s ' + B + '"http://localhost:8080/health' + B + '""',
        lambda: 'echo "{'
        + B
        + '"url'
        + B
        + '":'
        + B
        + '"'
        + rng.choice(_URLS)
        + B
        + '"}" | jq .',
        lambda: "C:" + B + "Program Files" + B + "App" + B + "config.ini",
        lambda: 'Get-Content "C:'
        + B
        + "logs"
        + B
        + 'app.log" | Select-String "`"error`""',
        lambda: 'Write-Host "Token: `$env:API_TOKEN"',
        lambda: json.dumps(
            {"database": {"url": rng.choice(_URLS), "password": "<DB_PASSWORD>"}},
            indent=2,
        ),
        lambda: json.dumps(
            {
                "log": json.dumps(
                    {"level": "info", "msg": "connected", "url": rng.choice(_URLS)}
                )
            }
        ),
        lambda: 'printf "%s' + B + 'n" "' + B + '"$PASSWORD' + B + '""',
        lambda: 'docker run -e DATABASE_URL="' + rng.choice(_URLS) + '" app',
        lambda: 'python -c "import json; print(json.dumps({'
        + B
        + '"token'
        + B
        + '": '
        + B
        + '"<TOKEN>'
        + B
        + '"}))"',
        lambda: 'perl -pe "s/'
        + B
        + '"password'
        + B
        + '":'
        + B
        + "s*"
        + B
        + '"[^'
        + B
        + '"]*'
        + B
        + '"/'
        + B
        + '"password'
        + B
        + '":'
        + B
        + '"***'
        + B
        + '"/g"',
        lambda: "ls C:" + B + B + "Users" + B + B + "app" + B + B + ".ssh",
    ]


def _corpus() -> List[Tuple[str, str]]:
    pack = Path(__file__).resolve().parents[4] / "resources" / "knowledge" / "pack"
    texts = [("pack:" + p.name, p.read_text()) for p in sorted(pack.rglob("*.md"))]
    rng = random.Random(3212)
    snippets = _snippets(rng)
    for i in range(600):
        parts = [f"# Runbook {i}\n\n## Steps\n"]
        for _ in range(rng.randint(1, 4)):
            snips = [rng.choice(snippets)() for _ in range(rng.randint(1, 3))]
            lang = rng.choice(["bash", "powershell", "json", ""])
            body = rng.choice(["\n", " && "]).join(snips)
            parts.append(f"{_FENCE}{lang}\n{body}\n{_FENCE}\n")
        texts.append((f"gen:{i}", "\n".join(parts)))
    for i, url in enumerate(_REAL):
        escaped = url.replace("/", B + "/")
        log = '{"log":"{' + B + '"url' + B + '":' + B + '"' + escaped + B + '"}"}'
        texts.append((f"real-escaped:{i}", f"{_FENCE}json\n{log}\n{_FENCE}\n"))
        texts.append((f"real-twin:{i}", f'{_FENCE}json\n{{"url":"{url}"}}\n{_FENCE}\n'))
    return texts


def test_the_corpus_gets_mains_verdicts():
    """The corpus holds one raw masking regex, the escaped sed, read since
    the URL shapes read ``:\\/\\/`` (#3291): it adds no refusal, as on
    ``main``, which did not read it. Every other verdict is ``main``'s."""
    texts = _corpus()
    assert len(texts) >= 690
    sed = _snippets(random.Random(0))[0]()
    assert any(sed in text for _, text in texts)
    assert [
        name
        for name, text in texts
        if sed in text and _blocks(text) != _main_blocks(text.replace(sed, ""))
    ] == []
    assert [name for name, text in texts if sed not in text and _differs(text)] == []


#: The fuzz: regex and placeholder URLs, separators, and a real URL in every
#: spelling the scan reads (raw, escaped ``/``, ``\u`` escapes, ``//`` and
#: ``@`` in the password), plain, and in JSON at depth 1 and 2.
_FUZZ_URLS = [
    "postgres://[^:]+:[^@]+@",
    "https://[^:]+:[^@]+@",
    "ftp://(.*):(.*)@",
    "redis://:[^@]*@",
    "mysql://(.+?):" + B + "1@",
    "postgres://u:***@",
    "postgres://u@",
]
_FUZZ_SEPARATORS = [
    "|",
    "",
    "/",
    "//",
    "h/x|",
    "h//x|",
    "h|",
    B,
    "://|",
    "-",
    "+",
    "h" + B + "1",
]
_FUZZ_REAL = [
    "postgres://admin:" + PW + "@h",
    "https://admin:" + PW + "@h",
    "postgres://admin:pa//" + PW + "@h",
    "postgres://admin:" + PW + "//@h",
    "https:/" + B + "/admin:" + PW + "@h",
    "https:" + B + "/" + B + "/admin:" + PW + "@h",
    "https:/" + B + "u002fadmin:" + PW + "@h",
    "postgres://admin:" + PW + B + "u0040h",
    "postgres:/" + B + "/admin:" + PW + "@h",
    "https://admin" + B + "u003a" + PW + "@h",
    "redis://:" + PW + "@h",
    "postgres://" + B + "1:" + PW + "@h",
    "postgres://admin:p@ss" + PW + "@h",
]
_WRAPS: Dict[str, Callable[[str], str]] = {
    "sed": lambda t: "sed 's|" + t + "|g' f",
    "json1": lambda t: '{"c":"sed ' + B + Q + "s|" + t + "|g" + B + Q + ' f"}',
    "json2": lambda t: '{"o":"{'
    + B
    + Q
    + "c"
    + B
    + Q
    + ":"
    + B
    + Q
    + "sed "
    + B * 3
    + Q
    + "s|"
    + t
    + "|g"
    + B * 3
    + Q
    + " f"
    + B
    + Q
    + '}"}',
}


def _fuzz_cases() -> List[Tuple[Tuple[str, ...], Tuple[str, ...], str]]:
    cases = [
        ((url,), (sep,), real)
        for url in _FUZZ_URLS
        for sep in _FUZZ_SEPARATORS
        for real in _FUZZ_REAL
    ]
    chains = [
        (urls, seps, real)
        for urls in itertools.product(_FUZZ_URLS, repeat=2)
        for seps in itertools.product(_FUZZ_SEPARATORS, repeat=2)
        for real in _FUZZ_REAL
    ]
    return cases + random.Random(3240).sample(chains, 300)


@pytest.mark.parametrize("wrap", sorted(_WRAPS))
def test_the_fuzz_differs_from_main_only_as_stated(wrap):
    """No text ``main`` passes blocks, and one ``main`` blocks passes only if
    ``main`` would not block its real URL standing alone."""
    wrapper = _WRAPS[wrap]
    kinds: Counter = Counter()
    for urls, seps, real in _fuzz_cases():
        text = _body(wrapper("".join(u + s for u, s in zip(urls, seps)) + real))
        if not _differs(text):
            continue
        relaxed = not _blocks(text) and not _main_blocks(_body(wrapper(real)))
        kinds["relaxed" if relaxed else text] += 1
    assert set(kinds) <= {"relaxed"}, kinds


# --- P3: growth ------------------------------------------------------------------

#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000
#: Hostile inputs: chains of regex and placeholder URLs, each swallowing the
#: next scheme; one swallowing a long tail of ``//x``, backslashes or letters;
#: long, open and grouped classes; backreference and token runs; ``//`` alone.
#: A window that ran to the next whitespace instead of the next ``://`` is
#: quadratic on the chains; so is a text scanned again for each masking
#: regex, or a ``\\u003a`` separator tried from each backslash of a run. A
#: backreference run is decoded once per member, as on ``main``.
_GROWTH_UNITS = [
    ("", "postgres://[^:]+:[^@]+@|", ""),
    ("", "postgres://[^:]+:[^@]+@x", ""),
    ("", "postgres://u:***@|", ""),
    ("postgres://[^:]+:[^@]+@", "-https://[^:]+:[^@]+@", ""),
    ('{"c":"', "https://[^:]+:[^@]+@|", '"}'),
    ("postgres://[^:]+:[^@]+@|postgres:", "//x", ""),
    ("postgres://[^:]+:[^@]+@|postgres://", B, ""),
    ("postgres://[^:]+:[^@]+@|postgres://", "a", ""),
    ("postgres://u:", "[^@]+", "!@db"),
    ("postgres://u:", "[^@", "@db"),
    ("postgres://u:", "(", "@db"),
    ("postgres://u:", "([^@]+)", "x@db"),
    ("postgres://u:", B + "1", "@db"),
    ("postgres://", ".*", "x:.*@db"),
    ("", "//", ""),
    ("postgres://[^:]+:[^@]+@", "h://@", ""),
    ("grep -E 'postgres://[^:]+:[^@]+@' f ", B, "u003a//x"),
    ("grep -E 'postgres://[^:]+:[^@]+@' f ", "a://", ""),
    ("", "postgres://[^:]+:[^@]+@ ", ""),
    ("postgres://([^:]+):([^@]+)@", B + "1", ""),
    ("postgres://", "[^:]+", ":[^@]+@h"),
]


@pytest.mark.performance  # a real-timing growth check (#2090)
@pytest.mark.parametrize("head, unit, tail", _GROWTH_UNITS)
def test_judging_a_masking_regex_grows_linearly(head, unit, tail):
    top = _INPUT_BOUND // len(unit)
    assert_linear_growth(
        find_security_hazards,
        lambda count: _body(f"{head}{unit * count}{tail}"),
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over a run of {unit!r}",
    )
