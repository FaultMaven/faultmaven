"""#3272: a keyed value is read by one extent capture (`_EXTENT`) and judged
whole by one post-match judge (`_exempt`), as "Keyed Secret Values" in
``docs/architecture/security/case-scoped-pii-redaction.md`` states. The rows
pin what the capture and the judge decide that no older file pins: the run
judged with a mark's or a reference's own closers, a shell concatenation as
a run, the closed mark set, the list form's ends, and the named limits."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    is_reference,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _read(text: str, patterns) -> list[str]:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: Each text and the values one pass reads in it, on both sets.
READ = [
    # The run is judged with up to two of its closing brackets kept, so a
    # mark's own `]` and a reference's `)` count; past them it is punctuation.
    ("password: [REDACTED]]}", []),
    ("password: [REDACTED:password]),", []),
    ("password=$(cat x))", []),
    ("password: ${X}))", []),
    # `!`, `?` and `:` are not trailing punctuation: a status word before
    # them, which main exempted, is read (a named over-read, S2b's).
    ("password: no!", ["no!"]),
    ("login failed: token: expired: retry in 5s", ["expired:"]),
    # A shell concatenation is not a next item: the tail is one run.
    ("password='p@ss'\"'\"'w0rd'", ["'p@ss'\"'\"'w0rd'"]),
    ("password: 'a'\"'\"' b'", ["'a'\"'\"'"]),
    # The mark set is closed: a placeholder type, lower-cased, is a mark;
    # any other bracketed word is text.
    ("password: [k8s_secret]", []),
    ("password: [api_key]", []),
    ("password: [hunter2]", ["hunter2"]),
    ("password: [info]", ["info"]),
    ("password: [Password]", ["Password"]),
    # A placeholder is ASCII: a non-ASCII word in angle brackets is a value.
    ("password: <Hünter2>", ["<Hünter2>"]),
    ('password: "<Pässwort>"', ["<Pässwort>"]),
    # The list form: a list is read whole unless every element is exempt; a
    # quote that does not close on the line, or a bare `[`, ends it, and the
    # value is a run.
    # A key inside the list is read again by the swallowed-key view, whose
    # span takes the brackets.
    ("password: [a, token: b]", ["[a, token: b]"]),
    ("password: [${X}, <a>]", []),
    ("password: [${X}, hunter2]", ["${X}, hunter2"]),
    ('password: ["a, b]', ['["a,']),
    ("password: [a [b] c]", ["[a"]),
    # An empty value has nothing to read.
    ('password: ""', []),
    ("password: ''", []),
    ("password: []", []),
    # The named limit N1: after a delimited value and its delimiting tail,
    # nothing glued is the key's value, whatever opener starts it; a keyed
    # next item is read.
    ('password: [yes],"S3cret9"', []),
    ('password=[a],"b"', ["a"]),
    ('password: \\"hunter2\\","S3cret9"', ["hunter2"]),
    ('password: \\"hunter2\\"}[info]S3cret', ["hunter2"]),
    ('password: \\"hunter2\\"}[REDACTED]S3cret', ["hunter2"]),
    ('password: \\"hunter2\\",{S3cret!', ["hunter2"]),
    ('password: \\"yes\\","token":"abc123xyz"', ["abc123xyz"]),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, values", READ, ids=[t for t, _ in READ])
def test_a_keyed_value_reads_as_the_spec_states(name, text, values):
    assert _read(text, _SETS[name]) == values


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", [t for t, _ in READ])
def test_every_row_is_idempotent(name, text):
    assert failing_shapes(text, _SETS[name], redact_spans) == []


def test_a_mark_is_a_reference_and_an_authors_bracketed_word_is_not():
    """``is_reference`` takes the closed mark set: what a pass wrote is a
    reference, an author's `[db_password]` in a runbook is not (the runbook
    validator warns on it, as before)."""
    assert is_reference("[k8s_secret]")
    assert is_reference("[REDACTED:password]")
    assert not is_reference("[db_password]")
