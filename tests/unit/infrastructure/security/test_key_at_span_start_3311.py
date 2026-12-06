"""#3311: a key that starts another key's value (``user_token=`` then
``AWS_SECRET_ACCESS_KEY: …``) is a key again in the swallowed-key view
(``secret_patterns._swallowed``), so its own value is read. Only where the span
is the whole value run of a key holding a trigger right before it: the view
then blanks that key's separator, and nothing else, and a read that stops in
the blank crosses it to the span. A quoted read joined to the span holding its
opening quote takes its closing one. A PEM header's words start no key
(``keyless``), so the view leaves the header whole."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = [SECRET_PATTERNS, SANITIZER_PATTERNS]
_PEM = "-----BEGIN PRIVATE KEY-----"

#: Main left ``hunter2`` in clear in each: the issue's rows, then a key glued
#: by a word character, once the view's stated limit.
KEY_STARTS_A_VALUE = [
    f"user_token=AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    f"api_key=AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    f"user_password2=AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    f"secret=token:x9 token=AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    "db_password=abc.password: hunter2 ok",
    "password2: password_passwordless: hunter2",
]

#: A span after a separator that ends a value, not a key: the view leaves that
#: value's characters (each lost one under a first build of this fix).
NOT_A_KEYS_VALUE = [
    "db_password=abc,password: q:ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789 z",
    'export api_key=\\thunter2?x1 --db_password=> -p"\\rabc|.password = n/a\\t'
    "redis://:" + "hunter2pw@cache:6379 +",
]

#: (text, what stays covered as main covers it): a read that stops at the
#: blanked separator crosses it, and a key's read the view keeps covers
#: what the separator's key reads (each lost under a build without it).
MAIN_KEEPS = [
    (
        '- DB_PASSWORD=Welcome%3Dfailed_password: 520;x-auth-token=hunter2.PWD": x',
        '520;x-auth-token=hunter2.PWD":',
    ),
    (
        "- password = AWS_SECRET_ACCESS_KEY=n/a%3Dpwd:PRIVATE_KEY=tk9%3DPGPASSWORD="
        "\tPWD:redis://u:pw9@h:1#note = x",
        "PWD:redis://u:pw9@h:1#note",
    ),
    # A span narrower than the run its key reads: no separator is blanked.
    (
        "db_password=abc,password: AKIAABCDEFGHIJKLMNOP,xoxb-1234-5678-abcdef&sh ok",
        "AKIAABCDEFGHIJKLMNOP,xoxb-1234-5678-abcdef&sh",
    ),
    (
        "db_password=abc,password: https://u:pw@h/x\\\\y ok",
        "https://u:pw@h/x\\\\y",
    ),
]

#: A quoted value of a key inside another key's value: main left its closing
#: quote after the span, so a second pass read on (the first row on main too).
QUOTED = [
    'db_password=abc,password="x y z"',
    'password_old=password2="x y z"',
    "db_password=abc.password='x y z' ok",
]


def _covered(text, spans):
    return {i for s in spans for i in range(s.start, s.end)}


def _holds(text, fragment, spans):
    start = text.index(fragment)
    return set(range(start, start + len(fragment))) <= _covered(text, spans)


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", KEY_STARTS_A_VALUE)
def test_a_key_that_starts_a_value_is_read(text, patterns):
    assert _holds(text, "hunter2", find_redaction_spans(text, patterns))


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text,fragment", MAIN_KEEPS)
def test_what_main_covers_stays_covered(text, fragment, patterns):
    assert _holds(text, fragment, find_redaction_spans(text, patterns))


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", QUOTED)
def test_a_quoted_value_is_read_with_its_quotes(text, patterns):
    quote = text.rstrip(" ok")[-1]
    assert _holds(text, quote + "x y z" + quote, find_redaction_spans(text, patterns))


def _replaced(text, patterns, shape):
    out = text
    for span in reversed(find_redaction_spans(text, patterns)):
        out = out[: span.start] + shape.format(span.entity_type) + out[span.end :]
    return out


@pytest.mark.parametrize("shape", ["<{}_ab12>", "[REDACTED]"])
@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize(
    "text", KEY_STARTS_A_VALUE + [t for t, _ in MAIN_KEEPS] + QUOTED
)
def test_a_second_pass_changes_nothing(text, patterns, shape):
    once = _replaced(text, patterns, shape)
    assert _replaced(once, patterns, shape) == once


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", NOT_A_KEYS_VALUE)
def test_a_span_after_a_values_separator_reads_as_before(text, patterns, monkeypatch):
    now = find_redaction_spans(text, patterns)
    monkeypatch.setattr(secret_patterns, "_separator_before", lambda *a: -1)
    assert now == find_redaction_spans(text, patterns)


def test_a_pem_headers_words_start_no_key():
    assert "private key" not in secret_patterns._KEY_TRIGGERS
    pem = [p for p in SECRET_PATTERNS if p.entity_type == "PRIVATE_KEY"]
    assert pem and all(p.keyless for p in pem)
