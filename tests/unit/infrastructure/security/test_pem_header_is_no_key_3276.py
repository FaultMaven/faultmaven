"""#3276 (part A's blocker): ``private key`` is a key trigger only because
the private key patterns declare their header's words, so the swallowed-key
view (``secret_patterns._swallowed``) took a header as a key and stood in the
key before it. A reading in which that trigger is no key (``_UNKEYED``) is
made beside the first view, never instead of it, and merged after it: every
character main covers stays covered."""

from __future__ import annotations

import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import corpus_texts

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = [SECRET_PATTERNS, SANITIZER_PATTERNS]
_PEM = "-----BEGIN PRIVATE KEY-----"
#: Matches no trigger, so every trigger is a key: the header reading is off.
_NO_WORD = re.compile("(?!)")

#: Main left ``hunter2`` in clear in each. A key swallowed into a span that
#: ends in a header (#3276's instances), then a header that is a span of its
#: own after a reopened key (#3311's named limit), then other letter cases.
HEADER_NO_KEY = [
    f"password=abc\\nuser_token: token2=Zx81kd92Lq{_PEM}hunter2",
    f"secret_2=abc\\nuser_password2: token2=Zx81kd92Lq{_PEM}hunter2",
    f"token2=abc\\nuser_password2: token2=Zx81kd92Lq{_PEM}hunter2",
    f"a_secret=>AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    f'user_token="password": {_PEM}hunter2',
    f"a_secret:\\tAWS_SECRET_ACCESS_KEY: {_PEM}hunter2",  # ``\\t``
    "password=abc\\nuser_token: token2=Zx81kd92Lq-----begin private key-----hunter2",
    "password=abc\\nuser_token: token2=Zx81kd92Lq-----Begin Rsa Private Key-----hunter2",
    "a_secret=>AWS_SECRET_ACCESS_KEY: -----begin private key-----hunter2",
    # The letters ``str.lower`` does not fold, which the patterns read.
    "password=abc\\nuser_token: token2=Zx81kd92Lq-----BEGIN PRİVATE KEY-----hunter2",
    "İ password=abc\\nuser_token: token2=Zx81kd92Lq-----BEGIN PRıVATE KEY-----hunter2",
    # Spans the view joins before the header: the reading is cut from the
    # spans it was given (a first build cut it from the joined ones).
    "db_password=abc,password: hunter1 db_password=abc,password: hunter1 "
    f"a_secret=>AWS_SECRET_ACCESS_KEY: {_PEM}hunter2",
    "db_password=abc,password: hunter1 db_password=abc,password: hunter1 "
    f'user_token="password": {_PEM}hunter2',
    # The same inside a JSON literal: only the decoded level's header
    # reading reads it (#3273 found no pin biting that reading).
    f'{{"log": "user_token=\\"password\\": {_PEM}hunter2"}}',
]

#: Main's view re-reads what follows a header's ``PRIVATE``; a reading that
#: replaced it left these in clear (the plan's first probe).
MAIN_READS = [
    f"{_PEM}BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n",
    f"{_PEM}BEGINPRIVATE KEY-----mysql -pS3cret",
    f"x {_PEM}\nuser_token: >-\n   - AKIAIOSFODNN7EXAMPLE\n",
    f"token=abc -----BEGIN RSA PRIVATE KEY-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0B\n",
    # A header find that joins two spans, one a key the second view reopens:
    # merged before that view, it hid the key (``abc``, the review of the
    # first build).
    'user_token": "\'token2 =  -----BEGIN Private Key-----\\n'
    "a_secret=AKIAIOSFODNN7EXAMPLEclient_secret: abc",
]

#: (text, spans): a typed span that abuts the value a header's key now reads
#: joins it (the one retype class the header fuzz shows: same characters,
#: one span fewer).
JOINS_THE_KEYS_VALUE = [
    (
        "client_secret:,secret_2 - mysql -pS3cret'pwd:\t,"
        "-----BEGIN ENCRYPTED PRIVATE KEY-----AKIAIOSFODNN7EXAMPLE",
        [("SECRET", 14, 23), ("PASSWORD", 34, 45), ("PASSWORD", 46, 104)],
    ),
]


def _covered(spans):
    return {i for s in spans for i in range(s.start, s.end)}


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", HEADER_NO_KEY)
def test_the_key_before_a_header_is_read(text, patterns):
    start = text.index("hunter2")
    assert set(range(start, start + 7)) <= _covered(
        find_redaction_spans(text, patterns)
    )


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", MAIN_READS)
def test_what_main_reads_after_a_header_stays_covered(text, patterns, monkeypatch):
    now = _covered(find_redaction_spans(text, patterns))
    monkeypatch.setattr(secret_patterns, "_UNKEYED_WORD", _NO_WORD)
    assert _covered(find_redaction_spans(text, patterns)) <= now


@pytest.mark.parametrize("patterns", _SETS)
def test_the_reading_never_costs_a_character(patterns, monkeypatch):
    """Every text of the grammar corpus and of this file is covered at least
    where it is covered with the reading finding nothing."""
    texts = corpus_texts() + HEADER_NO_KEY + MAIN_READS
    texts += [t for t, _ in JOINS_THE_KEYS_VALUE]
    now = {t: _covered(find_redaction_spans(t, patterns)) for t in texts}
    monkeypatch.setattr(secret_patterns, "_UNKEYED_WORD", _NO_WORD)
    lost = [t for t in texts if _covered(find_redaction_spans(t, patterns)) - now[t]]
    assert lost == []


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text,spans", JOINS_THE_KEYS_VALUE)
def test_a_typed_span_after_a_header_joins_the_keys_value(text, spans, patterns):
    found = find_redaction_spans(text, patterns)
    assert [(s.entity_type, s.start, s.end) for s in found] == spans


#: The header precedes every stand-in of the reading and is cut by none:
#: nothing that reading keeps can differ from the view's (the cost bar's
#: hostile shapes under one header line).
HEADER_FIRST = f"{_PEM}\npwd=pwd: token: - password: |{{ password: | #\n" * 3


@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", [HEADER_FIRST, "password=abc token2=x hunter2"])
def test_a_text_whose_cuts_it_cannot_change_is_read_once(text, patterns, monkeypatch):
    spans = secret_patterns._find(text, patterns, 0)
    reads = []
    real = secret_patterns._read
    monkeypatch.setattr(
        secret_patterns, "_read", lambda *a: reads.append(a[0]) or real(*a)
    )
    assert secret_patterns._swallowed(text, patterns, spans)[1] == []
    assert len(reads) <= 1


def _replaced(text, patterns, shape):
    out = text
    for span in reversed(find_redaction_spans(text, patterns)):
        out = out[: span.start] + shape.format(span.entity_type) + out[span.end :]
    return out


@pytest.mark.parametrize("shape", ["<{}_ab12>", "[REDACTED]", "<{}>"])
@pytest.mark.parametrize("patterns", _SETS)
@pytest.mark.parametrize("text", HEADER_NO_KEY + MAIN_READS)
def test_a_second_pass_changes_nothing(text, patterns, shape):
    once = _replaced(text, patterns, shape)
    assert _replaced(once, patterns, shape) == once
