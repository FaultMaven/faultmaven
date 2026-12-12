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
from tests.eval.secret_grammar.grammar_bar import _commands, _esc, loss_classes
from tests.unit.infrastructure.security.grammar_corpus import (
    covered,
    failing_shapes,
    tokenizes,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


def _spans(pairs: list) -> list:
    return [type("S", (), {"start": a, "end": b}) for a, b in pairs]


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
            # A spaced expression is one run of its word (#3379).
            "Q@t^MeuJv9)x)' , '-p$(cat /x)' , '-pQW6vW9']\"}",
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
    # A reference is exempt only as the whole value (#3379, ruling 4): its
    # spaced expression is one run of the word, so the read takes it whole.
    ("mysql -p$(cat /x)S3cret db", ["$(cat /x)S3cret"]),
    ('mysql "-p "-p -p$(cat /x)S3cret -p"Q \\\nr"', [' "-p', "$(cat /x)S3cret", '"Q']),
    ("mysql -p$(cat /x) -p{{ .Values.pw }} -p$(cat \\\n/x) db", []),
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


#: Named limits, each read as on main: a `-p` glued to an unpaired quote is
#: no word of its own; an exempt list element ends the list read unless it
#: is placeholder-shaped; a `-p` element is read only with its quote closed.
_LIMITS = [
    'mysql x"-pS3cret',
    "[mysql, -p3306, -pS3cret]",
    '["mysql", "-p3306", "-pS3cret"]',
    '["mysql", "-u", "root", "-pS3cret]',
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
    main = _spans(_LC_MAIN[name])
    lost = covered(main) - covered(find_redaction_spans(_LC, patterns))
    assert "".join(_LC[i] for i in sorted(lost)) == _LC_LOST
    assert not tokenizes(_LC)
    assert failing_shapes(_LC, patterns, redact_spans) == []


#: Seed 12's L-C row, and main's span of it (b0708134f), in both sets.
_LC_SEED_12 = 'mysql -p3306 \\\\\\"-p PASSWORD=\\\\\\"q r\\\\\\" root'
_LC_SEED_12_MAIN = [(29, 40)]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize(
    "text, pinned",
    [(_LC, _LC_MAIN), (_LC_SEED_12, {n: _LC_SEED_12_MAIN for n in _SETS})],
)
def test_an_l_c_row_is_a_closed_value_past_an_unpaired_quote(name, text, pinned):
    old = _spans(pinned[name])
    new = find_redaction_spans(text, _SETS[name])
    gone = covered(old) - covered(new)
    assert gone

    def unread(t):  # L-C reads no suffix
        raise AssertionError(t)

    classes = loss_classes(secret_patterns, text, old, new, gone, unread, unread)
    assert classes == ["closed value past an unpaired quote"]


#: Continued rows (#3379), each classed against main's pinned readings
#: (d011022d1), the same in both sets, at JSON depths 0-2: the text itself
#: (``main``) and each suffix the word-end class reads, by its offset. A
#: text not pinned fails. ``between values`` (the F2 rows): the run lost
#: between two of head's values is, by its own text, blanks, bare `-p` and
#: a `-p` word whole exempt (`-p$(cat \\\n/x)`), no value character.
#: ``word-end limit`` and nothing else (the `Q r` and `Z]` rows, whose lines
#: do not tokenize): main reads the value from an earlier client on the
#: logical line, across a `\`-newline, and neither grammar reads it from the
#: redirect-form start. At depth 0 the `Q r` row's start reads `Q r` from
#: its own first word, as main does, so it loses nothing there.
_CONTINUED = {
    "F2": 'mysql \\"-p \\"-p -p$(cat \\\\\\n/x) -p\\"Q r\\"',
    "F2 crlf": 'mysql \\"-p \\"-p -p$(cat \\\\\\r\\n/x) -p\\"Q r\\"',
    "F2 raw": 'mysql "-p "-p -p$(cat /x) -p"Q \\\nr"',
    "Q r": '"x -p[REDACTED] mysqldump root mysql">out "select \\\r\n1" " -p"Q r" \'',
    "Z]": (
        'x mysql"<x \\\r\nmysql">out -pZ] x" -p\'no way\' password=y mysql">out "-p'
    ),
}
_CONTINUED_MAIN = {
    ("F2", 0): {"main": [(10, 39)]},
    ("F2", 1): {"main": [(12, 48)]},
    ("F2", 2): {"main": [(16, 66)]},
    ("F2 crlf", 0): {"main": [(10, 41)]},
    ("F2 crlf", 1): {"main": [(12, 51)]},
    ("F2 crlf", 2): {"main": [(16, 71)]},
    ("F2 raw", 0): {"main": [(9, 30)]},
    ("F2 raw", 1): {"main": [(10, 39)]},
    ("F2 raw", 2): {"main": [(12, 48)]},
    ("Z]", 0): {
        "main": [(27, 29), (36, 42), (53, 54)],
        2: [(25, 27), (34, 40), (51, 52)],
        14: [(13, 15), (39, 40)],
    },
    ("Z]", 1): {
        "main": [(32, 34), (42, 48), (59, 60)],
        2: [(30, 32), (40, 46), (57, 58)],
        18: [(14, 16), (41, 42)],
    },
    ("Z]", 2): {
        "main": [(40, 42), (52, 58), (69, 70)],
        2: [(38, 40), (50, 56), (67, 68)],
        24: [(16, 18), (45, 46)],
    },
}


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("row, depth", sorted(_CONTINUED_MAIN))
def test_a_continued_row_is_its_class(name, row, depth):
    patterns, pins = _SETS[name], _CONTINUED_MAIN[(row, depth)]
    text = _esc(_CONTINUED[row], depth)

    def main(t):
        if t == text:
            return _spans(pins["main"])
        assert text.endswith(t)
        return _spans(pins[len(text) - len(t)])

    def head(t):
        return find_redaction_spans(t, patterns)

    old, new = main(text), head(text)
    gone = covered(old) - covered(new)
    assert gone
    want = "between values" if row.startswith("F2") else "word-end limit"
    assert loss_classes(secret_patterns, text, old, new, gone, main, head) == [want]


#: The holistic ruling's password rows (#3379, item 7, and the addendum's
#: redirect rows), each with its password named, main's spans (d011022d1)
#: and bb9c3a855's, the same in both sets: that reading lost the password
#: and called it ``between values`` or ``word-end limit``. A lost value
#: character is classed by nothing, and this head reads every password at
#: JSON depths 0-2.
_PASSWORD_ROWS = [
    (
        'mysql "-p "-p -p$(cat /x)S3cret -p"Q \\\nr"',
        "S3cret",
        [(9, 36)],
        [(9, 13), (34, 36)],
    ),
    ('mysqldump -u root mysql"<x.sql" -p"Q r" db', "Q r", [(35, 38)], []),
    ('mysqldump mysqldump "a b" ) -u x mysql"<x | "-p -p"Q r"', "Q r", [(51, 54)], []),
    (
        r"mysqldump mysqldump \"a b\" ) -u x mysql\"<x | \"-p -p\"Q r\"",
        "Q r",
        [(56, 59)],
        [],
    ),
]


@pytest.mark.parametrize("text, secret, main, lost_reading", _PASSWORD_ROWS)
def test_a_lost_password_is_never_classed(text, secret, main, lost_reading):
    old, new = _spans(main), _spans(lost_reading)
    gone = covered(old) - covered(new)
    at = text.index(secret)
    assert set(range(at, at + len(secret))) <= gone

    def unread(t):  # no class reads past ruling 1
        raise AssertionError(t)

    assert loss_classes(secret_patterns, text, old, new, gone, unread, unread) == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, secret", [r[:2] for r in _PASSWORD_ROWS])
def test_each_ruling_password_is_read_at_every_depth(text, secret, depth, name):
    escaped = _esc(text, depth)
    at = escaped.index(secret)
    found = covered(find_redaction_spans(escaped, _SETS[name]))
    assert set(range(at, at + len(secret))) <= found
    assert failing_shapes(escaped, _SETS[name], redact_spans) == []


#: The stop rule (``_UNPAIRED_QUOTE``, KEY): a `"` that closes past a
#: `\`-newline is not unpaired, so no read passes the redirect-form start
#: `mysql\"<x`, and the keyed value `y\\\n-p\"Q r\"` is read through its
#: closing quote (the addendum). This head's spans at JSON depths 0-2, the
#: same in both sets. Main (d011022d1) read ` password=y\\\n-p\"Q r` at
#: (16, 38), (20, 47) and (28, 65), pairing the quotes the other way: the
#: key ` password=` it covered is lost, and it is ``key before a value``.
#: a76b18afe's regex, which called that quote unpaired, lost the same 10.
_STOP_RULE = 'x mysql\\"<x \\"-p password=y\\\\\\n-p\\"Q r\\"'
_STOP_RULE_MAIN = [[(16, 38)], [(20, 47)], [(28, 65)]]
_STOP_RULE_READ = [[(26, 40)], [(30, 51)], [(38, 73)]]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_quote_closing_past_a_continuation_stops_the_read(name, depth):
    patterns, text = _SETS[name], _esc(_STOP_RULE, depth)
    old, new = _spans(_STOP_RULE_MAIN[depth]), find_redaction_spans(text, patterns)
    assert [(s.start, s.end) for s in new] == _STOP_RULE_READ[depth]
    gone = covered(old) - covered(new)
    assert "".join(text[i] for i in sorted(gone)) == " password="

    def unread(t):  # the line tokenizes: no class reads
        raise AssertionError(t)

    classes = loss_classes(secret_patterns, text, old, new, gone, unread, unread)
    assert classes == ["key before a value"]
    assert failing_shapes(text, patterns, redact_spans) == []


#: A run through an unclosed escaped quote, on a line at two escape depths
#: (the critique family, seed 6), and its reductions with a password in the
#: slot, each with main's spans (b0708134f), the same in both sets. At the
#: decoded level a JSON `\\n` is a `\`-newline, past which the quote after
#: `secret` closes: it is neither closed on its line nor unpaired, so the
#: read stops there, as main's does, and the raw read takes the run whole.
_SPLIT = (
    "mysql -u root password2 = ]yes\\\\n[REDACTED:password]'$(cat&?[-p!]export"
    ' secret\\": ;/home/app -p\\\\\\"no 1234[eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.'
    'abcdefghij\\\\\\n<pw>)]sh -c \\"password2:]-p\\"[ '
)
_SPLIT_MAIN = [(26, 71), (82, 92), (95, 188)]
_SPLIT_ROWS = [
    (_SPLIT, _SPLIT_MAIN),
    ('mysql secret\\": ;x -p\\\\\\"correct horse\\\\\\ndb\\"', [(16, 18), (21, 46)]),
    (
        'mysql secret\\": ;x -p\\\\\\"correct horse\\\\\\nx \\"y\\"',
        [(16, 18), (21, 49)],
    ),
    (
        'mysql secret\\": ;/home/app -p\\\\\\"no S3cretQ9 x\\\\\\n<pw>)]sh -c '
        '\\"password2:]-p\\"[ ',
        [(16, 26), (29, 80)],
    ),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, main", _SPLIT_ROWS)
def test_a_run_through_an_unclosed_escaped_quote_is_read_whole(name, text, main):
    patterns = _SETS[name]
    assert (
        covered(_spans(main)) - covered(find_redaction_spans(text, patterns)) == set()
    )
    assert failing_shapes(text, patterns, redact_spans) == []


#: A decoded `-p` value cut at a JSON `\\n` beside a short decoded span
#: (`;x`): this PR's reader goes on past the `\\"` to that value, which
#: ``_find``'s late write of a cut read (#3355) reads whole. The spans of
#: d011022d1 (before the late write) at JSON depths 0-2, the same in both
#: sets; this head covers every character of them.
_CUT_ROWS = {
    "F1": (
        'mysql secret\\": ;x -p\\\\\\"correct horse\\ndb\\"',
        [[(16, 18), (21, 44)], [(18, 20), (23, 53)], [(22, 24), (27, 71)]],
    ),
    "F1 escaped newline": (
        'mysql secret\\": ;x -p\\\\\\"correct horse\\\\\\\\\\ndb\\"',
        [[(16, 18), (21, 48)], [(18, 20), (23, 61)], [(22, 24), (27, 87)]],
    ),
    "F1 crlf": (
        'mysql secret\\": ;x -p\\\\\\"correct horse\\r\\ndb\\"',
        [[(16, 18), (21, 46)], [(18, 20), (23, 56)], [(22, 24), (27, 76)]],
    ),
    "Q1": (
        "mysql secret\\\": ;x -p'correct horse\\ndb'",
        [[(16, 18), (22, 39)], [(18, 20), (24, 42)], [(22, 24), (28, 48)]],
    ),
    "Q3": (
        'mysql secret\\": ;x \\"-p3306\\" -p\'correct horse\\ndb\'',
        [[(16, 18), (33, 50)], [(18, 20), (39, 57)], [(22, 24), (51, 71)]],
    ),
}
#: d011022d1's own leak by the same cut: it covers `;x` and `'correct`
#: only; this head reads the value whole, its closing `'` clear.
_CUT_LEAK = "mysql \\\"secret\\\": ;x -p'correct horse\\ndb'"
_CUT_LEAK_HEAD = [[(18, 20), (23, 41)], [(22, 24), (27, 46)], [(30, 32), (35, 56)]]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("row", sorted(_CUT_ROWS))
def test_a_value_cut_at_a_decoded_newline_loses_nothing(name, depth, row):
    text, main = _CUT_ROWS[row]
    spans = find_redaction_spans(_esc(text, depth), _SETS[name])
    assert covered(_spans(main[depth])) - covered(spans) == set()


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_mains_leak_by_the_cut_is_read_whole(name, depth):
    spans = find_redaction_spans(_esc(_CUT_LEAK, depth), _SETS[name])
    assert [(s.start, s.end) for s in spans] == _CUT_LEAK_HEAD[depth]


def test_a_quote_is_closed_or_unpaired_never_both():
    """At every quote of a line holding no attempt start (nor a `\\`-newline),
    exactly one of the closed quoted word and the unpaired quote matches: one
    quote grammar."""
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
