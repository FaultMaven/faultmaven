"""#3303: a URL shape reads the scheme, separator and userinfo, to the
userinfo's last ``@``; the host stays in clear. ``URL_SEPARATORS`` states
the separator once and is the shapes' triggers, so no reading depends on
another URL in the text. The rows are #3303's census
(``tests/eval/runbook_gate/rows_3303.py``); the doc states the rule once
(``case-scoped-pii-redaction.md`` §URLs).
"""

from __future__ import annotations

import random

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    URL_SEPARATORS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.runbook_gate import rows_3303 as rows
from tests.eval.secret_grammar.grammar_bar import fuzz
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _url_spans(text: str, patterns) -> list:
    return [
        (s.start, s.end)
        for s in find_redaction_spans(text, patterns)
        if s.entity_type.endswith("_URL")
    ]


def _covered(text: str, secret: str, patterns) -> bool:
    at = text.index(secret)
    return any(s <= at and at + len(secret) <= e for s, e in _url_spans(text, patterns))


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", rows.URL_MUST_NOT_MATCH)
def test_a_url_holding_no_credential_is_not_read(name, text):
    assert _url_spans(text, _SETS[name]) == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", rows.URL_NAMED_OVER_READ)
def test_the_named_over_read_is_read(name, text):
    assert _url_spans(text, _SETS[name])


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", rows.URL_READ_BY_THE_BUILD)
def test_a_credential_is_read_to_its_last_at(name, text):
    """Each password is covered, and each URL span ends at an ``@``."""
    assert _covered(text, rows._PASS, _SETS[name])
    assert all(text[e - 1] == "@" for _, e in _url_spans(text, _SETS[name]))


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", rows.URL_NAMED_LIMIT)
def test_a_named_limit_is_not_read_by_a_url_shape(name, text):
    assert not _covered(text, rows._PASS, _SETS[name])


#: A port written as a reference the census rows do not spell, and a host
#: list's port: no credential (#3303 review).
PORT_REFERENCES = [
    "curl http://localhost:${PORT:-3000}/@vite/client",
    "open http://localhost:{{port}}/@vite/client",
    "http://localhost:%PORT%/@vite/client",
    "http://localhost:$port/@vite/client",
    "see https://registry.npmjs.org:${NPM_PORT:-443}/@types%2fnode",
    "https://h1:443,h2:443/v1/users/@me",
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", PORT_REFERENCES)
def test_a_port_reference_is_no_password(name, text):
    assert _url_spans(text, _SETS[name]) == []


#: A slash password whose first segment ends at a host list's ``,``: unread,
#: as on main (named in the doc's §URLs). Kept here, not in ``rows_3303``: a
#: row added while the grammar changes is refused (``direction_fuzz.gate``).
COMMA_LIMITS = [
    "https://u:8080," + rows._PASS[:4] + "/" + rows._PASS[4:] + "@h",
    "https://u:," + rows._PASS[:4] + "/" + rows._PASS[4:] + "@h",
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", COMMA_LIMITS)
def test_a_slash_password_after_a_list_comma_is_a_named_limit(name, text):
    assert not any(
        s <= text.index(rows._PASS[:4]) < e for s, e in _url_spans(text, _SETS[name])
    )


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_mixed_case_dollar_word_is_a_password(name):
    """``$uperS3cret`` is a secret, not a ``$PORT`` reference."""
    assert _covered("https://u:$uperS3cret/x9@h", "$uperS3cret", _SETS[name])


def test_the_separator_is_stated_once():
    assert URL_SEPARATORS == ("://", ":\\/\\/", ":\\//")


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_second_pass_reads_nothing_new(name):
    """The ``urls`` family, every replace shape: a pass's output re-read
    changes nothing (a ``[REDACTED:…]`` user opens no slash password)."""
    failing = {
        text: shapes
        for text in (v.text for v in fuzz(12)["urls"])
        if (shapes := failing_shapes(text, _SETS[name], redact_spans))
    }
    assert failing == {}


def _neighbours() -> list:
    """Pairs of rows and of ``urls`` texts, none holding a JSON-escaped quote:
    a text holding one is read decoded too, and a literal the decoded reading
    opens can span both texts (#3212), which is not a URL's reading."""
    texts = rows.URL_READ_BY_THE_BUILD + rows.URL_NAMED_LIMIT + rows.URL_MUST_NOT_MATCH
    sample = [v.text for v in fuzz(12)["urls"] if '\\"' not in v.text]
    sample = random.Random(3303).sample(sample, 300)
    pairs = [(a, b) for a in texts for b in texts] + list(zip(sample, sample[1:]))
    return [(a, b) for a, b in pairs if '\\"' not in a + b]


def _depends(a: str, b: str, patterns) -> bool:
    shift = len(a) + 1
    alone = _url_spans(a, patterns) + [
        (s + shift, e + shift) for s, e in _url_spans(b, patterns)
    ]
    return _url_spans(f"{a} {b}", patterns) != alone


@pytest.mark.parametrize("name", sorted(_SETS))
def test_no_reading_depends_on_another_url(name):
    """Each of two texts on one line, a blank between, is read as alone."""
    pairs = _neighbours()
    assert len(pairs) > 1000
    assert [pair for pair in pairs if _depends(*pair, _SETS[name])] == []
    # Positive control: a literal the decoded reading opens across both.
    assert _depends("x smb:\\\\//h:n/u/@me", '[\\"a\\", \\"b\\"]', _SETS[name])


#: Each holds a URL trigger, so the URL shapes run over it.
_HOSTILE = {
    "escaped-backslash-run": lambda n: "postgres://" + ":\\" * n,
    "slash-password-run": lambda n: "https://u:" + "a/" * n + "x",
    "at-run": lambda n: "postgres://u:" + "p@" * n,
    "separator-run": lambda n: "a://" * n,
    "user-colon-run": lambda n: "https://" + "u:" * n + "@",
    "port-reference-run": lambda n: "http://h:" + "${P}" * n + "/@x",
}


@pytest.mark.performance  # a real-timing growth check (#2090)
@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_a_hostile_url_costs_linear_time(name):
    assert_linear_growth(
        lambda text: find_redaction_spans(text, SANITIZER_PATTERNS),
        _HOSTILE[name],
        small=1024,
        label=name,
        max_escalations=1,
    )
