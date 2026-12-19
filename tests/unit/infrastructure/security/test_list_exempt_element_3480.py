"""#3480: the one-line argument list's walk steps over a `-p` element its
flag's own judge exempts (``_LIST_EXEMPT_*`` in ``secret_patterns.py``).
Main's walk stopped at any `-p` element that was not a placeholder, so a
later `-p<password>` in the same list was left in clear. An exempt `-p`
element is now read as a non-flag element: a list reads as it would with
that element's `-p` written `-u` (``case-scoped-pii-redaction.md``, the
list reader's named limits)."""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    ARGUMENT_LIST_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
from tests.eval.secret_grammar.grammar_bar import _esc
from tests.unit.infrastructure.security.grammar_corpus import bare, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {
    "secret": SECRET_PATTERNS,
    "sanitizer": SANITIZER_PATTERNS,
    "arguments": ARGUMENT_LIST_PATTERNS,
}
_UNGATED = tuple(
    dataclasses.replace(p, triggers=(), scope="text", hint=None)
    for p in SANITIZER_PATTERNS
)
SETS = pytest.mark.parametrize("name", sorted(_SETS))
DEPTHS = pytest.mark.parametrize("depth", [0, 1, 2])


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


#: The issue's and the triage's rows: main read nothing in every set.
READ = [
    ('["mysql", "-p3306", "-pS3cret"]', ["S3cret"]),
    ('["mysql", "-p${PW}", "-pabc123"]', ["abc123"]),  # pragma: allowlist secret
    ("['mysql', '-p3306', '-pS3cret']", ["S3cret"]),
    ("[mysql, -p3306, -pS3cret]", ["S3cret"]),
    ('["mysql","-p3306","-u","root","-pS3cret","db"]', ["S3cret"]),
    ('["mysql","-p$(cat /x)","-pS3cret"]', ["S3cret"]),
    ('["mysql","-ptrue","-pS3cret"]', ["S3cret"]),
    ('args: ["mysql", "-p3306", "-pS3cret"]', ["S3cret"]),
    ('["mysql","-p3306","-pS3cret","-p3306","-pOther"]', ["S3cret", "Other"]),
]
#: Read alike on main a3de280ee: the controls, the list reader's kept limits
#: (the brace and the mark bare-only).
UNCHANGED = [
    ('["mysql","-pS3cret","-p3306"]', ["S3cret"]),
    ('["mysql","-pAbc","-pS3cret"]', ["Abc", "S3cret"]),
    ('["mysql","-p3306"]', []),
    ('["mysql","-p","x"]', []),
    ('["mysql","-p3306 x","-pS3cret"]', ["3306 x", "S3cret"]),
    ('[mysql, "-pfoo, -pS3cret]', []),
    ("[mysql, -p${PW}, -pS3cret]", []),
    ("[mysql, -u[REDACTED], -pS3cret]", []),
    ("[mysql, -p[REDACTED], -pS3cret]", []),
    ('["mysql", "-p[REDACTED]", "-pS3cret"]', ["S3cret"]),
]
#: #3484's critique four, read in the secret and sanitizer sets as #3484's
#: triage table reads them; the argument-list set reads `S3cret` in each.
CRITIQUE_3484 = [
    ('mysql , -p3306, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql -e [mysql, -p3306, "-pS3cret"]"', ['S3cret"]"']),
    ('mysql -u root [mysql, -p3306, "-pS3cret"].', ['S3cret"].']),
    ("command: '[mysql , -p3306, \"-pS3cret\"]'", ["S3cret\"]'"]),
]
#: Accepted over-redaction: another tool's `-p` after a client element.
OVER = [
    ("[docker, compose, exec, mysql, -p3306, -pmyproject]", ["myproject"]),
    ('["nmap", "mysql", "-p3306", "-p-"]', ["-"]),
]
#: #3412's row: main read `foo"` and `S3cret""]`; the list's `]` is now in
#: clear, and the row stays idempotent.
ROW_3412 = ('mysql ,-pfoo", "-p3306",\t-pS3cret""] x', ['foo"', 'S3cret""'])
EVERY = READ + UNCHANGED + OVER + [ROW_3412] + CRITIQUE_3484


@SETS
@pytest.mark.parametrize("text,values", EVERY)
def test_each_row_reads_its_values(text, values, name):
    if name == "arguments" and (text, values) in CRITIQUE_3484:
        values = ["S3cret"]
    assert _read(text, _SETS[name]) == values


@SETS
@DEPTHS
@pytest.mark.parametrize("text", [row for row, _ in EVERY])
def test_each_row_is_redacted_once(text, depth, name):
    assert failing_shapes(_esc(text, depth), _SETS[name], redact_spans) == []


@DEPTHS
@pytest.mark.parametrize("text", [row for row, _ in EVERY])
def test_the_ungated_set_reads_each_row_as_the_gated_one(text, depth):
    escaped = _esc(text, depth)
    assert find_redaction_spans(escaped, _UNGATED) == find_redaction_spans(
        escaped, SANITIZER_PATTERNS
    )


def test_the_marked_list_newly_reads_its_last_value_in_the_argument_set():
    """`test_list_mark_whole_3355.py` pins `QC0` and `X]` in the secret and
    sanitizer sets; the argument-list set alone read nothing on main."""
    text = "[mysql, -p$(mysql -p'QC0'), -p$(cat mysql), -pX]"
    assert _read(text, ARGUMENT_LIST_PATTERNS) == ["X"]


def test_the_config_extractor_redacts_the_password_after_an_exempt_element():
    result = StructuredConfigExtractor().extract(
        'args: ["mysql", "-p3306", "-pS3cret"]\n'
    )
    assert result.file_extract.split("\n") == [
        "args:",
        "  - mysql",
        "  - -p3306",
        "  - -p[REDACTED]",
    ]


# --- the twin property ----------------------------------------------------------

#: #3484's critique heads, exempt elements (`{}` is `-p` or its `-u` twin) and
#: glued tails, each at JSON depths 0-2.
_HEADS = ["mysql , ", "[mysql , ", 'args: ["mysql" , ', "command: '[mysql , ",
          "mysql -e [mysql, ", 'mysql -u root ["mysql", ', '["mysql", ',
          "[mysql, ", 'sh -c "mysql -h db [mysql, ', "mysqldump x | [mysql, "]  # fmt: skip
_EXEMPT = ["{}3306", '"{}3306"', "'{}3306'", "{}true", '"{}$(cat /x)"',
           "'{}{{{{ .Values.pw }}}}'"]  # fmt: skip
_TAILS = ['"-pS3cret""', '"-pS3cret"]"', '"-pS3cret".', "'-pS3cret']\"",
          '"-pS3cret"]`', '"-pS3cret", "db"]"', '"-pS3cret"]', "-pS3cret]",
          '-pS3cret, db]"', '"-pS3 cret"]"', '"-pS3cret"x, "-pTwo9"]']  # fmt: skip
_TWINS = [
    (_esc(f"{h}{e.format('-p')}, {t}", d), _esc(f"{h}{e.format('-u')}, {t}", d))
    for h, e, t, d in itertools.product(_HEADS, _EXEMPT, _TAILS, range(3))
]


def test_an_exempt_element_reads_as_its_u_twin_in_the_argument_set():
    """Main differed on 1,896 of the 1,980."""
    differ = [
        text
        for text, twin in _TWINS
        if find_redaction_spans(text, ARGUMENT_LIST_PATTERNS)
        != find_redaction_spans(twin, ARGUMENT_LIST_PATTERNS)
    ]
    assert differ == [] and len(_TWINS) == 1980


@pytest.mark.parametrize("name", ["secret", "sanitizer"])
def test_the_twin_family_is_redacted_once(name):
    """The command readers read `-p` and `-u` apart, so these sets keep
    idempotence only; no `-u` twin here fails it on main (#3487)."""
    patterns = _SETS[name]
    failing = [t for t, _ in _TWINS if failing_shapes(t, patterns, redact_spans)]
    assert failing == []


# --- the listed rows: fuzz text no format emits ----------------------------------

#: Each reads as its `-u` twin reads on main (the invariant). The first two
#: (critique point 1, #3487) newly fail idempotence as their twins do on main;
#: the rest (critique point 2, and the PR's two listed families) leave a value
#: main read in clear, as their twins do on main. None parses as JSON, YAML
#: or a shell line naming a client; the PR lists each with its parse result.
LISTED = [
    ('["mysql", "-p3306", "-pS3 mysql, -p"]"', ['S3 mysql, -p"'], None),
    ("mysql mariadb\\\",-p$(), -p\" 'passwd=9'] -", ["\" 'passwd=9']"], None),
    (
        '["mysql", "-p3306", \'-pab, "mysqldump",\'-pS3cret\']',
        ['ab, "mysqldump",'],
        "S3cret",
    ),
    (
        "[mysql, '-ptrue', \"-pA9', mysql, \"-pS3cret'] \"x\"",
        ["A9', mysql, "],
        "S3cret",
    ),
    (
        "args: [\"mysql\", '-p3306:3306', "
        "'-pab[REDACTED]cd,  \"mysqldump\",'-pS3cret']",
        ['ab[REDACTED]cd,  "mysqldump",'],
        "S3cret",
    ),
    (
        '\u0130/usr/bin/mysql,\t"-p3306", "-pS3,cret\',\t-pA9, mysqladmin, '
        '"-pIn2", mariadb\' z, ]',
        ["S3,cret',\t-pA9, mysqladmin, "],
        "In2",
    ),
]


@pytest.mark.parametrize("name", ["secret", "sanitizer"])
@pytest.mark.parametrize("text,values,clear", LISTED)
def test_each_listed_row_reads_as_its_u_twin(text, values, clear, name):
    patterns = _SETS[name]
    twin = text.replace("-p3306", "-u3306", 1).replace("-ptrue", "-utrue", 1)
    twin = twin.replace("-p$()", "-u$()", 1)
    assert _read(text, patterns) == _read(twin, patterns) == values
    assert failing_shapes(text, patterns, redact_spans) == failing_shapes(
        twin, patterns, redact_spans
    )
    if clear is not None:
        assert clear in redact_spans(text, patterns, bare)
