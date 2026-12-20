"""#3355: a MySQL command line has two parses, and both are read.

Main's `-p` readers stay as they are: the strict reading. Where the two
parses differ, the set with each strict reader replaced by its open twin
reads the text too (``secret_patterns._open_twin``), and that reading is
joined to the strict one (``_joined``), which only appends. So
every character the strict reading covers stays covered, and the values the
open reading finds past an unpaired quote or an exempt `-p` are added.

The rows are the issue's two leaks, ruling 7's three rows and its control,
the skip past an exempt or marked `-p`, the list reader's step over an
unpaired quote, and two rows an earlier in-place cut lost (#3379's review,
findings 1 and 8). Each is read, and reads the same twice, at JSON depths
0-2 in both sets.

The strict reading tries each strict reader's open twin where it tries the
reader (``_scans``), and the open reading runs only where the two read a
text differently. A caller's ``twice`` is asked before that second reading,
so the extractor charges a text twice exactly where it is read twice
(#3392's review). Where it refuses, the text is unread: the result is None,
and the caller redacts the text whole."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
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
from faultmaven.modules.preprocessing.extractors import config_extractor
from tests.eval.secret_grammar.grammar_bar import _commands, _continued, _esc
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_UNGATED = tuple(
    dataclasses.replace(p, triggers=(), scope="text", hint=None)
    for p in SANITIZER_PATTERNS
)

#: The issue's two leaks: main reads nothing at depth 0.
_ISSUE = [
    ('mysql -u root "unclosed -pS3cret', ["S3cret"]),
    ("""mysql "-p'no way out' -pOther db""", ["Other"]),
]
#: Ruling 7: a closed value's stray quote; main reads `x` and not the `-p`.
_RULING_7 = [
    ('mysql -e "token: x" " -pS3cret', ["x", "S3cret"]),
    ('mysql "PASSWORD=x" " -phunter2', ["x", "hunter2"]),
    ("mysql -e 'token: x' ' -pS3cret", ["x", "S3cret"]),
    ('mysql -e "x" " -pS3cret', ["S3cret"]),
]
#: A glued `-p` the judge exempts is stepped over, as a mark is on main.
_SKIP = [
    ("mysql -p3306 -pS3cret", ["S3cret"]),
    ("mysql -p[REDACTED] -pS3cret db", ["S3cret"]),
]
#: A list element opening with an unpaired quote is a bare element.
_LIST = [
    ('[mysql, -u, "root, -pS3cret]', ["S3cret"]),
    ("[mysql, -u, 'root, -pS3cret]", ["S3cret"]),
]
#: Main's own reads, which an in-place cut lost: the join keeps them.
_MAINS = [
    ("mysql -pX$(echo 'a)b') -p'Q r'", ["X$(echo", "Q r"]),
    ('mysqldump -u root mysql"<x.sql" -p"Q r" db " -pA', ["Q r", "A"]),
]
_ROWS = _ISSUE + _RULING_7 + _SKIP + _LIST + _MAINS


def _read_in_order(text: str, spans, values: list) -> bool:
    """Whether ``spans`` cover each of ``values``, found in ``text`` in
    order, each after the one before."""
    found, at = covered(spans), 0
    for value in values:
        at = text.index(value, at)
        if not set(range(at, at + len(value))) <= found:
            return False
        at += len(value)
    return True


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, values", _ROWS)
def test_each_rows_password_is_read_the_same_twice(text, values, depth, name):
    escaped, patterns = _esc(text, depth), _SETS[name]
    values = [_esc(v, depth) for v in values]
    assert _read_in_order(escaped, find_redaction_spans(escaped, patterns), values)
    assert failing_shapes(escaped, patterns, redact_spans) == []


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, values", _ROWS)
def test_the_ungated_set_reads_each_row_as_the_gated_one(text, values, depth):
    """A derived set (``dataclasses.replace``) gets its own open twins."""
    escaped = _esc(text, depth)
    assert find_redaction_spans(escaped, _UNGATED) == find_redaction_spans(
        escaped, SANITIZER_PATTERNS
    )


# --- the invariant: the strict reading stays covered ------------------------


def _strict_lost(text: str, patterns, find) -> str:
    """What the strict reading covers and ``find`` leaves in clear."""
    with secret_patterns.decoding_kept():
        strict = covered(secret_patterns._reading(text, patterns))
        return "".join(text[i] for i in sorted(strict - covered(find(text, patterns))))


#: A ``continued`` fuzz text (seed 1-4's): one union of candidates (strict
#: and open readers in one reading) leaves `` \r\n-pno! -p`` in clear at
#: depths 1-2, which the strict reading covers.
_ONE_UNION_LOSES = (
    'mysql -u PASSWORD="q r" "-p "-p \\\nsecret\\": -pno! \\\r\n'
    '-pno! -p"$(cat /x)" <dump.sql'
)
_FAMILIES = {"commands": _commands(1, 250), "continued": _continued(1, 250)}


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("family", sorted(_FAMILIES))
def test_the_result_covers_the_strict_reading(family, name):
    lost = [
        text
        for row in _FAMILIES[family] + [_ONE_UNION_LOSES]
        for text in (row, _esc(row, 1), _esc(row, 2))
        if _strict_lost(text, _SETS[name], find_redaction_spans)
    ]
    assert lost == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [1, 2])
def test_one_union_of_candidates_loses_the_strict_reading(name, depth):
    """The mutation the join exists for: the property row fails it."""

    def one_union(text, patterns):
        return secret_patterns._reading(text, secret_patterns._open_sets(patterns)[1])

    text = _esc(_ONE_UNION_LOSES, depth)
    assert _strict_lost(text, _SETS[name], one_union).endswith("-pno! -p")
    assert _strict_lost(text, _SETS[name], find_redaction_spans) == ""


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, values", _ISSUE)
def test_without_the_join_the_issue_leaks(text, values, name, monkeypatch):
    patterns = _SETS[name]
    assert _read_in_order(text, find_redaction_spans(text, patterns), values)
    monkeypatch.setattr(secret_patterns, "_open_sets", lambda _patterns: None)
    assert find_redaction_spans(text, patterns) == []


# --- the strict readers are main's --------------------------------------------


def _strict_readers(patterns) -> dict:
    """Each strict MySQL reader's sources, digested, by its position."""
    flags = (secret_patterns._MYSQL_NEXT_FLAG, secret_patterns._LIST_NEXT_FLAG)
    return {
        i: hashlib.sha256(
            repr(
                (p.regex.pattern, p.then.pattern, p.triggers, p.scope)
                + (p.entity_type, p.names_a_value)
            ).encode()
        ).hexdigest()[:16]
        for i, p in enumerate(patterns)
        if p.then is not None and p.then.pattern in flags
    }


_COMMAND = "01337a34a57a5895"  # pragma: allowlist secret
_LIST_READER = "d78c3966da19bcc0"  # pragma: allowlist secret
#: Main's strict readers (a46c54fc0): the command reader and the list reader,
#: whose judge reads a mark whole since step B (``_BARE_PART``), and whose
#: walk judges an exempt `-p` element as its flag does (#3480).
_MAINS_READERS = {
    "secret": {39: _COMMAND, 40: _LIST_READER},
    "sanitizer": {39: _COMMAND, 40: _LIST_READER},
    "arguments": {0: _LIST_READER},
}
_ALL_SETS = dict(_SETS, arguments=secret_patterns.ARGUMENT_LIST_PATTERNS)


@pytest.mark.parametrize("name", sorted(_ALL_SETS))
def test_the_strict_readers_are_mains(name):
    """A change to one is a decision: it changes what the join keeps."""
    assert _strict_readers(_ALL_SETS[name]) == _MAINS_READERS[name]


def test_a_strict_reader_edited_by_one_character_is_not_mains():
    patterns = list(SECRET_PATTERNS)
    reader = patterns[40]
    patterns[40] = dataclasses.replace(
        reader, regex=re.compile(reader.regex.pattern.replace(",", ";", 1))
    )
    assert _strict_readers(patterns) != _MAINS_READERS["secret"]


# --- the gate: each strict reader's twin, tried where the reader is ---------

#: A client spelled with a `\u` escape is a client's name only in the
#: decoded literal: here at depth 1, and wrapped once and twice more.
_U_CLIENT = '{"cmd": "\\u006dysql -p3306 -pS3cret \\"q\\""}'
#: A client only a masked view decodes: masking `abc"def` removes the quote
#: that split the line into two literals, and the one literal left holds
#: `mysql`, decoded. No decoding of the raw text holds a client's name.
_MASKED_VIEW_CLIENT = '\\u006dysql -p3306 -pS3cret password=abc"def \\"q\\"'


def _wrapped(text: str, times: int) -> str:
    """``text`` wrapped in a JSON string ``times`` times."""
    for _ in range(times):
        text = json.dumps({"log": text})
    return text


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_u_spelled_client_is_read_at_every_depth(depth, name):
    text = _wrapped(_U_CLIENT, depth - 1)
    assert not re.search("mysql|mariadb", text, re.IGNORECASE)
    assert _read_in_order(text, find_redaction_spans(text, _SETS[name]), ["S3cret"])


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_client_only_a_masked_view_decodes_is_read(name):
    text = _MASKED_VIEW_CLIENT
    assert secret_patterns._decoding(text)[0] == 'def "q"'  # no client's name
    spans = find_redaction_spans(text, _SETS[name])
    assert _read_in_order(text, spans, ["S3cret", 'abc"def'])


#: Client spellings, plain and `\u`-spelled, by templates that hold an
#: escaped quote (so literals are decoded), at depths 0-3.
_SPELLINGS = [
    "mysql",
    "\\u006dysql",
    "my\\u0073ql",
    "\\u006D\\u0079sql",
    "m\\u0061riadb",
    "/usr/bin/\\u006dysql",
    "İ \\u006dysql",
    "\\u006dysql.exe",
    "[\\u006dysql,",
    "\\u004dYSQL.EXE",
    "MY\\u017fQL.EXE",
    "mar\\u0131adb.exe",
    "mysql\\u0064ump",
    "mysql.\\u0065xe",
    "mysqld",
]
_TEMPLATES = [
    '{} -p3306 -pS3cret \\"q\\"',
    '{}\\t-p3306 -pS3cret \\"q\\"',
    '{}\\u0020-p3306 -pS3cret \\"q\\"',
    '{}"<x.sql -p3306 -pS3cret \\"q\\"',
    '{}\\"<x.sql -p3306 -pS3cret \\"q\\"',
    '{}://u:p4ss@h/db -p3306 -pS3cret \\"q\\"',
    '{} -p3306 -pS3cret password=abc"def \\"q\\"',
    '{} -u root "unclosed -pS3cret \\"q\\"',
    '{} -e "token: x" " -pS3cret \\"q\\"',
    '{} -pS3cret token: abcdefghij"klm \\"q\\"',
    '{}, -u, "root, -pS3cret] \\"q\\"',
]
_GATE_SAMPLE = [
    _wrapped(template.format(spelling), depth)
    for spelling, template, depth in itertools.product(_SPELLINGS, _TEMPLATES, range(4))
]


def _cmd(client: str) -> str:
    """``client`` in a JSON command whose literal is decoded once."""
    return '{"cmd": "%s -p3306 -pS3cret \\"q\\""}' % client


def _built(spelled: str, escape: str, builder: str) -> str:
    """``_cmd(spelled)`` in a JSON string, its ``escape`` written by
    ``builder``, which decodes to that escape a level down."""
    return _wrapped(_cmd(spelled), 1).replace("\\" + escape, builder)


#: A client's name a `\u` escape spells a level down, by what the escape
#: writes: a letter, as matched case-blind, or a character that builds an
#: escape. No row names a client as written, and the strict reading leaves
#: `S3cret`.
_ESCAPE_ROWS = {
    "client letter": _cmd("\\u006dysql"),
    "upper-case letter": _cmd("\\u004dYSQL.EXE"),
    "folded long s": _cmd("MY\\u017fQL.EXE"),
    "folded dotted I": _cmd("MAR\\u0130ADB.EXE"),
    "folded dotless i": _cmd("mar\\u0131adb.exe"),
    "backslash": _built("\\u006dysql", "\\u006d", "\\u005cu006d"),
    "u": _built("\\u006dysql", "\\u006d", "\\\\\\u0075006d"),
    "hex digit": _built("\\u006dysql", "\\u006d", "\\\\u00\\u0036d"),
    "hex letter": _built("mysq\\u006c", "\\u006c", "\\\\u006\\u0063"),
}
#: One row per start a reader has, as written and as an escape completes one
#: at a decoded level. The strict reading leaves `S3cret` on each.
_START_ROWS = {
    "blank": "mysql -p3306 -pS3cret",
    "tab": "mysql\t-p3306 -pS3cret",
    "list comma": '[mysql, "u, -pS3cret]',
    ".exe": "mysql.exe -p3306 -pS3cret",
    "double quote": 'mysql"<x.sql -p3306 -pS3cret',
    "single quote": "mysql'<x.sql -p3306 -pS3cret",
    "backslash-newline": "mysql\\\n-p3306 -pS3cret",
    "backslash-CRLF": "mysql\\\r\n-p3306 -pS3cret",
    "escaped tab": _cmd("mysql\\t"),
    "escaped blank": _cmd("mysql\\u0020"),
    "escaped blank after a suffix": _cmd("mysqldump\\u0020"),
    "escaped blank after .exe": _cmd("mysql.exe\\u0020"),
    "escaped quote": _cmd('mysql\\"<x.sql'),
    "escaped backslash-newline": _cmd("mysql\\\\\\n"),
}
#: Where both parses read alike: a URL scheme, a daemon, a host or container
#: name, prose, a JSON value and a command with no unpaired quote (#3392's
#: review, findings 2 and 4).
_READ_ONCE = [
    "Database: mysql://user1:pass1@server1.local/db",
    "mysqld started",
    "host mysql.local up",
    "MySQL server has gone away; password=hunter2",
    "ssh root@mysql uptime",
    "docker run --name=mysql -d x",
    "kubectl logs app-mysql -f",
    "host db.mysql is up",
    '{"engine":"mysql"}',
    "restarting mysql now",
    "mysql -u root -pS3cret db",
]
#: Client-free JSON whose `\u` escapes sit beside escaped quotes: `é`, and
#: Turkish letters a case-blind match folds into `mysql` (finding 3).
_ESCAPED_NON_ASCII = {
    "é": _wrapped(
        json.dumps(
            {
                "msg": "<b>café</b> password=hunter2 " + "lorem ipsum " * 1400,
                "q": 'say "hi"',
            }
        ),
        1,
    ),
    "Turkish": _wrapped(
        json.dumps(
            {
                "msg": "<b>kullanıcı İstanbul</b> password=hunter2 "
                + "lorem ipsum " * 1400,
                "q": 'say "hi"',
            }
        ),
        1,
    ),
}
_SAMPLE = (
    _GATE_SAMPLE
    + list(_ESCAPE_ROWS.values())
    + list(_START_ROWS.values())
    + _READ_ONCE
    + list(_ESCAPED_NON_ASCII.values())
    + ["x=" + "mysql" * 50]
)


def _forced_open(monkeypatch) -> None:
    """Every reading parts before it starts: the open reading always runs."""
    real = secret_patterns._reading

    def parted(text, patterns, *plain):
        if getattr(secret_patterns._KEPT, "parted", None) is False:
            secret_patterns._KEPT.parted = True
        return real(text, patterns, *plain)

    monkeypatch.setattr(secret_patterns, "_reading", parted)


@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_gate_changes_no_result(name, monkeypatch):
    """Each sample text reads as with the open reading forced; on some, the
    open reading adds to the strict one, so the gate is not idle."""
    patterns = _SETS[name]
    gated = {text: find_redaction_spans(text, patterns) for text in _SAMPLE}
    assert any(secret_patterns._reading(t, patterns) != s for t, s in gated.items())
    _forced_open(monkeypatch)
    differ = [t for t in _SAMPLE if find_redaction_spans(t, patterns) != gated[t]]
    assert differ == []


def _covers_s3cret(text: str, find) -> bool:
    return all(
        _read_in_order(text, find(text, patterns), ["S3cret"])
        for patterns in _SETS.values()
    )


@pytest.mark.parametrize("group", sorted(_ESCAPE_ROWS))
def test_each_escape_that_can_spell_a_client_is_read(group):
    text = _ESCAPE_ROWS[group]
    assert not re.search("mysql|mariadb", text, re.IGNORECASE)
    assert not _covers_s3cret(text, secret_patterns._reading)
    assert _covers_s3cret(text, find_redaction_spans)


@pytest.mark.parametrize("start", sorted(_START_ROWS))
def test_each_start_a_reader_has_is_read(start):
    text = _START_ROWS[start]
    assert not _covers_s3cret(text, secret_patterns._reading)
    assert _covers_s3cret(text, find_redaction_spans)


def _counted(monkeypatch) -> list:
    """The texts each later ``_reading`` reads."""
    readings: list = []
    real = secret_patterns._reading

    def counted(text, patterns, *plain):
        readings.append(text)
        return real(text, patterns, *plain)

    monkeypatch.setattr(secret_patterns, "_reading", counted)
    return readings


@pytest.mark.parametrize("text", _READ_ONCE)
def test_a_text_both_parses_read_alike_is_read_once_and_charged_once(text, monkeypatch):
    readings = _counted(monkeypatch)
    for patterns in _SETS.values():
        readings.clear()
        find_redaction_spans(text, patterns)
        assert len(readings) == 1
    grammar = config_extractor._Grammar()
    grammar.read(text, SECRET_PATTERNS)
    units = secret_patterns.read_units(text) + config_extractor._CALL_UNITS
    assert grammar.spent == units


@pytest.mark.parametrize("letters, units", [("é", 151_992), ("Turkish", 152_226)])
def test_client_free_escaped_json_is_charged_once_and_read(letters, units):
    """Charged twice, it passes ``READ_BUDGET_UNITS`` and is not read."""
    text = _ESCAPED_NON_ASCII[letters]
    assert secret_patterns.read_units(text) == units
    assert 2 * units > config_extractor.READ_BUDGET_UNITS
    at = text.index("hunter2")
    assert config_extractor._Grammar().spans(text) == ((at, at + len("hunter2")),)


# --- the charge: made where the second reading is -----------------------------


def test_every_text_read_twice_is_charged_twice(monkeypatch):
    texts = [row for row, _ in _ROWS] + _SAMPLE + [_U_CLIENT, _MASKED_VIEW_CLIENT]
    texts += ["password: x", '{"a": "x \\"y\\" \\u0041"}', "İ mysql -p3306 -pS"]
    readings = _counted(monkeypatch)
    times, unequal = set(), []
    for text in texts:
        readings.clear()
        grammar = config_extractor._Grammar()
        grammar.read(text, SECRET_PATTERNS)
        units = secret_patterns.read_units(text) + config_extractor._CALL_UNITS
        times.add(len(readings))
        if grammar.spent != len(readings) * units:
            unequal.append(text)
    assert times == {1, 2} and unequal == []


#: A command with two parses, and the same with one, each about 162 KB: one
#: reading fits ``READ_BUDGET_UNITS``, two do not.
_PAST_TWICE = "lorem ipsum dolor " * 9000
_TWO_PARSES = 'mysql "x -p3306 -pS3cret db; ' + _PAST_TWICE
_ONE_PARSE = "mysql -u root -pS3cret db; " + _PAST_TWICE


def test_a_second_reading_the_budget_refuses_is_not_made(monkeypatch):
    readings = _counted(monkeypatch)
    budget, call = config_extractor.READ_BUDGET_UNITS, config_extractor._CALL_UNITS
    units = secret_patterns.read_units(_TWO_PARSES) + call
    assert units <= budget < 2 * units
    grammar = config_extractor._Grammar()
    assert grammar.spans(_TWO_PARSES) is None and grammar.reached
    assert len(readings) == 1 and grammar.spent == units
    readings.clear()
    grammar = config_extractor._Grammar()
    spans = grammar.spans(_ONE_PARSE)
    assert len(readings) == 1 and not grammar.reached
    at = _ONE_PARSE.index("S3cret")
    assert spans == ((at, at + len("S3cret")),)


# --- a refused second reading: the text is unread ----------------------------


def _asked(text: str, patterns, grant: bool):
    """``find_redaction_spans`` with its second reading granted or refused:
    what it returns, and how many times it asked."""
    asked: list = []

    def twice() -> bool:
        asked.append(1)
        return grant

    return find_redaction_spans(text, patterns, twice), len(asked)


_AMONG = 'host=db1\nport=5432\ncmd=mysql "x -p3306 -pS3cret db\nuser=app\n'


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_refused_second_reading_is_none(name, monkeypatch):
    """Asked once, before the second reading; refused, no reading is made
    and no span is returned, the strict reading's included."""
    patterns = _SETS[name]
    unlimited = find_redaction_spans(_AMONG, patterns)
    assert unlimited != secret_patterns._reading(_AMONG, patterns)
    assert _asked(_AMONG, patterns, True) == (unlimited, 1)
    readings = _counted(monkeypatch)
    assert _asked(_AMONG, patterns, False) == (None, 1)
    assert len(readings) == 1


def test_a_reading_is_refused_only_where_it_is_asked_over_the_named_rows():
    """The gate's sample and the rows, at depths 0-2, alone and among other
    lines, every second reading refused: a text that asks is None, and one
    that does not reads as with no budget. Nothing else is returned."""
    texts = _GATE_SAMPLE + [_U_CLIENT, _MASKED_VIEW_CLIENT]
    texts += [_wrapped(text, depth) for text, _ in _ROWS for depth in (0, 1, 2)]
    texts += [f"host=db1\nport=5432\n{text}\nuser=app\n" for text in texts[:400]]
    refused, unasked, wrong = 0, 0, []
    for text, patterns in itertools.product(texts, _ALL_SETS.values()):
        spans, asked = _asked(text, patterns, False)
        refused += asked
        unasked += not asked
        if asked > 1 or (spans is None) != bool(asked):
            wrong.append(text)
        elif not asked and spans != find_redaction_spans(text, patterns):
            wrong.append(text)
    assert refused > 900 and unasked > 900 and wrong == []


#: Texts the strict reading reads as the open one would: one client, two
#: (two hits), and one at several views and decoded levels.
_ALIKE = [
    "mysql -u root -pS3cret db",
    "mysql -u root -pS3cret db\nmariadb -h db -pOther x",
    _wrapped('mysql -u root -pS3cret \\"q\\"', 2),
]


@pytest.mark.parametrize("name", sorted(_ALL_SETS))
@pytest.mark.parametrize("text", _ALIKE)
def test_a_twin_is_tried_as_its_reader_is(text, name, monkeypatch):
    """Each scan of a strict reader is followed by the same scans of its
    twin: the same helper, text and hits or window."""
    calls: list = []
    for helper in ("_keyed_matches", "_finditer"):
        real = getattr(secret_patterns, helper)

        def recorded(pattern, *args, _helper=helper, _real=real):
            calls.append((pattern, _helper, args))
            return _real(pattern, *args)

        monkeypatch.setattr(secret_patterns, helper, recorded)
    readings = _counted(monkeypatch)
    find_redaction_spans(text, _ALL_SETS[name])
    assert len(readings) == 1
    runs = [
        (pattern, [call[1:] for call in run])
        for pattern, run in itertools.groupby(calls, key=lambda call: call[0])
    ]
    tried = 0
    for (pattern, scans), after in zip(runs, runs[1:] + [(None, None)]):
        twin = secret_patterns._open_twin(pattern)
        if twin is not None:
            assert after == (twin, scans)
            tried += 1
    assert tried


#: #3355 step C: the open reader reads a bare `-p` value that is one spaced
#: expression and a glued tail, where reading it cannot move its walk. Each
#: row and the values read, the same at depth 0 in both sets.
_TAIL_GAINS = [
    ("mysql -p$(cat /x)S3cret db", ["$(cat /x)S3cret"]),
    ("mysql -p{{ .Values.pw }}S3cret db", ["{{ .Values.pw }}S3cret"]),
    ("mysql -p${{ secrets.PW }}x -pQ1 db", ["${{ secrets.PW }}x", "Q1"]),
    ("mysql -p$(cat /x)S3 -p3306 -pQ1", ["$(cat /x)S3", "Q1"]),
    ("mysql -p$(cat /x)S3;mysql -pQ1", ["$(cat /x)S3", "Q1"]),
]
#: Read as main reads them: the exemption, each condition of the rule (a
#: quote in the tail or the expression, no word end after the tail, closing
#: punctuation as the tail, a second opening, a client in the expression),
#: and the named limits (a quote or `\` in the word, a quote glued after the
#: tail, an opening's blank as a `\`-newline, a quoted value across a line).
_TAIL_AS_MAIN = [
    ("mysql -p$(cat /x) db", []),
    ("mysql -p$(cat /x), db", []),
    ("mysql -p{{ .Values.pw }} db", []),
    ('mysql -p"$(cat /x)" db', []),
    ("mysql -p$(cat /x)$(cat /y) db", []),
    ('mysql -p$(cat /x)S3" a" -pQ1 "b', ["Q1"]),
    ('mysql -p$(echo "a)S3 b" -pQ1 "c', ["Q1"]),
    ('mysql -p$(cat /x)S3\\" \\"-pQ1 r\\"', ["Q1 r"]),
    ("mysql -p$(mysql -pIn /x)S3 db", ["In"]),
    ("mysql -pX$(echo 'a)b') -p'Q r'", ["X$(echo", "Q r"]),
    ("mysql -p$(cat\\\n/x)S3cret db", []),
    ("mysql -p$(echo 'a)b')S3cret db", []),
    ('sh -c "mysql -p$(cat /x)S3cret"', []),
    ('mysql -p"S3 \\\ncret" db', ['"S3']),
    ("mysql -p'S3 \\\ncret' db", ["'S3"]),
    ('mysql -p"S3 \\\r\ncret" db', ['"S3']),
    ('mysql -u root -e "show \\\ntables" -pS3cret db', ["S3cret"]),
    ('mysql -u root -e "show \\\r\ntables" -pS3cret db', ["S3cret"]),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text, values", _TAIL_GAINS + _TAIL_AS_MAIN)
def test_a_reference_with_a_glued_tail_is_read_where_the_walk_stays(
    text, values, depth, name
):
    patterns, text = _SETS[name], _esc(text, depth)
    read = [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]
    if depth == 0:
        assert read == values
    else:  # escaped, a value may be read whole, its opening quote aside
        words = [_esc(v.lstrip("\"'"), depth) for v in values]
        assert all(any(w in span for span in read) for w in words)
    assert failing_shapes(text, patterns, redact_spans) == []


def test_a_client_only_masking_shows_past_a_read_tail_is_read():
    text = "mysql \\\n-p$(cat /x)10.0.0.5mysql \\\n-p3306 -pQ1"
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == ["$(cat /x)10.0.0.5mysql", "Q1"]
    assert failing_shapes(text, SANITIZER_PATTERNS, redact_spans) == []


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [1, 2])
def test_an_opening_continued_across_a_line_is_read_decoded_only(depth, name):
    """Named limit: raw, `-p$(cat\\⏎/x)S3cret` reads nothing (above)."""
    text = _esc("mysql -p$(cat\\\n/x)S3cret db", depth)
    spans = find_redaction_spans(text, _SETS[name])
    assert [text[s.start : s.end] for s in spans] == [_esc("$(cat\\\n/x)S3cret", depth)]


#: The list reader's named limits (#3416), each read as stated in
#: ``case-scoped-pii-redaction.md``: its walk to a later `-p` ends at a `-p`
#: element opening with a quote nothing pairs, at a brace in a bare element,
#: and at a mark a pass wrote, in a bare element or in a value; it steps over
#: an exempt `-p` element (#3480). A single-quoted element ends at a Python
#: repr's `\'`, whose `b` is in clear, as on main. Raw; escaped, `\"-pfoo`
#: opens no unpaired quote and the walk reads on.
_LIST_LIMITS = [
    ("[mysql, -p3306, -pS3cret]", ["S3cret"]),
    ('[mysql, "-pfoo, -pS3cret]', []),
    ("[mysql, -p${PW}, -pS3cret]", []),
    ("[mysql, -u[REDACTED], -pS3cret]", []),
    ("[mysql, -pab[REDACTED]cd]", ["ab"]),
    ("['mysql', '-p\"a\\'b', 'db']", ['"a\\']),
    ("['mysql', '-p3306', '-p\"a\\'b', 'db']", ['"a\\']),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, values", _LIST_LIMITS)
def test_each_named_limit_of_the_list_reader_reads_as_stated(text, values, name):
    patterns = _SETS[name]
    spans = find_redaction_spans(text, patterns)
    assert [text[s.start : s.end] for s in spans] == values
    for depth in range(3):
        escaped = _esc(text, depth)
        assert failing_shapes(escaped, patterns, redact_spans) == []
