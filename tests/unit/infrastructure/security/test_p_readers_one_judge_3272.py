"""#3272's S2b: the MySQL `-p` reader and the argument-list reader read a
value with their own extent (a shell word, a list element) and are judged
after the match by the keyed values' one judge (``_exempt``), not by
lookaheads. An exempt value is no span and the read goes on to the next
`-p`; a `-p` value is judged as typed (case-sensitive), a port is exempt; a
run is judged without the judge's trailing punctuation (`:`, `!` and `?` are
not); and a quote that does not close is a character of the words before
a `-p`, as the extent rule reads an unclosed quote."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: An exempt value, then a secret: main ended the read at the exempt value
#: (unless quoted or placeholder-shaped); the judge skips it and reads on.
_EXEMPT_THEN_SECRET = [
    ("mysql -p3306 -pS3cret", ["S3cret"]),
    ("mysql -p3306:3306/tcp -pS3cret", ["S3cret"]),
    ("mysql -p${PW} -pS3cret", ["S3cret"]),
    ("mysql -p$(cat /x) -pS3cret", ["S3cret"]),
    ("mysql -pexpired. -pS3cret", ["S3cret"]),
    ("mysql -p<PASSWORD_ab12> -pS3cret", ["S3cret"]),
    ("mysql -p[REDACTED:password] -u root -pS3cret", ["S3cret"]),
    ('mysql "-p3306" -pS3cret', ["S3cret"]),
    ("mysql -p'yes' \\\n  -pS3cret", ["S3cret"]),
    ('["mysql", "-p3306", "-pS3cret"]', ["S3cret"]),
    ('["mysql", "-p${PW}", "db", "-pS3cret"]', ["S3cret"]),
    ("[mysql, -p3306, db, -pS3cret]", ["S3cret"]),
    ("['mysql', '-ptrue', '-pS3cret']", ["S3cret"]),
]


@pytest.mark.parametrize("text,read", _EXEMPT_THEN_SECRET)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_exempt_value_is_skipped_and_the_read_goes_on(name, text, read):
    assert _read(text, _SETS[name]) == read


#: An exempt value that holds a client ends the read, as on main, so that
#: client starts its own: the shell runs a substitution in double quotes.
_A_CLIENT_IN_AN_EXEMPT_VALUE = [
    ('mysql -h db -pA -p"$(mysql -h vault -pS3cret -N -e q)" app', ["A", "S3cret"]),
    ('mysql "-pA" "-p$(mysql -pS3cret)"', ["A", "S3cret"]),
    ('mysql -p3306 -p"$(mysql -pS3cret)"', ["S3cret"]),
]


@pytest.mark.parametrize("text,read", _A_CLIENT_IN_AN_EXEMPT_VALUE)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_client_in_an_exempt_value_starts_its_own_read(name, text, read):
    found = _read(text, _SETS[name])
    assert all(any(value in span for span in found) for value in read), found


#: A quoted part the word runs on after is the password's, judged whole: a
#: shell reads `"-p3306".` as the password `3306.`.
_A_WORD_AFTER_THE_QUOTE = [
    ('mysql "-p3306". db', ['3306".']),
    ('mysql "-ptrue". db', ['true".']),
    ("mysql '-p${PW}'. db", ["${PW}'."]),
    ('mysql -p"true". db', ['"true".']),
    ('mysql "-ptrue";mysql -pQz7', ['true"', "Qz7"]),
]


@pytest.mark.parametrize("text,read", _A_WORD_AFTER_THE_QUOTE)
def test_a_quoted_part_the_word_runs_on_after_is_judged_whole(text, read):
    assert _read(text, SECRET_PATTERNS) == read


#: A delimited value's closing quote and the shell-word tail it consumes
#: (`,;)]}`) leave the next word to the chain (Fable's F1).
_AFTER_A_DELIMITED_VALUE = [
    ('mysql "-pA", -pQz7', ["A", "Qz7"]),
    ('mysql -p"A") -pQz7', ["A", "Qz7"]),
    ("mysql -p'A'; -pQz7", ["A", "Qz7"]),
    ('mysql "-p3306"} -pQz7', ["Qz7"]),
]


@pytest.mark.parametrize("text,read", _AFTER_A_DELIMITED_VALUE)
def test_a_delimited_value_leaves_the_next_word_to_the_chain(text, read):
    assert _read(text, SECRET_PATTERNS) == read


#: A `-p` value is judged as typed: a status word is lower case (Fable's F2).
_AS_TYPED = [
    ("mysql -pYES db", ["YES"]),
    ("mysql -pMissing db", ["Missing"]),
    ('mysql -p"Rotated" db', ["Rotated"]),
    ('["mysql", "-pTrue"]', ["True"]),
    ("mysql -pyes db", []),
    ("mysql -ptrue, db", []),
    ('["mysql", "-pnull"]', []),
]


@pytest.mark.parametrize("text,read", _AS_TYPED)
def test_a_p_value_is_judged_as_typed(text, read):
    assert _read(text, SECRET_PATTERNS) == read


#: One punctuation set, the judge's: `.,;)]}'"` and a backtick are dropped
#: for judging; `:`, `!` and `?` are the value's, so a status word before
#: them is read (the keyed reader's named over-read since S2a). A bind `?`
#: and `:pwd` are references.
_PUNCTUATION = [
    ("mysql -pyes. db", []),
    ("mysql -p3306, db", []),
    ("mysql -pno! db", ["no!"]),
    ("mysql -pexpired: db", ["expired:"]),
    ("mysql -pyes? db", ["yes?"]),
    ("mysql -p? db", []),
    ("mysql -p:pwd db", []),
]


@pytest.mark.parametrize("text,read", _PUNCTUATION)
def test_one_punctuation_set_judges_a_run(text, read):
    assert _read(text, SECRET_PATTERNS) == read


#: A1: a keyed value's delimiting tail leaves a stray quote in clear, and a
#: quote that does not close ended the command's words before `-p` on main.
_AN_UNCLOSED_QUOTE = [
    "mysql -u root password: 'a b'\"} -pS3cret",
    'mysql -u root password: \\"S3cr3t!\\"\' -pS3cret',
    'mysql -u root passwd: [x]" -pS3cret',
    'mysql -u root "unclosed -pS3cret',
    "mysqldump -u root 'it -pS3cret db",
]


@pytest.mark.parametrize("text", _AN_UNCLOSED_QUOTE)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_unclosed_quote_does_not_end_the_words_before_a_p(name, text):
    assert "S3cret" in _read(text, _SETS[name])
    assert failing_shapes(text, _SETS[name], redact_spans) == []


#: A masked round's stand-in after a quoted argument is an angle name, not a
#: redirection, as a written placeholder is (Fable's F3).
_SETTLES = [
    'mysqldump "-pZ"` password="rZ8"',
    "mariadb '-pQ'. -p'rZ8'",
    'mysql \\"-p5\\"password: \\"306\\"',
    'mysql "-p${PW}"<x> -pQz7',
]


@pytest.mark.parametrize("text", _SETTLES)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_quoted_argument_before_an_angle_name_settles(name, text):
    assert failing_shapes(text, _SETS[name], redact_spans) == []


def test_both_p_readers_are_judged_by_the_one_judge():
    """Each `-p` reader holds the judge's groups, under ``p_flag``; no
    lookahead exemption is left in it."""
    readers = [
        p for p in SECRET_PATTERNS if p.then is not None and p.entity_type == "PASSWORD"
    ]
    assert len(readers) == 2
    for pattern in readers:
        for regex in (pattern.regex, pattern.then):
            index = secret_patterns._judge_index(regex)
            assert index is not None and index[-1], regex.pattern[:40]
    for retired in ("_not_the_whole_value", "_NOT_A_STATUS", "_NOT_A_PORT",
                    "_NOT_A_REFERENCE", "_VALUE_BODY", "_PLACEHOLDER", "_exempt_to",
                    "_READ_VALUE", "_QUOTED_END"):  # fmt: skip
        assert not hasattr(secret_patterns, retired), retired
