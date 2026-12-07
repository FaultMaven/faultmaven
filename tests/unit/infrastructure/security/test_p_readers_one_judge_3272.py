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


#: An exempt value, then a secret: main ended a command's read at the exempt
#: value (unless quoted or placeholder-shaped); the judge skips it and reads
#: on. A list keeps main's rule (``_A_LIST_ENDS``).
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
]


@pytest.mark.parametrize("text,read", _EXEMPT_THEN_SECRET)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_exempt_value_is_skipped_and_the_read_goes_on(name, text, read):
    assert _read(text, _SETS[name]) == read


#: A read that starts inside an exempt value ends the read before it, so it
#: is the scan's next: the shell runs a substitution in double quotes. A
#: substitution's opening is over-read when the read inside it took its
#: closing quote (the masked round reads that quote as unclosed).
_A_READ_IN_AN_EXEMPT_VALUE = [
    ('mysql -h db -pA -p"$(mysql -h vault -pS3cret -N -e q)" app', ["A", "S3cret"]),
    ('mysql "-pA" "-p$(mysql -pS3cret)"', ["A", 'S3cret)"']),
    ('mysql -p3306 -p"$(mysql -pS3cret)"', ['"$(mysql', 'S3cret)"']),
    ('mysql -pA -p"$(mysql -pS3cret)" -pT0p', ["A", '"$(mysql', 'S3cret)"', "T0p"]),
]


@pytest.mark.parametrize("text,read", _A_READ_IN_AN_EXEMPT_VALUE)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_read_in_an_exempt_value_is_the_next(name, text, read):
    assert _read(text, _SETS[name]) == read


#: A client name no read starts at is skipped with its value (the review of
#: S2b's client rule: a name in a substitution, a placeholder, a list).
_A_NAME_NO_READ_STARTS_AT = [
    'mysql "-p$(cat mysql)" -pS3cret',
    "mysql -p<mysql> -pS3cret",
    "mysql '-p${mysql}' -pS3cret",
    "mysql '-p$(cat mysql)' -pS3cret",
    'mysql -p"$(vault read mysql)" -pS3cret -h db',
    'mysql -p"$(cat /x | mysql)" -pS3cret',
    'mysql -p"$(MYSQL.EXE)" -pS3cret',
    "mysql -p${mysql} -pS3cret",
    "mysql -p$(mysql) -pS3cret",
    'mysql -p3306 -p"$(get mysql)" -pS3cret',
    '["mysql", "-p<mysql>", "-pS3cret"]',
    "[mysql, -p<mysql>, -pS3cret]",
]


@pytest.mark.parametrize("text", _A_NAME_NO_READ_STARTS_AT)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_client_name_no_read_starts_at_is_skipped(name, text):
    assert _read(text, _SETS[name]) == ["S3cret"]


#: In an argument list an exempt element ends the read unless it is
#: placeholder-shaped, as on main (Fable's re-cut of S2b).
_A_LIST_ENDS = [
    ('["mysql", "-p3306", "-pS3cret"]', []),
    ("[mysql, -p3306, db, -pS3cret]", []),
    ("['mysql', '-ptrue', '-pS3cret']", []),
    ('["mysql", "-p$(cat mysql)", "-pS3cret"]', []),
    ("[mysql, -p<password>, -pS3cret]", ["S3cret"]),
    ('["mysql", "-p<PASSWORD_ab12>", "-pS3cret"]', ["S3cret"]),
    ('["mysql", "-p[REDACTED:password]", "-pS3cret"]', ["S3cret"]),
    ('["mysql", "-p${PW}", "db", "-pS3cret"]', []),
    ('["mysqladmin", "-p{{mysql}}", "-pS3cret"]', []),
    # The one angle-name spelling: a blank inside is still placeholder-shaped
    # (main's list rule read no blank in a name, so it left `S3cret` clear).
    ("[mysql, -p<my password>, -pS3cret]", ["S3cret"]),
]


@pytest.mark.parametrize("text,read", _A_LIST_ENDS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_list_read_ends_at_an_exempt_element_not_a_placeholder(name, text, read):
    assert _read(text, _SETS[name]) == read


#: A shell word's span inside a list takes the next separator (`B),`): a list
#: read going on past an exempt element read the merged element on a masked
#: round (review 3 of S2b; Fable's list fuzz).
_A_LIST_SETTLES = [
    "[mysql, -p$(cat mysql), -p$(mysql -pB), -p$(cat mysql)]",
    "[mariadb, -pyes, -p$(mysql -p'QE9')]",
    '[mysql, -p3306, -p$(mysql -pQB9 | x), -pa b, "-p$(mysql "-pQD9")"]',
    'args: [mysqldump, -p3306, "-p<mysql>", -p$(mysql "-pQD9"), -u]',
    # Review 4: a bare element's extent holds a mark a pass writes inside it.
    "[mysql, '-p$(mysql -p<x>)', '-p{{ .pw }}', -p$(mysql \"-pQD4\")]",
    "[mysql,-p$(mysql -p'QC0'),-p$(cat mysql),'-p3306',\"-p$(mysql -p<password>)\",root]",
]


@pytest.mark.parametrize("text", _A_LIST_SETTLES)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_list_holding_a_command_settles(name, text):
    assert failing_shapes(text, _SETS[name], redact_spans) == []


#: Named limits (S2b): a `-p` main read only by a first-pass quote pairing
#: across a command separator, a redirection or an unclosed substitution
#: (no MySQL argument by shell truth, or no parse); an inner read cut at `|`
#: inside a substitution, as on main.
_NAMED_LIMITS = [
    'mysql -p"$(a|mysqldump -pB)" && -u root "-pS3cret"',
    'mysql -p"$(mysql"<x x)"<in -pS3cret"<x',
    'mysql -p"$(mysql -pB | x)" -pS3cret',
]


@pytest.mark.parametrize("text", _NAMED_LIMITS)
def test_the_named_limits_hold(text):
    assert not any("S3cret" in span for span in _read(text, SECRET_PATTERNS))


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
