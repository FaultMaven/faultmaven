"""#3291: the URL shapes read a URL's `://` written as `:\\/\\/` (JSON's escape,
and a sed or regex's), and a scheme glued after `-`, `+` or `.`.

Both shapes read the escaped spelling on every grammar path, so a credential
URL in PHP's ``json_encode`` output is redacted, and the runbook gate judges
it as its literal twin: a real password is refused, a placeholder warns, and
a credential-masking regex is a warning, as its unescaped twin is. The named
limits stay unread, and each shape costs linear time.
"""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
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
        "postgres:\\/\\/app:Pr0dPassw0rd@db:5432\\",
        "DATABASE_URL",
    ),
    ("https:\\/\\/u:hunter2@h", "https:\\/\\/u:hunter2@h", "CREDENTIAL_URL"),
    # A password holding an escaped `/`.
    (
        '{"a":"mongodb+srv:\\/\\/u:p\\/w@c.x.net\\/db"}',
        "mongodb+srv:\\/\\/u:p\\/w@c.x.net\\",
        "DATABASE_URL",
    ),
    # A glued scheme: the glue stays in clear.
    ("x -https://u:Pr0dPassw0rd@h y", "https://u:Pr0dPassw0rd@h", "CREDENTIAL_URL"),
    ("x +https://u:Pr0dPassw0rd@h", "https://u:Pr0dPassw0rd@h", "CREDENTIAL_URL"),
    ("x .-https://u:Pr0dPassw0rd@h", "https://u:Pr0dPassw0rd@h", "CREDENTIAL_URL"),
    (
        '{"a": "-https:\\/\\/u:Pr0dPassw0rd@h"}',
        # The host runs over the closing `"}`, as on main for `https://`.
        'https:\\/\\/u:Pr0dPassw0rd@h"}',
        "CREDENTIAL_URL",
    ),
    # A boundary reads as on main: a percent-encoded byte is not cut.
    ("x%0Ahttps://user:pw@h/x", "https://user:pw@h", "CREDENTIAL_URL"),
    (
        "a%0A-phttps://user:pw@h.example/x",
        "phttps://user:pw@h.example",
        "CREDENTIAL_URL",
    ),
    # A glued letter is a scheme character: over-redaction, not a limit.
    ("-Lhttps://u:pw@h", "Lhttps://u:pw@h", "CREDENTIAL_URL"),
]


@pytest.mark.parametrize("text,span,entity_type", READ)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_escaped_or_glued_url_is_read(name, text, span, entity_type):
    assert (span, entity_type) in _read(text, _SETS[name])


def test_the_literal_twin_reads_as_on_main():
    text = '{"url": "postgres://app:Pr0dPassw0rd@db:5432/app"}'
    assert _read(text) == [("postgres://app:Pr0dPassw0rd@db:5432", "DATABASE_URL")]


def test_a_userinfo_holding_the_escaped_separator_is_read_whole():
    """The userinfo run's guard stays main's literal `://`: a guard on the
    escaped spelling too would leave this password's tail in clear."""
    text = "sed 's|postgres://[^:]+:[^@]+@|postgres://admin:pa:\\/\\/ss@db|g' f"
    assert _covered(text, "admin:pa:\\/\\/ss")


def test_an_escaped_second_url_is_read_with_the_first():
    """The guard does not stop at an escaped second URL, so one span covers
    both: over-redaction, never a password in clear."""
    text = '["postgres:\\/\\/h1\\/a","postgres:\\/\\/u:' + _PASSWORD + '@h2\\/b"]'
    assert _covered(text, "postgres:\\/\\/h1\\/a")
    assert _covered(text, _PASSWORD)


#: The named limits: none of these is read.
LIMITS = [
    "https:\\u002f\\u002fu:Pr0dPassw0rd@h",  # `\u002f`
    "https:/\\/u:Pr0dPassw0rd@h",  # mixed spellings
    "https:\\//u:Pr0dPassw0rd@h",
    'url: "postgres:\\\\/\\\\/u:Pr0dPassw0rd@db"',  # nested, no `\"` to decode
    "1https://u:Pr0dPassw0rd@h",  # glued after a digit
    "1-https://u:Pr0dPassw0rd@h",
    "10.0.0.1-https://u:Pr0dPassw0rd@h",
]


@pytest.mark.parametrize("text", LIMITS)
def test_a_named_limit_is_not_read(text):
    assert not _covered(text, _PASSWORD)


def test_a_nested_spelling_with_an_escaped_quote_is_decoded_and_read():
    text = '{"log":"{\\"url\\":\\"postgres:\\\\/\\\\/u:' + _PASSWORD + '@db\\"}"}'
    assert _covered(text, _PASSWORD)


# --- the runbook gate judges each as its literal twin ------------------------

_SED = "sed -E 's|https://[^:]+:[^@]+@|https://***@|' f"
#: (text, its literal twin). Each line's verdict is its twin's.
TWINS = [
    ('{"url": "https:\\/\\/u:Pr0dPassw0rd@h"}', '{"url": "https://u:Pr0dPassw0rd@h"}'),
    ('{"url": "https:\\/\\/u:${TOKEN}@h"}', '{"url": "https://u:${TOKEN}@h"}'),
    ("x -https://u:Pr0dPassw0rd@h", "x https://u:Pr0dPassw0rd@h"),
    ("x -https://u:<password>@h", "x https://u:<password>@h"),
    # A masking regex, escaped or glued.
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

_HOSTILE = {
    "glue-run": lambda n: "+.-" * n,
    "glued-letters": lambda n: "-a" * n,
    "escaped-separator-run": lambda n: "x:\\/\\/u:p@" * n,
    "escaped-boundary-glue": lambda n: "%0A-" * n,
    "escaped-scheme-run": lambda n: "\\na:\\/\\/u:p" * n,
}


@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_a_hostile_shape_costs_linear_time(name):
    assert_linear_growth(
        lambda text: find_redaction_spans(text, SANITIZER_PATTERNS),
        _HOSTILE[name],
        small=64,
        label=name,
        max_escalations=1,
    )
