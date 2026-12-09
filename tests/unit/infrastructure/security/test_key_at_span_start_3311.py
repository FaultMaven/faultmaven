"""#3311: a key that starts another key's value (``user_token=`` then
``AWS_SECRET_ACCESS_KEY: …``) is a key again in the swallowed-key view
(``secret_patterns._swallowed``), so its own value is read. Only where the span
is the whole value run of a key holding a trigger right before it: a second
view, read after the first has settled, blanks that key's separator and
nothing else, so every span the first made stands, and a read that stops in
the blank crosses it to the span. The second view's limits are the rows of
``STAYS_IN_CLEAR``, as the design doc names them."""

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
    'db_password=abc.passphrase"=\' \',password="m n" o',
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
    # A key only the first view makes a key: its read stands (the review of
    # #3311's first build lost the quote and the `)`).
    ('api_key=k9,token: secret: "k password=z" ok', 'secret: "k password=z"'),
    ('api_key=k9,token: password2=" ")', 'password2=" ")'),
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

#: (text, value): a value the second view reads from a quote is covered; its
#: closing quote is the merge rule's (#3257). Main left each value in clear.
QUOTED = [
    ('password_old=password2="x y z"', "x y z"),
    ("db_password=abc.password='x y z' ok", "x y z"),
    ('db_password=abc.password:"x y z";', "x y z"),
    ('db_password=abc.password: "k password=z",password="m n" o', "k password=z"),
    ('user_token=token: "hunter2"', "hunter2"),
    ('pwd=pwd= "hunter2"', "hunter2"),
    ("user_token=token: 'hunter2 x'", "hunter2 x"),
]

#: (text, value): each line read alone, the value under a reopened key is
#: covered; the second view's lines are joined so that no read crosses into
#: the next line (``_BETWEEN``), and a block or line pattern is not read in it.
LINES = [
    ("pwd=pwd:x password: |\n" + "pwd = pwd= hunter2\n" * 3, "hunter2"),
    ("pwd=pwd:x token: >- # c\npwd=pwd= hunter2\n", "hunter2"),
    ("pwd=pwd= |99", "|99"),
    ("pwd=pwd= >12", ">12"),
]

#: Main left ``hunter2`` in clear, and so does the second view: its named
#: limits (the design doc's "swallowed-key view").
STAYS_IN_CLEAR = [
    # The span holds a quote, so it does not run to the next blank.
    'x.password:"password" = hunter2',
    # A value on the line after the reopened key's ``=``.
    "user_token=token=\n  hunter2\n",
    # A key behind a non-word character or an escape is the first view's,
    # which stands in the private key's header.
    f"a_secret=>AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    f'user_token="password": {_PEM}hunter2',
    f"a_secret:\\tAWS_SECRET_ACCESS_KEY: {_PEM}hunter2",  # a literal ``\\t``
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
@pytest.mark.parametrize("text,value", QUOTED + LINES)
def test_a_value_under_a_reopened_key_is_read(text, value, patterns):
    assert _holds(text, value, find_redaction_spans(text, patterns))


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", STAYS_IN_CLEAR)
def test_the_named_limits_leave_the_value_in_clear(text, patterns):
    assert not _covered(text, find_redaction_spans(text, patterns)) & set(
        range(text.index("hunter2"), text.index("hunter2") + 7)
    )


@pytest.mark.parametrize("patterns", _SETS)
def test_a_read_stops_before_a_carriage_return(patterns):
    text = f"pwd=pwd= {_PEM}\r\npwd=pwd= hunter2\r\n"
    spans = find_redaction_spans(text, patterns)
    assert ("PRIVATE_KEY", 9, 36) in [(s.entity_type, s.start, s.end) for s in spans]
    assert _holds(text, "hunter2", spans)


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text,fragment", MAIN_KEEPS)
def test_what_main_covers_stays_covered(text, fragment, patterns):
    assert _holds(text, fragment, find_redaction_spans(text, patterns))


def _replaced(text, patterns, shape):
    out = text
    for span in reversed(find_redaction_spans(text, patterns)):
        out = out[: span.start] + shape.format(span.entity_type) + out[span.end :]
    return out


@pytest.mark.parametrize("shape", ["<{}_ab12>", "[REDACTED]"])
@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize(
    "text", KEY_STARTS_A_VALUE + [t for t, _ in MAIN_KEEPS + QUOTED + LINES]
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
