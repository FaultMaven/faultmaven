"""#3355: the MySQL `-p` readers judge every value with the keyed judge's
guard and read past a quote their line leaves unpaired.

The command reader's word step asks the value's own guard (``_BARE_GUARD``)
whether a glued `-p` is exempt, and skips it and reads on when it is
(`mysql -p3306 -pS3cret` reads `S3cret`). A quote that does not close on its
line is a run character of the word (``_UNPAIRED_QUOTE``, the complement of
``_QUOTED_WORD``'s bodies). A word ends where an attempt starts, a client's
quote glued to `<` or `>` included (`mysql"<dump.sql`), so no read passes
over a start and a later attempt is never hidden inside an earlier match.
The list judge reads a mark a pass wrote whole inside a spaced expression.
The rows are the issue's, ruling 7's and the plan critique's (R3, L-M, L-C,
the named limits)."""

from __future__ import annotations

import json
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar.grammar_bar import _commands
from tests.unit.infrastructure.security.grammar_corpus import (
    covered,
    failing_shapes,
    tokenizes,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: A later attempt inside an earlier read (R3): each reads what main read, or
#: more, and reads the same twice in every replace shape.
_STARTS_INSIDE_A_READ = [
    ("mysql' mysql'<x -p'no way' \"-pQ1\"", ["no way", "Q1"]),
    ('mysql">out mysql"<x -pS3cret "a mysql"<x -pZ]', ["S3cret", "Z]"]),
    ('mysql"<x mysql"<x -pZ] "token: x" -pZ]', ["Z]", "x", "Z]"]),
    ("$(mysql mysql'<x -p'no way' -pZ]", ["no way", "Z]"]),
    ('mysql" -p3306 mysql"<x -pA " -pB', ["A", "B"]),
]
#: The issue's rows, its known failures, ruling 7's, C1's, ruling 4's and the
#: controls: the password is read, and each reads the same twice.
_READ = [
    ('mysql -u root "unclosed -pS3cret', ["S3cret"]),
    ("""mysql "-p'no way out' -pOther db""", ["Other"]),
    (
        """{"log":"command: ['mysqldump' , '-u' , '-p`mysql -p<x>`' , """
        """'-p$(mysql -p$(cat mysql))' , '$(mysql -pQ@t^MeuJv9)x)' , """
        """'-p$(cat /x)' , '-pQW6vW9']"}""",
        [
            "`mysql -p<x>`' , '-p$(mysql -p$(cat mysql))",
            "Q@t^MeuJv9)x)' , '-p$(cat",
            "QW6vW9",
        ],
    ),
    ("[mysql, -p$(mysql -p'QC0'), -p$(cat mysql), -pX]", ["QC0", "X]"]),
    ('mysql -e "token: x" " -pS3cret', ["x", "S3cret"]),
    ('mysql "PASSWORD=x" " -phunter2', ["x", "hunter2"]),
    ("mysql -e 'token: x' ' -pS3cret", ["x", "S3cret"]),
    (
        'secret: "no mysql -u root password: x" -pS3cret db',
        ['"no mysql -u root password: x"', "S3cret"],
    ),
    ("[mysql , -pA, -p[REDACTED]], -pQ1 Q2]", ["A, -p[REDACTED]], -pQ1 Q2"]),
    (
        "[mysql , -pA a[REDACTED], -p$(cat /x),-pS3cret]",
        ["A a[REDACTED], -p$(cat /x),-pS3cret]"],
    ),
    ("command: [mariadb , $(mysql -p[REDACTED]) , -pQ^c5WL9]", ["Q^c5WL9]"]),
    ('x=$(mysql -p"Qa\\")b9" db)', ['Qa\\")b9']),
    ("{{ mysql }} -u root -pQA9", ["QA9"]),
    ("mysql -p3306 -pS3cret", ["S3cret"]),
    ("mysql -p[REDACTED] -pS3cret db", ["S3cret"]),
    # A list element opening with an unpaired quote is a bare element.
    ('[mysql, -u, "root, -pS3cret]', ["S3cret"]),
    ("[mysql, -u, 'root, -pS3cret]", ["S3cret"]),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, read", _STARTS_INSIDE_A_READ + _READ)
def test_each_row_reads_its_password_the_same_twice(name, text, read):
    assert _read(text, _SETS[name]) == read
    assert failing_shapes(text, _SETS[name], redact_spans) == []


#: L-M (ruling 4, change 1): a bare list element whose spaced expression
#: holds a mark a pass wrote is exempt as the element without it is; main
#: read its first run. Each row: main's spans, this reading's.
_MARK_IN_AN_ELEMENT = [
    ("[mysql, -p$(echo S3cret[REDACTED])]", ["$(echo S3cret"], []),
    ("[mysql, -p$( [REDACTED]S3cret )]", ["$("], []),
    (
        "[mysql, -p$(mysql -p[REDACTED]), -p$(cat mysql), -pX]",
        ["$(mysql -p"],
        ["X]"],
    ),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, main, read", _MARK_IN_AN_ELEMENT)
def test_a_mark_in_a_list_elements_expression_keeps_its_verdict(name, text, main, read):
    assert _read(text, _SETS[name]) == read
    assert failing_shapes(text, _SETS[name], redact_spans) == []


#: Named limits, each read as on main but the last: a `-p` glued to an
#: unpaired quote is no word of its own; an exempt list element ends the list
#: read unless it is placeholder-shaped; a `-p` element is read only with its
#: quote closed; a value after a client's quote glued to `<` or `>` is that
#: attempt's (the word-end limit).
_LIMITS = [
    'mysql x"-pS3cret',
    "[mysql, -p3306, -pS3cret]",
    '["mysql", "-p3306", "-pS3cret"]',
    '["mysql", "-u", "root", "-pS3cret]',
    # The word-end limit: main's read stepped over `mysql"<x` (a start of its
    # own, which reads nothing here) and read `Q r`; the word now ends there.
    'mysqldump mysqldump "a b" ) -u x mysql"<x | "-p -p"Q r"',
    # The same row escaped once: the surface reads no start in `mysql\"<x`,
    # the decoded level does, and the word ends there as above.
    r"mysqldump mysqldump \"a b\" ) -u x mysql\"<x | \"-p -p\"Q r\"",
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text", _LIMITS)
def test_a_named_limit_reads_nothing(name, text):
    assert _read(text, _SETS[name]) == []


#: L-C: a `-p` read runs past a quote the line leaves unpaired and takes the
#: next key, whose value is then read as closed (#3272): its closing quote,
#: backslashes and the punctuation glued after it stay in clear, never a
#: character of a value. The line mixes escape depths, so it does not
#: tokenize.
_LC = (
    '{\\\\\\"cmd\\\\\\": \\\\\\"token:\'${{=}})[REDACTED:password]\\\\\\"\\\\nmy'
    "sql' '10.0.0.5secret=\\\\\\\"}${{)${{ -phunter2\\\\\\\"\\\\n=sh -c \\\\\\"
    '"password2: \\\\\\",1234}true]null\\\\\\\\\\\\\\"3306:3306[not provide'
    'd\\\\\\"}]'
)
#: Main's spans of ``_LC`` (35759b476), per set: the sanitizer's holds an
#: address too.
_LC_MAIN = {
    "secret": [(24, 63), (81, 113), (132, 187)],
    "sanitizer": [(24, 63), (66, 74), (81, 113), (132, 187)],
}
_LC_LOST = '\\\\\\"}]'


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_closed_values_delimiters_through_a_merged_read_are_l_c(name):
    patterns = _SETS[name]
    main = [type("S", (), {"start": a, "end": b}) for a, b in _LC_MAIN[name]]
    lost = covered(main) - covered(find_redaction_spans(_LC, patterns))
    assert "".join(_LC[i] for i in sorted(lost)) == _LC_LOST
    assert not tokenizes(_LC)
    assert failing_shapes(_LC, patterns, redact_spans) == []


#: A run through an unclosed escaped quote, on a line at two escape depths:
#: main read ``\\\"no 1234[<JWT>\\\n<pw>)]sh -c \"password2:]-p\"[`` as one
#: run; it is now read as its parts (``\\\"no``, the JWT, ``]-p\"[``) and
#: what lies between them stays clear. A password in that slot is read whole,
#: as on main (``_SPLIT_CONTROL``).
_SPLIT = (
    "mysql -u root password2 = ]yes\\\\n[REDACTED:password]'$(cat&?[-p!]export"
    ' secret\\": ;/home/app -p\\\\\\"no 1234[eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.'
    'abcdefghij\\\\\\n<pw>)]sh -c \\"password2:]-p\\"[ '
)
_SPLIT_CONTROL = _SPLIT.replace(
    "no 1234[eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij\\\\\\n<pw>)]",
    "correct horse ",
)
#: Main's spans of ``_SPLIT`` (b0708134f), the same in both sets.
_SPLIT_MAIN = [(26, 71), (82, 92), (95, 188)]


def _runs(text: str, at: set) -> list:
    runs: list = []
    for i in sorted(at):
        if runs and runs[-1][1] == i:
            runs[-1] = (runs[-1][0] + text[i], i + 1)
        else:
            runs.append((text[i], i + 1))
    return [run for run, _ in runs]


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_run_through_an_unclosed_escaped_quote_is_read_as_its_parts(name):
    patterns = _SETS[name]
    main = [type("S", (), {"start": a, "end": b}) for a, b in _SPLIT_MAIN]
    spans = find_redaction_spans(_SPLIT, patterns)
    lost = covered(main) - covered(spans)
    assert _runs(_SPLIT, lost) == [" 1234[", '\\\\\\n<pw>)]sh -c \\"password2:']
    read = _read(_SPLIT, patterns)
    assert '\\\\\\"no' in read and ']-p\\"[' in read
    assert "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij" in read
    assert not tokenizes(_SPLIT)
    assert failing_shapes(_SPLIT, patterns, redact_spans) == []
    control = _read(_SPLIT_CONTROL, patterns)
    assert control[-1] == '\\\\\\"correct horse sh -c \\"password2:]-p\\"['


def test_a_quote_is_closed_or_unpaired_never_both():
    """At every quote of a line holding no attempt start, exactly one of the
    closed quoted word and the unpaired quote matches: one quote grammar."""
    start = re.compile(
        secret_patterns._MYSQL_CLIENT + r"""(?:["']?+(?=[ \t]|\\\r?\n)|["'](?=[<>]))"""
    )
    closed = re.compile(secret_patterns._QUOTED_WORD)
    unpaired = re.compile(secret_patterns._UNPAIRED_QUOTE)
    lines = [t.replace("mysql", "sql") for s in (1, 2) for t in _commands(s, 1500)]
    lines += [json.dumps(t)[1:-1] for t in lines]
    quotes = 0
    for line in lines:
        assert not start.search(line)
        for at, char in enumerate(line):
            if char in "\"'":
                quotes += 1
                assert bool(closed.match(line, at)) != bool(unpaired.match(line, at))
    assert quotes > 10000
