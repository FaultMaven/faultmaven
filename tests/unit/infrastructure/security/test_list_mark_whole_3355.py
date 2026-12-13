"""#3355 step B: the list judge reads a mark a pass wrote whole
(``_BARE_PART`` in ``secret_patterns.py``). Main cut a bare value's spaced
expression at a mark's bracket, so `-p$(mysql -p'[REDACTED]')` was read as a
value after a first pass and the second pass changed the text. Each row at
JSON depths 0-2, in both pattern sets.
"""

from __future__ import annotations

import json

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


_CASES = [(n, d) for n in _SETS for d in range(3)]


@pytest.mark.parametrize("name,depth", _CASES)
def test_a_marked_value_reads_the_same_on_a_second_pass(name, depth):
    """The row of #3355's walk: main read `QC0` and `X]` but failed the
    `bare` and `marker` shapes, its second pass reading `$(mysql -p'`."""
    text = _escaped("[mysql, -p$(mysql -p'QC0'), -p$(cat mysql), -pX]", depth)
    assert _read(text, _SETS[name]) == ["QC0", "X]"]
    assert failing_shapes(text, _SETS[name], redact_spans) == []


@pytest.mark.parametrize("name,depth", _CASES)
def test_a_mark_in_a_spaced_value_is_exempt_with_it(name, depth):
    """The first pass's output: the spaced value is exempt, the next is read."""
    text = _escaped("[mysql, -p$(mysql -p'[REDACTED]'), -pX]", depth)
    assert _read(text, _SETS[name]) == ["X]"]


@pytest.mark.parametrize("name,depth", _CASES)
def test_a_mark_reads_as_its_placeholder_twin(name, depth):
    """Main read `$(echo S3cret` only through the cut at the mark's bracket;
    with the mark spelled as a placeholder it reads nothing, as now."""
    patterns = _SETS[name]
    text = _escaped("[mysql, -p$(echo S3cret[REDACTED])]", depth)
    twin = _escaped("[mysql, -p$(echo S3cret<REDACTED>)]", depth)
    assert _read(text, patterns) == _read(twin, patterns) == []


@pytest.mark.parametrize("name,depth", _CASES)
def test_a_bracketed_word_that_is_no_mark_stays_a_value(name, depth):
    """Only a mark is read whole: `[hunter2]` is text, so the value is read."""
    text = _escaped("[mysql, -p$(mysql -p'[hunter2]')]", depth)
    assert _read(text, _SETS[name]) == [_escaped("$(mysql -p'[hunter2]')", depth)]
