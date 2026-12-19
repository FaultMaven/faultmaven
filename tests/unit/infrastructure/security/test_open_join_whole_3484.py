"""#3484: the open reading's spans stand whole in its join to the strict
reading's, as a view's do (``find_redaction_spans``,
``case-scoped-pii-redaction.md`` §"Two readings"). The join entered each
strict span as a token, and the merge drops a longer value from a token's
start whose tail is only closing punctuation: where both readings read one
value, the strict one's narrower extent won, and a second pass read the rest.
Now its span runs to the further end of the two."""

from __future__ import annotations

import dataclasses

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import _esc
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

SETS = pytest.mark.parametrize(
    "patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS], ids=["secret", "sanitizer"]
)
DEPTHS = pytest.mark.parametrize("depth", [0, 1, 2])
_UNGATED = tuple(
    dataclasses.replace(p, triggers=(), scope="text", hint=None)
    for p in SANITIZER_PATTERNS
)


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: (i) The issue's rows: main read `S3cret`, and its second pass read further
#: (bare, marker and placeholder at depth 0, in both sets).
ISSUE = [
    ('mysql -p3306 [mysql, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql \'x -e [mysql, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql \'x [mysql, "-pS3cret"].', ['S3cret"].']),
]
#: (ii) Both readings read one value with a glued `]`: main read `S3cret`,
#: idempotent; the value now runs to the open reading's end.
SPAN_CHANGE = ("mysql -p3306 [mysql, -pS3cret]", ["S3cret]"])
#: (iii) Main settled two values into one span, `x"]" [mysql, "-pTwo9"]"`;
#: now each is its own, as main reads the one-parse control (captured on
#: main 2bdc94a73), so ` [mysql, "-p` between them is newly in clear.
NEWLY_CLEAR = 'mysql -p3306 [mysql, -px"]" [mysql, "-pTwo9"]"'
NEWLY_CLEAR_CONTROL = 'mysql [mysql, -px"]" [mysql, "-pTwo9"]"'
NEWLY_CLEAR_READ = ['x"]"', 'Two9"]"']
#: (iv) Read alike before and after #3484, each captured on main 2bdc94a73:
#: one parse; no command reader; a tail that is not punctuation; the
#: critique's four, which #3480's exempt elements reach.
CONTROLS = [
    ('mysql [mysql, "-pS3cret"]"', ['S3cret"]"']),
    ('[mysql, "-pS3cret"]"', ["S3cret"]),
    ('mysql -p3306 [mysql, "-pS3cret"]x"', ['S3cret"]x"']),
    ('mysql , -p3306, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql -e [mysql, -p3306, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql -u root [mysql, -p3306, "-pS3cret"].', ['S3cret"].']),
    ("command: '[mysql , -p3306, \"-pS3cret\"]'", ["S3cret\"]'"]),
]
EVERY = ISSUE + [SPAN_CHANGE, (NEWLY_CLEAR, NEWLY_CLEAR_READ)] + CONTROLS


@SETS
@pytest.mark.parametrize("text,values", EVERY)
def test_each_row_reads_its_values(text, values, patterns):
    assert _read(text, patterns) == values


@SETS
@DEPTHS
@pytest.mark.parametrize("text", [row for row, _ in EVERY])
def test_each_row_is_redacted_once(text, depth, patterns):
    """The issue's rows failed here on main at depth 0."""
    assert failing_shapes(_esc(text, depth), patterns, redact_spans) == []


@DEPTHS
@pytest.mark.parametrize("text", [row for row, _ in EVERY])
def test_the_ungated_set_reads_each_row_as_the_gated_one(text, depth):
    escaped = _esc(text, depth)
    assert find_redaction_spans(escaped, _UNGATED) == find_redaction_spans(
        escaped, SANITIZER_PATTERNS
    )


@SETS
def test_the_newly_clear_text_is_read_as_its_one_parse_control(patterns):
    assert _read(NEWLY_CLEAR, patterns) == _read(NEWLY_CLEAR_CONTROL, patterns)


@SETS
@DEPTHS
@pytest.mark.parametrize("text", [row for row, _ in EVERY])
def test_every_character_the_strict_reading_covers_stays_covered(
    text, depth, patterns, monkeypatch
):
    """The strict reading alone is the set with no open sets; it reads a
    value in every row. The critique's four were the open reading's alone
    until #3480's walk stepped over their exempt `-p3306`; the strict reading
    now reads `S3cret` in each."""
    escaped = _esc(text, depth)
    joined = covered(find_redaction_spans(escaped, patterns))
    monkeypatch.setattr(secret_patterns, "_open_sets", lambda _patterns: None)
    strict = covered(find_redaction_spans(escaped, patterns))
    assert strict <= joined and strict
    if text in [row for row, _ in CONTROLS[3:]]:
        assert "".join(escaped[i] for i in sorted(strict)) == "S3cret"


#: A real-shaped JWT: three base64url parts.
_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


@SETS
def test_a_provider_token_value_is_still_redacted_further_by_a_second_pass_3287(
    patterns,
):
    """Known failure, #3287: within each reading, the merge's provider-token
    rule keeps the token's span when only closing punctuation follows it, so
    a second pass reads further. The one-parse `mysql "-p<JWT>"]"` fails too;
    the join is not its cause. When #3287 lands, this pin moves to []."""
    text = f'mysql -p3306 [mysql, "-p{_JWT}"]"'
    assert _read(text, patterns) == [_JWT]
    assert failing_shapes(text, patterns, redact_spans) == [
        "bare",
        "marker",
        "placeholder",
    ]
