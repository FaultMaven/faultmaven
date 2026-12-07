"""#3325: the redaction holds what a secret-dense text costs once. A masked
round re-read every match it already held, and the suffix phase (#3201)
re-settled spans that had not changed, so the candidates held each short
secret three times over: ``pwd=x`` lines just under ``MAX_TEXT_CHARS`` peaked
at 99% of the preparation worker's memory limit in Stage 3."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import corpus_texts

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}

#: A masked round on every line; one whose suffixed key reads only once the
#: address is masked; one a masked round grows; a decoded literal; a
#: swallowed key.
_SHAPES = [
    "pwd=x\n" * 40,
    "password2: hunter2\n" * 10 + "10.0.0.5password2: 12345\n",
    "10.0.0.5mysql -phunter2\n" * 5,
    '{"msg": "{\\"password\\": \\"hunter2\\"}"}\n' * 5,
    "db_password=abc,password: hunter2\n" * 5,
]


@pytest.mark.parametrize("name", sorted(_SETS))
def test_every_merge_reads_each_candidate_once(name, monkeypatch):
    """Each settle merges candidates that hold every match once, however
    many masked rounds and phases read it."""
    merge = secret_patterns._merge
    repeated = []

    def checked(candidates, text):
        if len(set(candidates)) != len(candidates):
            repeated.append(text[:60])
        return merge(candidates, text)

    monkeypatch.setattr(secret_patterns, "_merge", checked)
    for text in _SHAPES + corpus_texts():
        find_redaction_spans(text, _SETS[name])

    assert not repeated, repeated[:5]


def test_a_span_holds_no_instance_dict():
    """Slots: a secret-dense upload holds hundreds of thousands of spans."""
    assert not hasattr(RedactionSpan(0, 1, "PASSWORD"), "__dict__")
