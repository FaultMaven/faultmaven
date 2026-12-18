"""#3473: after a quoted key's `":`, a member literal that ends its member is
read before the list and quoted forms (``_EXTENT``,
``case-scoped-pii-redaction.md`` §"The extent rule"). So a pass's own mark
there is the value alone, as the literal it replaced was, and a second pass
redacts nothing more, in every replace shape and both sets."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

SETS = pytest.mark.parametrize(
    "patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS], ids=["secret", "sanitizer"]
)


def _read(text: str, patterns) -> list:
    return [
        (text[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(text, patterns)
    ]


#: Each failed in the bare and marker shapes, in both sets, on main.
GLUED = [
    '{"password":3600},<p password="hunter2"/>',
    '{"X-Api-Key":3600},<p X-Api-Key="hunter2"/>',
    '{"api_key":3600},<p api_key="hunter2"/>',
    '{"log":"{\\"password\\":3600},<p"}',  # the decoded level
    '{\\"password\\":3600},<p password=\\"hunter2\\"/>',  # a raw escaped key
    '{"password": 3600},<p password="hunter2"/>',  # the `": ` separator
    '{"password":3600],<p password="hunter2"/>',  # a `]`-closed member
    '{"password_old":360012},<p password_old="hunter2"/>',  # a suffix key
]


@SETS
@pytest.mark.parametrize("text", GLUED)
def test_a_member_literal_glued_to_its_members_end_is_redacted_once(text, patterns):
    assert failing_shapes(text, patterns, redact_spans) == []


@SETS
@pytest.mark.parametrize(
    "mark", ["[REDACTED]", "[REDACTED:password]", "[password]", "[PASSWORD_REDACTED]"]
)
def test_a_mark_that_ends_its_member_is_its_value_alone(mark, patterns):
    """Main read `[mark]},<p` as one span: a list, then the rest of its run."""
    assert _read('{"password":' + mark + "},<p", patterns) == []


@SETS
def test_the_tail_glued_after_a_mark_that_ends_its_member_is_in_clear(patterns):
    """The narrowing ("Newly in clear"): main's first pass already leaves the
    tail glued after a member literal in clear, so after its mark too; a keyed
    neighbour is still read."""
    assert _read('{"password":[REDACTED]},s3cret', patterns) == []
    assert _read('{"password":3600},s3cret', patterns) == [("3600", "PASSWORD")]
    assert _read('{"password":[REDACTED]},token=abc123def', patterns) == [
        ("abc123def", "TOKEN")
    ]


#: Each read on origin/main 2127b8531 by ``find_redaction_spans``, the same in
#: both sets. They read alike before and after #3473, so they guard only a
#: later over-widening of the member literal: not a mark, a list, a mark
#: inside a list, literals, a number, and a mark not after `":`.
NOT_A_MEMBER_LITERAL = [
    ('{"password":[hunter2]},<p', [("[hunter2]},<p", "PASSWORD")]),
    ('{"password":["a","b"]}', [('"a","b"', "PASSWORD")]),
    ('{"password_set":true,"token":null}', []),
    ('{"password":12,"b":"c"}', [("12", "PASSWORD")]),
    ('{"password":["[REDACTED]","x"]}', [('"[REDACTED]","x"', "PASSWORD")]),
    ("password: [REDACTED]},<p", [("[REDACTED]},<p", "PASSWORD")]),
]


@SETS
@pytest.mark.parametrize("text,main", NOT_A_MEMBER_LITERAL)
def test_what_is_no_member_literal_reads_as_main(text, main, patterns):
    assert _read(text, patterns) == main
