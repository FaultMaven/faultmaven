"""#3240: a credential URL whose raw userinfo is a masking regex (a ``sed``
that masks connection strings, a ``grep`` for them) holds no credential: a
warning, never a block.

The rule (``_masks``) is narrow. The URL's whole userinfo (``URL_USERINFO``:
to its last ``@``, never across a blank or the next separator), JSON escapes
decoded, is ``USER:PASS`` or ``:PASS`` up to an ``@`` at or past the last
``@`` of the shape's own reading, PASS made only of ``[^C]+``/``[^C]*`` (C
one to four of ``@:/``), ``.*``/``.+`` (each optionally lazy),
``\\1``-``\\9``, or one of these in a group; USER the same or a plain name.

Nothing else reads a URL: #3303 retired the second reader (#3296 G2c). Each
URL the grammar reads is judged on its own, so a real credential beside a
masking regex is refused exactly when it is refused alone, and one the
grammar does not read alone (its named limits, ``case-scoped-pii-redaction.md``
§URLs) warns beside one too.

The property (``_without_masks``): the exemption only ever lowers a verdict,
and a text's verdict is the verdict of the same text with its masking regexes
taken out."""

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
def _without_masks() -> Iterator[None]:
    """The gate with no exemption: no URL masks with a regex."""
    saved = rv._masks
    rv._masks = lambda *_: False
    try:
        yield
    finally:
        rv._masks = saved


def _blocks(text: str) -> bool:
    return bool(find_security_hazards(text)[0])


def _blocks_without_masks(text: str) -> bool:
    with _without_masks():
        return _blocks(text)


def _json_sed(script: str) -> str:
    """A sed quoted with ``\\"`` in a JSON string, which the scan decodes."""
    return '{"c":"sed ' + B + Q + "s|" + script + "|g" + B + Q + ' f"}'


def _body(line: str) -> str:
    return f"# Mask credentials\n\nRun:\n\n```bash\n{line}\n```\n"


def test_the_exemption_is_what_passes_a_masking_regex():
    """Without ``_masks`` the issue's sed is refused, a placeholder beside a
    real URL is refused either way, and the compact config passes either way."""
    assert _blocks_without_masks(_body(MASKING[0]))
    assert not _blocks(_body(MASKING[0]))
    assert _blocks_without_masks(_body(SWALLOWED[-1]))
    assert not _blocks_without_masks(_body(CONFIGS[-1]))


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
    # Written with backslashes, JSON-escaped, in a double-quoted shell string,
    # or before an escaped host dot: the regex is read where it is written
    # (#3303), as nothing reads past a URL's own userinfo.
    "grep -E 'postgres://[^:]+:[^@]+@db" + B + ".internal' f",
    _json_sed("postgres:" + B + "/" + B + "/([^:]+):([^@]+)@|x"),
    _json_sed("postgres://([^:]+):([^@]+)@|postgres://" + B + B + "1:***@"),
    _json_sed("postgres://[^" + B + "u003a]+:[^@]+@|x"),
    'sh -c "sed -E '
    + B
    + '"s|postgres://([^:]+):([^@]+)@|postgres://'
    + B
    + "1:***@|g"
    + B
    + '" app.log"',
]


@pytest.mark.parametrize("line", MASKING)
def test_a_masking_regex_is_a_warning_never_a_block(line):
    errors, warnings = find_security_hazards(_body(line))
    assert errors == []
    assert warnings


#: A real password written after a masking regex, inside its sed: raw,
#: JSON-escaped, holding ``//``, down a chain, glued on by ``-``, with an empty
#: host (``@://``, delta 1's review; a socket, ``@ x``), and past a
#: placeholder URL. The grammar reads each on its own.
SWALLOWED = [
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + "@db|g' f",
    "sed -E 's|postgres://([^:]+):([^@]+)@|postgres://" + B + "1:hunter2pw@|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa//" + PW + "@db|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + "//@db|g' f",
    _json_sed("https://[^:]+:[^@]+@|https:/" + B + "/admin:" + PW + "@h"),
    "sed 's|postgres://[^:]+:[^@]+@|postgres://[^:]+:[^@]+@|postgres://admin:"
    + PW
    + "@h|' f",
    "sed 's|redis://:[^@]*@redis://:" + PW + "@h|' f",
    "sed 's|postgres://[^:]+:[^@]+@-https://u:" + PW + "@h|g' f",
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
    # A separator's ``//`` after an escaped colon in the password (delta 1, F2).
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa" + B + "u003a//ss@db|g' f",
    "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa:"
    + B
    + "u002f"
    + B
    + "u002fss@db|g' f",
    "grep -E 'postgres://[^:]+:[^@]+@' f; echo postgres://admin:" + PW + "@ x",
    "sed 's|postgres://u:***@|postgres://admin:" + PW + "@h|g' f",
]


@pytest.mark.parametrize("line", SWALLOWED)
def test_a_real_password_past_a_regex_or_placeholder_is_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: A URL whose scheme is glued on by ``-``, ``.`` or ``+`` (matched, not
#: spanned: #3291), beside a masking regex, on the regex's line or the next,
#: raw or JSON-escaped (F1 of the review): the grammar reads it, so it is
#: refused.
GLUED = [
    line
    for glue in ("-", ".", "+")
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
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: Compact JSON configs with no masking regex: a user-only or placeholder URL
#: whose host runs on through the next field's ``scheme:``, a backslash or a
#: ``host:port/path@`` after it. None is refused, with the exemption or
#: without it (delta 1, F3).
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
def test_a_config_is_not_refused(config):
    assert find_security_hazards(_body(config))[0] == []
    assert not _blocks_without_masks(_body(config))


#: What the grammar does not read alone warns beside a masking regex too
#: (#3303's named limits): a password split by a separator or a blank (L4),
#: a separator spelled ``:/\/`` (Q1), an escaped ``@``, a scheme glued on by
#: a digit. ``main`` refused these through the regex's line alone.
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
        "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa:"
        + B
        + "/"
        + B
        + "/ss@db|g' f",
        "echo postgres://admin:pa:" + B + "/" + B + "/ss@db",
    ),
    (
        "sed 's|https://[^:]+:[^@]+@|https:/" + B + "/admin:" + PW + "@h|g' f",
        "echo https:/" + B + "/admin:" + PW + "@h",
    ),
    (
        "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:" + PW + B + "u0040h|g' f",
        "echo postgres://admin:" + PW + B + "u0040h",
    ),
    (
        "sed 's|redis://:[^@]*@h" + B + "1https://u:" + PW + "@h|g' f",
        "echo h" + B + "1https://u:" + PW + "@h",
    ),
    (
        "sed 's|postgres://[^:]+:[^@]+@|https://h/1https://admin:" + PW + "@h|g' f",
        "echo https://h/1https://admin:" + PW + "@h",
    ),
    (
        MASKING[0] + "\ncurl -s 1https://admin:" + PW + "@h/x",
        "curl -s 1https://admin:" + PW + "@h/x",
    ),
    (
        MASKING[2] + '\n{"c":"1https:' + B + "/" + B + "/admin:" + PW + '@h"}',
        '{"c":"1https:' + B + "/" + B + "/admin:" + PW + '@h"}',
    ),
]


@pytest.mark.parametrize("line, alone", UNREAD)
def test_what_the_grammar_does_not_read_alone_warns_beside_a_masking_regex(line, alone):
    assert _blocks_without_masks(_body(line)) and not _blocks(_body(alone))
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
#: that is not ``[^`` over ``@:/`` (``[a-z]+``, ``\S+``, ``\w+``, a non-ASCII
#: class, a counted repeat), a URL inside a group (its span runs into the
#: replacement), ``\K`` with a lookahead, and a separator spelled
#: ``//``, which the scan reads decoded and ``_masks`` reads only
#: where the regex is written.
LIMITS = [
    "sed 's|postgres://" + B + "([^:]*" + B + "):[^@]*@|postgres://" + B + "1:***@|' f",
    "grep -E 'postgres://[a-z]+:[^@]+@' f",
    "grep -E 'postgres://u:[a-z]+@' f",
    "grep -E 'postgres://" + B + "S+:" + B + "S+@' f",
    "grep -E 'postgres://" + B + "w+:" + B + "w+@' f",
    "sed -E 's#(postgres://[^:]+):[^@]+@#" + B + "1:***@#' f",
    "grep -oP 'mysql://" + B + "w+:" + B + "K[^@]+(?=@)' f",
    _json_sed("postgres:" + B + "u002f" + B + "u002f[^:]+:[^@]+@|x"),
    "grep -E 'postgres://u:[^пароль]+@' f",
    "sed -E 's|postgres://[^:]+:[^@]{1,}@|postgres://***@|g' f",
    # The replacement's `@` is read into the userinfo, which the regex then
    # does not reach (case-scoped-pii-redaction.md: the masking-regex rule).
    "sed -E 's|https://[^:]+:[^@]+@|***@|g' f",
]


@pytest.mark.parametrize("line", LIMITS)
def test_the_stated_limits_are_still_refused(line):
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


#: A real password beside a masking regex, on the next line or after ``;``:
#: plain, with an escaped ``//``, or with its ``:`` and ``@`` each behind a
#: backslash. The grammar reads each on its own, so each is refused.
ESCAPED_ELSEWHERE = [
    "export DATABASE_URL=postgres://admin:" + PW + "@db/x",
    "curl https:" + B + "/" + B + "/admin:" + PW + "@h/x",
    "curl https://admin" + B + ":" + PW + B + "@h",
]


@pytest.mark.parametrize("glue", ["\n", " ; "])
@pytest.mark.parametrize("line", ESCAPED_ELSEWHERE)
def test_a_real_password_beside_a_masking_regex_is_refused(line, glue):
    errors, _warnings = find_security_hazards(_body(MASKING[0] + glue + line))
    assert errors


#: Beside a masking regex, what the grammar does not read alone warns, as it
#: does alone (#3303): a ``:`` or ``@`` written as an escape (``:``,
#: ``\x40``, ``\072``, ``\u{40}``, ``\N{COMMERCIAL AT}``, ...) or a percent or
#: entity escape, as no escape decodes into a delimiter (Q3); a password split
#: by an escaped blank or newline; and URLs holding no credential, written
#: with a backslash (``[^\x20]``, ``\+``, ``group%2Fproj``). ``main`` refused
#: some through the backslash rule #3303 retired with the second reader.
UNREAD_BESIDE = [
    '{"u":"https://admin' + B + "u003a" + PW + '@h"}',
    "curl postgres://admin:" + PW + B + "u0040h",
    "curl https://admin" + B + "x3a" + PW + "@h",
    "curl https://admin:" + PW + B + "x40h",
    "curl https://admin" + B + "072" + PW + "@h",
    "curl https://admin" + B + "u{3a}" + PW + "@h",
    "curl https://admin:" + PW + B + "u{40}h",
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
    "curl https://admin%3A" + PW + "%40h",
    "curl https://admin:" + PW + "%40h",
    "curl https://admin&#58;" + PW + "&#64;h",
    "curl https://admin:" + PW + B + "100h",
    "grep -oE 'https://[^" + B + "x20]+' f",
    "grep -o 'https://[a-z.]" + B + "+' access.log",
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
]


@pytest.mark.parametrize("glue", ["\n", " ; "])
@pytest.mark.parametrize("line", UNREAD_BESIDE)
def test_what_is_not_read_alone_warns_beside_a_masking_regex(line, glue):
    assert not _blocks(_body(line))
    errors, warnings = find_security_hazards(_body(MASKING[0] + glue + line))
    assert errors == [] and warnings


# --- G2c's mutation test (#3296) ----------------------------------------------

#: A second reader, as G2c retired: the text, its escapes decoded, holds a
#: ``//user:password@`` whose userinfo is no masking regex.
_DECODES = ((B + "/", "/"), (B + "u003a", ":"), (B + "u0040", "@"), (B + "x3a", ":"))


def _a_second_reader_finds_a_credential(content: str) -> bool:
    for escape, character in _DECODES:
        content = content.replace(escape, character)
    return any(
        not rv._MASKING_USERINFO_RE.fullmatch(m.group(1))
        for m in re.finditer(r"//([^\s/@]*:[^\s/@]+)@", content)
    )


def test_a_dropped_exemption_or_a_restored_reader_fails_a_named_test():
    """Dropping ``_masks`` refuses every ``MASKING`` row
    (``test_a_masking_regex_is_a_warning_never_a_block``); restoring a second
    reader refuses an ``UNREAD`` and an ``UNREAD_BESIDE`` row (the two
    ``..._warns_beside_a_masking_regex`` tests)."""
    with _without_masks():
        assert all(_blocks(_body(line)) for line in MASKING)
    masks = rv._masks
    rv._masks = lambda entity_type, content, start: masks(
        entity_type, content, start
    ) and not _a_second_reader_finds_a_credential(content)
    try:
        assert any(_blocks(_body(line)) for line, _alone in UNREAD)
        assert any(_blocks(_body(MASKING[0] + "\n" + line)) for line in UNREAD_BESIDE)
    finally:
        rv._masks = masks


# --- P1: no verdict depends on a masking regex --------------------------------


def _differs(text: str) -> bool:
    """Whether the exemption changes the verdict on ``text``."""
    return _blocks(text) != _blocks_without_masks(text)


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


def test_no_corpus_verdict_depends_on_a_masking_regex():
    """The corpus holds one masking regex, the sed escaped as ``:\\/\\/``
    (#3291), whose ``@`` a ``/`` follows: a text holding it gets the verdict
    it gets without it, and the exemption changes no other verdict."""
    texts = _corpus()
    assert len(texts) >= 690
    sed = _snippets(random.Random(0))[0]()
    assert any(sed in text for _, text in texts)
    assert [
        name
        for name, text in texts
        if sed in text and _blocks(text) != _blocks(text.replace(sed, ""))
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
#: Each masking regex URL, and its twin: the same scheme, a placeholder password.
_FUZZ_MASKING = {
    url: url.split("://")[0] + ("://:" if "://:" in url else "://u:") + "<P>@"
    for url in _FUZZ_URLS[:5]
}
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
def test_no_fuzz_verdict_depends_on_a_masking_regex(wrap):
    """The exemption only lowers a verdict, and a text gets the verdict it
    gets with each masking regex's userinfo replaced by a placeholder: the URL
    starts stay, so every userinfo ends where it ended."""
    wrapper = _WRAPS[wrap]
    wrong: Counter = Counter()
    for urls, seps, real in _fuzz_cases():
        text = _body(wrapper("".join(u + s for u, s in zip(urls, seps)) + real))
        twin = _body(
            wrapper(
                "".join(_FUZZ_MASKING.get(u, u) + s for u, s in zip(urls, seps)) + real
            )
        )
        blocks = _blocks(text)
        if blocks != _blocks(twin) or (blocks and not _blocks_without_masks(text)):
            wrong[text] += 1
    assert not wrong, wrong


# --- P3: growth ------------------------------------------------------------------

#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000
#: Hostile inputs: chains of regex and placeholder URLs, each swallowing the
#: next scheme; one swallowing a long tail of ``//x``, backslashes or letters;
#: long, open and grouped classes; backreference and token runs; ``//`` alone.
#: A masking regex's whole userinfo is read once per URL and ends at the next
#: separator (``URL_USERINFO``), so a chain of them, or one userinfo of many
#: ``@``-holding classes, is read once; a text scanned again for each masking
#: regex would be quadratic. A backreference run is decoded once per member.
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
    ("", "amqp://" + B + "1:([^@/]+)@", ""),
    ("postgres://u:", "[^@/]+@", "h"),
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
