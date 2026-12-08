"""#3291: the URL shapes read a URL's `://` written as `:\\/\\/` (JSON's escape,
and a sed or regex's), and a scheme glued after `-`, `+` or `.`.

Both shapes read the escaped spelling on every grammar path, so a credential
URL in PHP's ``json_encode`` output is redacted, and the runbook gate judges
it as its literal twin: a real password is refused, a placeholder warns, and
a credential-masking regex is a warning, as its unescaped twin is. A span
ends at the userinfo's last ``@``: the host stays in clear (#3303). The named
limits stay unread, and each shape costs linear time.
"""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_PASSWORD = "Pr0dPassw0rd"


def _read(text: str, patterns=SECRET_PATTERNS) -> list:
    return [
        (text[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(text, patterns)
    ]


def _covered(text: str, secret: str, patterns=SECRET_PATTERNS) -> bool:
    at = text.index(secret)
    return any(
        s.start <= at and at + len(secret) <= s.end
        for s in find_redaction_spans(text, patterns)
    )


def _verdict(text: str) -> str:
    errors, warnings = find_security_hazards(text)
    return "error" if errors else ("warning" if warnings else "none")


#: (text, the span read, its type).
READ = [
    # The issue's rows.
    (
        '{"url": "postgres:\\/\\/app:Pr0dPassw0rd@db:5432\\/app"}',
        "postgres:\\/\\/app:Pr0dPassw0rd@",
        "DATABASE_URL",
    ),
    ("https:\\/\\/u:hunter2@h", "https:\\/\\/u:hunter2@", "CREDENTIAL_URL"),
    # A password holding an escaped `/`.
    (
        '{"a":"mongodb+srv:\\/\\/u:p\\/w@c.x.net\\/db"}',
        "mongodb+srv:\\/\\/u:p\\/w@",
        "DATABASE_URL",
    ),
    # A glued scheme: the glue stays in clear.
    ("x -https://u:Pr0dPassw0rd@h y", "https://u:Pr0dPassw0rd@", "CREDENTIAL_URL"),
    ("x +https://u:Pr0dPassw0rd@h", "https://u:Pr0dPassw0rd@", "CREDENTIAL_URL"),
    ("x .-https://u:Pr0dPassw0rd@h", "https://u:Pr0dPassw0rd@", "CREDENTIAL_URL"),
    (
        '{"a": "-https:\\/\\/u:Pr0dPassw0rd@h"}',
        "https:\\/\\/u:Pr0dPassw0rd@",
        "CREDENTIAL_URL",
    ),
    # A boundary reads as on main: a percent-encoded byte is not cut.
    ("x%0Ahttps://user:pw@h/x", "https://user:pw@", "CREDENTIAL_URL"),
    ("a%0A-phttps://user:pw@h.example/x", "phttps://user:pw@", "CREDENTIAL_URL"),
    # A glued letter is a scheme character: over-redaction, not a limit.
    ("-Lhttps://u:pw@h", "Lhttps://u:pw@", "CREDENTIAL_URL"),
    # The mixed spelling `:\\//` (#3303's triggers), and a connection URL's
    # host that is empty, a quote, `?`, `#` or an escaped quote (#3301).
    ("https:\\//u:Pr0dPassw0rd@h", "https:\\//u:Pr0dPassw0rd@", "CREDENTIAL_URL"),
    (
        "x postgres:\\/\\/u:Pr0dPassw0rd@'db' y",
        "postgres:\\/\\/u:Pr0dPassw0rd@",
        "DATABASE_URL",
    ),
    (
        "postgresql:\\/\\/u:Pr0dPassw0rd@?host=\\/var\\/run",
        "postgresql:\\/\\/u:Pr0dPassw0rd@",
        "DATABASE_URL",
    ),
    (
        "x postgres:\\/\\/u:Pr0dPassw0rd@#db y",
        "postgres:\\/\\/u:Pr0dPassw0rd@",
        "DATABASE_URL",
    ),
    (
        "x postgres:\\/\\/u:Pr0dPassw0rd@\\' y",
        "postgres:\\/\\/u:Pr0dPassw0rd@",
        "DATABASE_URL",
    ),
]


@pytest.mark.parametrize("text,span,entity_type", READ)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_escaped_or_glued_url_is_read(name, text, span, entity_type):
    assert (span, entity_type) in _read(text, _SETS[name])


def test_the_literal_twin_reads_alike():
    text = '{"url": "postgres://app:Pr0dPassw0rd@db:5432/app"}'
    assert _read(text) == [("postgres://app:Pr0dPassw0rd@", "DATABASE_URL")]


#: After `:\/\/` the userinfo stops at the next connection URL, and the host
#: before a backslash, a quote or the next URL, so each URL of a list is
#: covered (#3291 review): each password, in either spelling of the next URL.
LISTS = [
    '["postgres:\\/\\/h1\\/a","postgres:\\/\\/u:' + _PASSWORD + '@h2\\/b"]',
    'export URLS="redis:\\/\\/:${REDIS_PASSWORD}@cache,mongodb+srv://app:'
    + _PASSWORD
    + '@c0.example.net"',
    "DSNS=postgres:\\/\\/app:${PW}@db1;postgresql+asyncpg://app:Ab3/"
    + _PASSWORD
    + "@db2",
    'sed -E "s|postgres:\\/\\/[^:]+:[^@]+@db|postgresql+asyncpg://app:N3w/'
    + _PASSWORD
    + '@db|g"',
    "x https:\\/\\/u:p@h,https://v:" + _PASSWORD + "@h2",
    # A host glued to the next URL: its first character is always read.
    "postgres:\\/\\/app:" + _PASSWORD + "@db-redis:\\/\\/cache",
    "postgres:\\/\\/app:" + _PASSWORD + "@redis:\\/\\/cache",
    "DSN=postgres:\\/\\/app:" + _PASSWORD + "@db.internal.https:\\/\\/example.com",
    "https:\\/\\/u:" + _PASSWORD + "@abc://x",
    # A host that starts with a backslash: a socket path, an escaped `.`.
    '{"url":"postgresql:\\/\\/u:' + _PASSWORD + '@\\/db?host=\\/run\\/pg"}',
    "mysql:\\/\\/root:" + _PASSWORD + "@\\/var\\/run\\/mysqld.sock",
    "sed -E 's/https:\\/\\/user:" + _PASSWORD + "@\\.h/x/' f",
    "https:\\/\\/u:" + _PASSWORD + "@\\db.x",
]


@pytest.mark.parametrize("text", LISTS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_each_url_of_a_list_after_an_escaped_url_is_covered(name, text):
    assert _covered(text, _PASSWORD, _SETS[name])


#: A keyed value that is an escaped or glued URL with no path: the host stops
#: before the closing quote, so a second pass changes nothing in any shape.
IDEMPOTENT = [
    '{"password":"https:\\/\\/deploy:' + _PASSWORD + '@git.example.com"}',
    'password="https:\\/\\/deploy:' + _PASSWORD + '@git.example.com"',
    '{"dsn":"postgres:\\/\\/app:' + _PASSWORD + '@db"}',
    # The host never takes an escaped quote's backslash.
    '{"password":"postgres:\\/\\/u:' + _PASSWORD + '@\\""}',
    '{"password":"postgres:\\/\\/u:' + _PASSWORD + "@\\'\"}",
]


@pytest.mark.parametrize("text", IDEMPOTENT)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_second_pass_changes_nothing(name, text):
    patterns = _SETS[name]
    assert failing_shapes(text, patterns, redact_spans) == []


def test_a_url_in_a_swallowed_value_keeps_mains_reading():
    """The escaped separator starts no key in the swallowed view (#3229): a
    trigger holding a backslash is no key's, so the value is read whole."""
    text = (
        'password=abc,db_password => "git+https:\\/\\/deploy:x@github.com '
        + _PASSWORD
        + ' more"'
    )
    assert _covered(text, _PASSWORD + " more")


#: The named limits: none of these is read.
LIMITS = [
    "https:\\u002f\\u002fu:Pr0dPassw0rd@h",  # `\u002f`
    "https:/\\/u:Pr0dPassw0rd@h",  # a mixed spelling the triggers do not read
    'url: "postgres:\\\\/\\\\/u:Pr0dPassw0rd@db"',  # nested, no `\"` to decode
    "1https://u:Pr0dPassw0rd@h",  # glued after a digit
    "1-https://u:Pr0dPassw0rd@h",
    "10.0.0.1-https://u:Pr0dPassw0rd@h",
    # A separator inside the password (L4): the userinfo ends at it.
    "postgres://u:pa:\\/\\/Pr0dPassw0rd@db",
]


@pytest.mark.parametrize("text", LIMITS)
def test_a_named_limit_is_not_read(text):
    assert not _covered(text, _PASSWORD)


def test_a_host_that_is_only_an_escaped_quote_stays_in_clear():
    """The span ends at the `@`, so the escaped quote is never split."""
    text = "x postgres:\\/\\/u:" + _PASSWORD + '@\\" y'
    assert _read(text) == [(text[2:-4], "DATABASE_URL")]


def test_a_nested_spelling_with_an_escaped_quote_is_decoded_and_read():
    text = '{"log":"{\\"url\\":\\"postgres:\\\\/\\\\/u:' + _PASSWORD + '@db\\"}"}'
    assert _covered(text, _PASSWORD)


def test_an_escaped_url_in_an_escaped_literal_is_read_to_its_at():
    """The span ends at the `@`: it never takes the `\\` of the `\\"` that
    closes the literal."""
    text = '{"a":"{\\"u\\":\\"postgres:\\/\\/u:' + _PASSWORD + '@db\\"}"}'
    assert _read(text) == [("postgres:\\/\\/u:" + _PASSWORD + "@", "DATABASE_URL")]


# --- the runbook gate judges each as its literal twin ------------------------

_SED = "sed -E 's|https://[^:]+:[^@]+@|https://***@|' f"
#: (text, its literal twin). Each line's verdict is its twin's.
TWINS = [
    ('{"url": "https:\\/\\/u:Pr0dPassw0rd@h"}', '{"url": "https://u:Pr0dPassw0rd@h"}'),
    ('{"url": "https:\\/\\/u:${TOKEN}@h"}', '{"url": "https://u:${TOKEN}@h"}'),
    (
        "postgres:\\/\\/app:Pr0dPassw0rd@db-redis:\\/\\/cache",
        "postgres://app:Pr0dPassw0rd@db-redis://cache",
    ),
    ("x -https://u:Pr0dPassw0rd@h", "x https://u:Pr0dPassw0rd@h"),
    ("x -https://u:<password>@h", "x https://u:<password>@h"),
    # A masking regex, escaped or glued, with a host or a class after `@`.
    (
        'sed -E "s/postgres:\\/\\/[^:]+:[^@]+@db/postgres:\\/\\/***:***@db/g" f',
        'sed -E "s|postgres://[^:]+:[^@]+@db|postgres://***:***@db|g" f',
    ),
    (
        'grep -oE "postgres:\\/\\/[^:]+:[^@]+@[^\\/]+" f',
        'grep -oE "postgres://[^:]+:[^@]+@[^/]+" f',
    ),
    ('sed -E "s/https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f', _SED),
    ("sed -E 's#git\\+https://[^:]+:[^@]+@#git+https://#' f", _SED),
    ('sed -E "s|-https://[^:]+:[^@]+@|https://***@|" f', _SED),
    ('sed -E "s/-https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f', _SED),
]


@pytest.mark.parametrize("text,twin", TWINS)
def test_the_gate_judges_an_escaped_or_glued_url_as_its_twin(text, twin):
    assert _verdict(text) == _verdict(twin)


@pytest.mark.parametrize(
    "text,verdict",
    [
        ('{"url": "postgres:\\/\\/app:Pr0dPassw0rd@db:5432\\/app"}', "error"),
        ("x -https://u:Pr0dPassw0rd@h", "error"),
        ('{"url": "https:\\/\\/u:${TOKEN}@h"}', "warning"),
        ('sed -E "s/https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f', "warning"),
        # A real password beside a masking regex is still refused.
        (
            'sed -E "s/https:\\/\\/[^:]+:[^@]+@/https:\\/\\/***@/" f\n'
            "git clone -https://u:Pr0dPassw0rd@h",
            "error",
        ),
    ],
)
def test_the_gate_verdict(text, verdict):
    assert _verdict(text) == verdict


# --- linear time --------------------------------------------------------------

#: Each holds a URL trigger, so the URL shapes run over it (a shape with no
#: trigger in the text is never scanned, and its cost would decide nothing).
_HOSTILE = {
    "glue-run": lambda n: "+.-" * n + " h://u:p@h",
    "glued-letters": lambda n: "-a" * n + " h://u:p@h",
    "escaped-separator-run": lambda n: "x:\\/\\/u:p@" * n,
    "escaped-boundary-glue": lambda n: "%0A-" * n + " h://u:p@h",
    "escaped-scheme-run": lambda n: "\\na:\\/\\/u:p" * n,
    # The #3291 review's: each start must stop at the next.
    "escaped-db-url-run": lambda n: "postgres:\\/\\/a" * n,
    "escaped-separators": lambda n: "redis:\\/\\/" * n,
    "escaped-dsn-list": lambda n: ",".join(
        ['"postgres:\\/\\/db.internal:5432\\/app"'] * n
    ),
    "escaped-long-host": lambda n: "postgres:\\/\\/u:p@" + "a" * n,
}
#: Large enough that the per-call cost does not hide the growth (#3291 CI).
_SMALL = {
    "glue-run": 4096,
    "glued-letters": 4096,
    "escaped-boundary-glue": 4096,
    "escaped-long-host": 4096,
}


@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_a_hostile_shape_costs_linear_time(name):
    assert_linear_growth(
        lambda text: find_redaction_spans(text, SANITIZER_PATTERNS),
        _HOSTILE[name],
        small=_SMALL.get(name, 1024),
        label=name,
        max_escalations=1,
    )
