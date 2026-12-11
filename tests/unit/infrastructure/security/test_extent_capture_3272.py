"""#3272: a keyed value is read by one extent capture (`_EXTENT`) and judged
whole by one post-match judge (`_exempt`), as "Keyed Secret Values" in
``docs/architecture/security/case-scoped-pii-redaction.md`` states. The rows
pin what the capture and the judge decide that no older file pins: the run
judged with a mark's or a reference's own closers, a shell concatenation as
a run, the closed mark set, the list form's ends, and the named limits."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    is_reference,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import (
    ROWS,
    bare,
    covered,
    failing_shapes,
    occurrences,
)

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
    # them, which main exempted, is read (a named over-read).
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
    # A key whose word opens a string takes the string's rest, judged as a
    # quoted value's content; where its close does not delimit, the value
    # is a run.
    ('"Env": ["MYSQL_ROOT_PASSWORD=no way out", "X=1"]', ["no way out"]),
    ("env=['PASSWORD=a b', 'X=1']", ["a b"]),
    ('{"msg": "password: x"}', ["x"]),
    ('echo "TOKEN=${{ secrets.T }}" >> f', []),
    ('"password=a b"cd', ["a"]),
    # A key glued to a word opens its string as a compound key, so it keeps
    # the count guard (#654); a dotted or dashed one opens it as a bare key.
    ('{"msg":"failed_password: 520"}', []),
    ('["DB_PASSWORD=12345"]', []),
    ('["DB_PASSWORD=1234567"]', ["1234567"]),
    ("'spring.datasource.password=no way out' ", ["no way out"]),
    # `[` after its close opens no next item: a pass writes a mark there over
    # text that was no tail (`"}10.0.0.5`), so the string stays a run.
    ('"pwd:no "}[REDACTED:ip_address]', []),
    ('"pwd:a b"},{"x":1}', ["a b"]),
    # A closed value that is exempt reads nothing, and what is glued after
    # its close is no value of its key (main read it by its run, ruling 8);
    # a keyed next item is read.
    ('"secret=null"}{Qab,cd9', []),
    ('{"msg":"secret=null"}{"password":"hunter2"}', ["hunter2"]),
    # An escaped line break is content (a named over-read).
    ('{"cfg": "password: Tr0ub4dor\\nport: 5432"}', ["Tr0ub4dor\\nport: 5432"]),
    ('{"msg": "password: Tr0ub4dor&3"}', ["Tr0ub4dor&3"]),
    # A quoted key opens no string, and a key inside one does not start it.
    ('{"password" : abc, "user": "bob"}', ["abc,"]),
    ('msg="user=bob password=hunter2 battery" x', ["hunter2"]),
    # A JSON member's literal ends at its member; anything else is a run.
    ('{"password_set":true,"token":null}', []),
    ('{"password":12,"b":"c"}', ["12"]),
    ('{"token":<TOKEN_ab12>,"a":1}', []),
    ('{"token":nullx,"a":1}', ['nullx,"a":1}']),
    ('"token":true,S3cret"', ['true,S3cret"']),
    ('{"pwd":x]y}', ["x]y}"]),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, values", READ, ids=[t for t, _ in READ])
def test_a_keyed_value_reads_as_the_spec_states(name, text, values):
    assert _read(text, _SETS[name]) == values


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", [t for t, _ in READ])
def test_every_row_is_idempotent(name, text):
    assert failing_shapes(text, _SETS[name], redact_spans) == []


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_mark_written_after_an_opened_strings_close_opens_nothing(name):
    """The critique fuzz (seed 12): a pass masks the address glued after the
    close, and the second pass must not open the string the first read as a
    run."""
    assert failing_shapes('"pwd:no "}10.0.0.5', _SETS[name], redact_spans) == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize(
    "text, values, once",
    [
        ('"pwd:a pwd=")}"', ["a pwd=", ")}"], '"pwd:[REDACTED]"[REDACTED]"'),
        ('"pwd:`\'pwd=")}";', ["`'pwd=", ")}"], '"pwd:[REDACTED]"[REDACTED]";'),
        ('"pwd:a\'pwd=",;";', ["a'pwd=", ",;"], '"pwd:[REDACTED]"[REDACTED]";'),
    ],
)
def test_a_key_ending_an_opened_string_is_redacted_further_by_a_second_pass(
    name, text, values, once
):
    """Named limit (ruling 9): the quote closing an opened string also opens
    the value of a key that ends the string, so a pass reads the string and
    its tail as two values, and a second pass, meeting a mark after the
    close, reads one run. It only redacts more, and a third pass changes
    nothing. Main read these as it reads the second pass's text. A fix
    turns ``failing_shapes`` to ``[]`` here and moves this pin."""
    patterns = _SETS[name]
    assert _read(text, patterns) == values
    assert failing_shapes(text, patterns, redact_spans) == [
        "bare",
        "marker",
        "placeholder",
    ]
    assert redact_spans(text, patterns, bare) == once
    twice = redact_spans(once, patterns, bare)
    assert twice == '"pwd:[REDACTED]'
    assert redact_spans(twice, patterns, bare) == twice


_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcDEF123ghiJKL456mno"


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_token_glued_to_a_key_is_redacted_further_by_a_second_pass(name):
    """Named limit, ruling 9's second shape (#3273), older than S2: a
    provider token glued to the next key reads as two values, and a second
    pass reads the two placeholders as one. It only redacts more; a fix that
    keeps a token's one placeholder (#1980) cannot cure it."""
    patterns = _SETS[name]
    text = f'pwd:{_JWT}token="}}'
    assert _read(text, patterns) == [f"{_JWT}token=", '"}']
    assert failing_shapes(text, patterns, redact_spans) == [
        "bare",
        "marker",
        "placeholder",
    ]
    twice = redact_spans(redact_spans(text, patterns, bare), patterns, bare)
    assert twice == "pwd:[REDACTED]"
    assert redact_spans(twice, patterns, bare) == twice


def test_a_mark_is_a_reference_and_an_authors_bracketed_word_is_not():
    """``is_reference`` takes the closed mark set: what a pass wrote is a
    reference, an author's `[db_password]` in a runbook is not (the runbook
    validator warns on it, as before)."""
    assert is_reference("[k8s_secret]")
    assert is_reference("[REDACTED:password]")
    assert not is_reference("[db_password]")


def test_feeding_the_old_lookahead_back_fails_the_corpus(monkeypatch):
    """#3272's pin: before S2a a value was exempt when an exempt shape began
    it, a lookahead at the value's start (`password: "no way out"` was the
    status word `no`). Fed back as a judge of the value's first word, it
    leaves corpus secrets in clear; the judge of the whole value leaves
    none."""
    judge = secret_patterns._exempt_content

    def first_word(value, match, quoted, index):
        return judge((value.split() or [value])[0], match, quoted, index)

    def leaking():
        return [
            row.text
            for row in ROWS
            if row.secrets
            and not row.known
            and occurrences(row.text, row.secrets)
            - covered(find_redaction_spans(row.text, SECRET_PATTERNS))
        ]

    assert leaking() == []
    monkeypatch.setattr(secret_patterns, "_exempt_content", first_word)
    assert 'password: "no way out".' in leaking()
