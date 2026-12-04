"""The secret grammar's acceptance bar (#3268; the owner's ruling of
2026-12-04 on Queue #2853, item c), on the realistic corpus
(``grammar_corpus.py``). ``grammar_baseline.json`` is a golden file: what
the grammar on ``main`` reads in each corpus text, written by
``python -m tests.eval.secret_grammar.grammar_bar capture``.

1. each text's covered characters, per set, equal the baseline's;
2. every marked secret is covered, but the rows ``known`` to leak;
3. no negative gets a secret-typed span and no ``clear`` part is covered,
   but the rows ``known`` to over-redact;
4. the texts that are not idempotent are the baseline's, and those are the
   ones named in ``NOT_IDEMPOTENT_ON_MAIN``;
5. the baseline is current for the corpus.

So a grammar PR that changes any reading recaptures in the same PR, and the
JSON diff is the change a review reads. The capture is the gate: it
compares with the baseline committed on ``origin/main`` and refuses a text
that loses a character unless the loss is named (``accepted_losses``); on a
marked row a loss of edge delimiters only is accepted. Parallel grammar PRs
fail in the merge queue after the first merges: rebase, then recapture.
``known`` is strict too: a row that no longer fails is pruned with its fix.
CI never calls git.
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
from tests.eval.secret_grammar.grammar_bar import reading, settle
from tests.unit.infrastructure.security.grammar_corpus import (
    ROWS,
    corpus_texts,
    covered,
    crc,
    excusable,
    idempotent,
    occurrences,
)
from tests.unit.infrastructure.security.test_secret_patterns_1980 import _GL

pytestmark = [pytest.mark.unit, pytest.mark.security]

BASELINE = json.loads(
    pathlib.Path(__file__).with_name("grammar_baseline.json").read_text()
)
SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
TEXTS = {crc(text): text for text in corpus_texts()}
ADDRESSES = {p.entity_type for p in NETWORK_ADDRESS_PATTERNS}
RECAPTURE = (
    "the reading changed: python -m tests.eval.secret_grammar.grammar_bar capture"
)

#: Main's own idempotency failures, each with its issue.
NOT_IDEMPOTENT_ON_MAIN = {
    f"git clone https://glpat-{_GL}@gitlab.com/acme/app.git": "#3270",
}


def _spans(pairs) -> list:
    return [RedactionSpan(a, b, "") for a, b in pairs]


def _differing(name: str, patterns) -> list:
    """Each corpus text whose covered characters are not the baseline's."""
    return [
        TEXTS[key]
        for key, pairs in BASELINE["spans"][name].items()
        if covered(_spans(pairs)) != covered(find_redaction_spans(TEXTS[key], patterns))
    ]


@pytest.mark.parametrize("name", SETS)
def test_every_text_reads_as_the_baseline_records(name):
    assert _differing(name, SETS[name]) == [], RECAPTURE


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
    assert row not in _differing("secret", SECRET_PATTERNS)
    patterns = SECRET_PATTERNS
    if attribute is None:
        patterns = tuple(p for p in SECRET_PATTERNS if not p.suffix)
    else:
        monkeypatch.setattr(secret_patterns, attribute, value)
    assert row in _differing("secret", patterns), layer
    main = covered(_spans(BASELINE["spans"]["secret"][crc(row)]))
    assert main - covered(find_redaction_spans(row, patterns)), layer  # a loss


def test_the_capture_refuses_an_unnamed_loss_and_writes_nothing(tmp_path, monkeypatch):
    """The gate's positive control, in process: the decoded reading off
    loses a marked secret; the compare refuses it until it is named."""
    [row] = [r.text for r in ROWS if '\\"password\\":\\"correct horse' in r.text]
    monkeypatch.setattr(secret_patterns, "_DECODED_LEVELS", 0)
    new = reading(secret_patterns, [row])
    out = tmp_path / "baseline.json"
    assert settle(out, BASELINE, new, {}, "base") == [crc(row)]
    assert not out.exists()
    assert settle(out, BASELINE, new, {crc(row): "ruled"}, "base") == []
    written = json.loads(out.read_text())
    assert written["accepted_losses"] == {crc(row): "ruled"}
    assert written["base"] == "base"


def test_a_marked_rows_opening_bracket_and_quote_are_excusable():
    """``excusable`` at a span's start: main's ``['correct`` read as the
    whole secret gives up ``['`` only; a span that drops the secret's first
    character is not excused, and an unmarked text gets no excuse."""
    [row] = [r for r in ROWS if r.text == "password: ['correct horse battery']"]
    main = _spans(BASELINE["spans"]["secret"][crc(row.text)])
    at, size = row.text.index(row.secrets[0]), len(row.secrets[0])
    for start, excused in ((at, True), (at + 1, False)):
        gone = covered(main) - covered([RedactionSpan(start, at + size, "")])
        assert gone and (gone <= excusable(row.text, main, row.secrets)) is excused
    assert excusable(row.text, main, ()) == set()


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


def _not_idempotent(texts, patterns) -> list:
    return [text for text in texts if not idempotent(text, patterns, redact_spans)]


@pytest.mark.parametrize("name", SETS)
def test_idempotency_is_as_the_baseline_records(name):
    failing = {TEXTS[key] for key in BASELINE["not_idempotent"][name]}
    assert set(_not_idempotent(TEXTS.values(), SETS[name])) == failing, RECAPTURE


@pytest.mark.parametrize("name", SETS)
def test_mains_idempotency_failures_are_named(name):
    failing = {TEXTS[key] for key in BASELINE["not_idempotent"][name]}
    assert failing == set(NOT_IDEMPOTENT_ON_MAIN)


def test_without_the_masked_rounds_a_glued_client_is_not_idempotent(monkeypatch):
    """Test 4's positive control: a client glued to an address."""
    text = "10.0.0.5mysql -phunter2"
    assert _not_idempotent([text], SANITIZER_PATTERNS) == []
    monkeypatch.setattr(secret_patterns, "_settle", _settle_unmasked)
    assert _not_idempotent([text], SANITIZER_PATTERNS) == [text]


def test_the_baseline_is_current_for_the_corpus():
    """An edited or added row fails here: capture again."""
    assert re.fullmatch(r"[0-9a-f]{40} \S.*", BASELINE["base"])  # sha subject
    assert set(BASELINE["accepted_losses"]) <= set(TEXTS)
    for name in SETS:
        assert set(BASELINE["spans"][name]) == set(TEXTS), RECAPTURE
        assert set(BASELINE["not_idempotent"][name]) <= set(TEXTS)
    assert len(TEXTS) >= 750
    assert sum(bool(s) for s in BASELINE["spans"]["secret"].values()) >= 300
    assert (
        sum(not r.secrets for r in ROWS) >= 60
        and sum(bool(r.secrets) for r in ROWS) >= 60
    )
