"""The secret grammar's acceptance bar (#3268; the owner's ruling of
2026-12-04 on Queue #2853, item c), on the realistic corpus
(``grammar_corpus.py``), against main's reading captured by
``tests/eval/secret_grammar/grammar_bar.py capture`` into ``grammar_baseline.json``:

1. no character main covered is lost, but a marked row's edge delimiters;
2. every marked secret is covered, but the rows ``known`` to leak;
3. no negative gets a secret-typed span and no ``clear`` part is covered,
   but the rows ``known`` to over-redact;
4. no text main was idempotent on stops being so;
5. the baseline is current for the corpus.

``known`` is strict: a row that no longer fails is pruned with its fix. A
recapture is part of a PR only when the PR says why (a row added, a ruled
exemption), naming each loss it accepts. CI never calls git.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    NETWORK_ADDRESS_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import (
    ROWS,
    corpus_texts,
    covered,
    crc,
    excusable,
    idempotent,
    occurrences,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

BASELINE = json.loads(
    pathlib.Path(__file__).with_name("grammar_baseline.json").read_text()
)
SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
TEXTS = {crc(text): text for text in corpus_texts()}
MARKED = {crc(row.text): row for row in ROWS if row.secrets}
ADDRESSES = {p.entity_type for p in NETWORK_ADDRESS_PATTERNS}

#: Text -> (reason, ruling or PR): a loss accepted on an unmarked text.
EXCUSED_LOSSES: dict = {}


def _losses(name: str, patterns) -> list:
    """Each corpus text that loses a character main covered."""
    lost = []
    for key, pairs in BASELINE["spans"][name].items():
        text, main = TEXTS[key], [RedactionSpan(a, b, "") for a, b in pairs]
        gone = covered(main) - covered(find_redaction_spans(text, patterns))
        if key in MARKED:
            gone -= excusable(text, main, MARKED[key].secrets)
        if gone and text not in EXCUSED_LOSSES:
            lost.append(text)
    return lost


@pytest.mark.parametrize("name", SETS)
def test_no_value_character_main_covered_is_lost(name):
    assert _losses(name, SETS[name]) == []


def _settle_unmasked(text, patterns, candidates, scanned):
    return secret_patterns._merge(candidates, text)


#: Test 1's positive control: each reading switched off loses a realistic
#: row, named by a fragment of it.
LAYERS = [
    ("suffix phase", None, None, "fake-redis-pass-09"),
    ("swallowed-key view", "_swallowed", lambda t, p, spans: spans, "sentinelPassword"),
    ("decoded reading", "_DECODED_LEVELS", 0, '\\"password\\":\\"correct horse'),
    ("masked rounds", "_settle", _settle_unmasked, "login user=bob password="),
]


@pytest.mark.parametrize("layer,attribute,value,fragment", LAYERS)
def test_each_reading_switched_off_loses_a_named_row(
    layer, attribute, value, fragment, monkeypatch
):
    [row] = [r.text for r in ROWS if fragment in r.text]
    assert row not in _losses("secret", SECRET_PATTERNS)
    patterns = SECRET_PATTERNS
    if attribute is None:
        patterns = tuple(p for p in SECRET_PATTERNS if not p.suffix)
    else:
        monkeypatch.setattr(secret_patterns, attribute, value)
    assert row in _losses("secret", patterns), layer


def _leaks(row, patterns) -> bool:
    spans = find_redaction_spans(row.text, patterns)
    return bool(occurrences(row.text, row.secrets) - covered(spans))


@pytest.mark.parametrize("name", SETS)
def test_every_marked_secret_is_covered(name):
    leaking = [r.text for r in ROWS if r.secrets and _leaks(r, SETS[name])]
    known = [r.text for r in ROWS if r.secrets and r.known]
    assert [text for text in leaking if text not in known] == []
    assert [text for text in known if text not in leaking] == []  # now covered


def _over_redacts(row, patterns) -> bool:
    spans = [
        span
        for span in find_redaction_spans(row.text, patterns)
        if span.entity_type not in ADDRESSES
    ]
    if not row.secrets and spans:
        return True
    return bool(covered(spans) & occurrences(row.text, row.clear))


@pytest.mark.parametrize("name", SETS)
def test_no_negative_is_redacted(name):
    over = [r.text for r in ROWS if _over_redacts(r, SETS[name])]
    known = [r.text for r in ROWS if not r.secrets and r.known]
    assert [text for text in over if text not in known] == []
    assert [text for text in known if text not in over] == []  # now clear


def _new_idempotency_failures(pairs, patterns) -> list:
    """Each text of ``pairs`` (text, main was idempotent) that is not now."""
    return [
        text
        for text, was in pairs
        if was and not idempotent(text, patterns, redact_spans)
    ]


@pytest.mark.parametrize("name", SETS)
def test_no_new_idempotency_failure(name):
    failing = set(BASELINE["not_idempotent"][name])
    pairs = [(text, key not in failing) for key, text in TEXTS.items()]
    assert _new_idempotency_failures(pairs, SETS[name]) == []


def test_without_the_masked_rounds_a_glued_client_is_not_idempotent(monkeypatch):
    """Test 4's positive control: a client glued to an address."""
    pairs = [("10.0.0.5mysql -phunter2", True)]
    assert _new_idempotency_failures(pairs, SANITIZER_PATTERNS) == []
    monkeypatch.setattr(secret_patterns, "_settle", _settle_unmasked)
    assert _new_idempotency_failures(pairs, SANITIZER_PATTERNS) == [pairs[0][0]]


def test_the_baseline_is_current_for_the_corpus():
    """An edited or added row fails here: capture again, from the repository
    root: ``python -m tests.eval.secret_grammar.grammar_bar capture --ref
    origin/main``."""
    assert re.fullmatch(r"[0-9a-f]{40} \S.*", BASELINE["commit"])  # sha subject
    for name in SETS:
        assert set(BASELINE["spans"][name]) == set(TEXTS), "capture again"
        assert set(BASELINE["not_idempotent"][name]) <= set(TEXTS)
    assert len(TEXTS) >= 750
    assert sum(bool(s) for s in BASELINE["spans"]["secret"].values()) >= 300
    assert (
        sum(not r.secrets for r in ROWS) >= 60
        and sum(bool(r.secrets) for r in ROWS) >= 60
    )
