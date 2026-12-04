"""#3260: a keyed value written as a one-line list (a YAML flow sequence, a
JSON array) with a blank inside was read only to the first blank:
``password: ['correct horse battery']`` kept ``horse battery']`` in clear.

A run that opens with ``[`` is now read through its closing bracket on the
line (``_LIST``): quoted elements whole, a ``]`` inside one included, then
on to whitespace as a run. Main's reading is in each comment."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from tests.unit.infrastructure.security.grammar_corpus import idempotent

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}

# fmt: off

#: (text, every span read as (its text, its type)).
READ = [
    # The issue's table: main read `['correct`, `["hunter2`, `[correct`, `["no`.
    ("password: ['correct horse battery']", [("['correct horse battery']", "PASSWORD")]),
    ('password: ["hunter2 more"]', [('["hunter2 more"]', "PASSWORD")]),
    ("password: [correct horse]", [("[correct horse]", "PASSWORD")]),
    ('password: ["no way out"]', [('["no way out"]', "PASSWORD")]),
    ("auth:\n  password: [correct horse]", [("[correct horse]", "PASSWORD")]),
    # An escaped quote, both quotes, several elements: main `["a\"b`, `['a`.
    ('password: ["a\\"b c", \'d e\']', [('["a\\"b c", \'d e\']', "PASSWORD")]),
    ("password: ['a b', 'c d', e f]", [("['a b', 'c d', e f]", "PASSWORD")]),
    # A `]` inside a quoted element does not close the list: main `['a]b`.
    ("password: ['a]b c']", [("['a]b c']", "PASSWORD")]),
    # After the `]`, on to whitespace as a run: main `[a`, both.
    ("{password: [a b]}", [("[a b]}", "PASSWORD")]),
    ("password: [a b]x y", [("[a b]x", "PASSWORD")]),
    # Main `[1,`, `[see` (an over-redaction now, of `vault]`), `["{{`.
    ("token: [1, 2]", [("[1, 2]", "TOKEN")]),
    ("api_key: [see vault]", [("[see vault]", "API_KEY")]),
    ('password: ["{{ .Values.pw }}"]', [('["{{ .Values.pw }}"]', "PASSWORD")]),
    # A key inside the list is read with the list, typed by the outer key:
    # main `['x` PASSWORD and `abc]` TOKEN.
    ("password: ['x y', token: abc]", [("['x y', token: abc]", "PASSWORD")]),
    # Decoded from a JSON string: main `[\"a`.
    ('{"log":"password: [\\"a b\\"]"}', [('[\\"a b\\"]', "PASSWORD")]),
]

#: Read as main reads them.
AS_MAIN = [
    ("password: []", [("[]", "PASSWORD")]),
    ("password: [${A}]", [("[${A}]", "PASSWORD")]),
    ("password: [<PASSWORD_0123456789abcdef>]", [("[<PASSWORD_0123456789abcdef>]", "PASSWORD")]),
    ("failed_password: [520]", [("[520]", "PASSWORD")]),
    ("token: [REDACTED] by admin", [("[REDACTED]", "TOKEN")]),
    ("password: [FILTERED]", [("[FILTERED]", "PASSWORD")]),
    ("token: [docs](https://example.com/x)", [("[docs](https://example.com/x)", "TOKEN")]),
    ("password[0]: a b", [("a", "PASSWORD")]),
    ("args: [mysql, -pS3 cret]", [("S3 cret", "PASSWORD")]),
    # No closing `]` on the line, or an unbalanced quote: main's run.
    ("password: [abc def", [("[abc", "PASSWORD")]),
    ('password: ["a b] c', [('["a', "PASSWORD")]),
    # Named limit: a nested list closes at its first `]`.
    ("password: [[a b], [c d]]", [("[[a b],", "PASSWORD")]),
]

#: No span, as on main: a marker-shaped whole list, and a plural, which is
#: no key (so `passwords: ["…"]` from the issue's reach is not read).
NONE = [
    "password: [hunter2]",
    "password: [path] rest",
    "tokens: [1, 2]",
    'passwords: ["a b", "c d"]',
]

# fmt: on


@pytest.mark.parametrize("text,read", READ + AS_MAIN + [(t, []) for t in NONE])
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_one_line_list_is_read_through_its_closing_bracket(name, text, read):
    spans = find_redaction_spans(text, _SETS[name])
    assert [(text[s.start : s.end], s.entity_type) for s in spans] == read


@pytest.mark.parametrize("text", [t for t, _ in READ + AS_MAIN] + NONE)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_second_pass_changes_nothing(name, text):
    assert idempotent(text, _SETS[name], redact_spans)


def test_a_second_pass_changes_nothing_through_either_redaction_path():
    """The sanitizer's keyed ``<TYPE_digest>`` (``redaction.py``) and the
    knowledge marker ``[REDACTED:type]`` (``preparation.py``)."""
    sanitizer, changed = DataSanitizer(), []
    for text in [t for t, _ in READ + AS_MAIN] + NONE:
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []
