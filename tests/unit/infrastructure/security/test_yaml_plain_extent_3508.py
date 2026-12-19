"""#3508: a secret-named key's bare value on a YAML block mapping line, or in
a flow collection open on its line, is read to its plain-scalar end
(``_plain_end``, ``case-scoped-pii-redaction.md`` §"The extent rule", rule
4); everywhere else it reads as main reads it. The match is main's: only the
span grows, never shorter than the run to the first blank.

Every "as main" row is ``find_redaction_spans`` on origin/main eecf43629,
captured by running it, never typed, the same in both sets."""

from __future__ import annotations

import json

import pytest
import yaml

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes
from tests.wallclock import assert_linear_growth

SETS = pytest.mark.parametrize(
    "patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS], ids=["secret", "sanitizer"]
)
P = "PASSWORD"


def _read(text: str, patterns) -> list:
    return [
        (text[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(text, patterns)
    ]


def _flow(depth: int) -> str:
    text = "{password: a b c, user: x}"
    for _ in range(depth):
        text = json.dumps({"msg": text})
    return text


#: Read whole, each to its plain scalar's end: the issue's three texts, flow
#: at JSON depths 0-2, a ` #` and a `: ` stop, `- ` items, a flow closer.
WHOLE = [
    ("environment:\n  DB_PASSWORD: correct horse battery\n  LOG_LEVEL: info\n",
     [("correct horse battery", P)]),
    ("env:\n- name: MYSQL_ROOT_PASSWORD\n  value: p w\n", [("p w", P)]),
    ("{env: [{name: MYSQL_ROOT_PASSWORD, value: p w}]}", [("p w", P)]),
    *[(_flow(depth), [("a b c", P)]) for depth in range(3)],
    ("db:\n  password: a b # c\n  port: 1\n", [("a b", P)]),
    ("db:\n  password: a b c: d\n  port: 1\n", [("a b", P)]),
    ("- password: a b\n- user: c\n", [("a b", P)]),
    ("{password: a b}", [("a b", P)]),
]  # fmt: skip

#: As main reads them: the run, its closers and its exemption kept whole (a
#: run holding a flow indicator is not extended; an extension whose whole
#: value is exempt, `<your password>`, is not taken); a value escaped at depth (`\\\"a b\\\"`, change 1 of the critique); a line
#: with no mapping line beside it; free text before the key; `=`; a value on
#: the next line or folded onto one (#3512); a status word first (#3513).
AS_MAIN = [
    ("redis: {password: fake-redis-pass-38,sentinelPassword: fake-sentinel-pass-39}",
     [("fake-redis-pass-38,sentinelPassword:", P), ("fake-sentinel-pass-39}", P)]),
    ("{env: [{name: MYSQL_ROOT_PASSWORD, value: V}]}", [("V}]}", P)]),
    ("{password: a,b c d}", [("a,b", P)]),
    ("db:\n  password: <your password>\n  port: 1\n", [("<your", P)]),
    ("env:\n  DB_PASSWORD: ${{ secrets.DB_PASSWORD }}\n  LOG_LEVEL: info\n", []),
    ('{password: \\\\\\"a b\\\\\\", DB_HOST: x}', [('\\\\\\"a b\\\\\\",', P)]),
    ("password: hunter2 battery", [("hunter2", P)]),
    ("ts ERROR password: hunter2 was rejected", [("hunter2", P)]),
    ('level=error msg="auth failed" password: x retrying', [("x", P)]),
    ("I set:\nDB_PASSWORD: a b", [("a", P)]),
    ("spring.mail.password=fake mail pass", [("fake", P)]),
    ("DB_PASSWORD=correct horse battery\nLOG_LEVEL=info", [("correct", P)]),
    ("db:\n  password:\n    correct horse battery\n  port: 1", [("correct", P)]),
    ("status: ok\npassword: changed for user bob", []),
    ("user: bob\npassword: expired 3 days ago", []),
    ("level: error\npassword: incorrect for user bob", []),
    ("time: 10:00\nsecret: not found in namespace default", []),
    ("environment:\n  DB_PASSWORD: no way out\n  LOG_LEVEL: info", []),
]  # fmt: skip

#: Named over-reads: prose that is valid YAML is read as YAML, the rest of a
#: line whose first word main already reads.
OVER_READS = [
    ("user: bob\npassword: hunter2 was rejected", [("hunter2 was rejected", P)]),
    ("{user: bob, password: hunter2 was rejected}", [("hunter2 was rejected", P)]),
    ("Data\n====\npassword:  16 bytes\nusername:  5 bytes\n", [("16 bytes", P)]),
    ("- Username: admin\n- Password: the one from the vault\n",
     [("the one from the vault", P)]),
    ("ERROR auth {user: bob, password: bad for realm x} retrying",
     [("bad for realm x", P)]),
    ("if (a[i] { password: hunter2 was rejected", [("hunter2 was rejected", P)]),
]  # fmt: skip


@SETS
@pytest.mark.parametrize("text, reads", WHOLE + AS_MAIN + OVER_READS)
def test_a_plain_value_is_read_as_its_row_states(text, reads, patterns):
    assert _read(text, patterns) == reads
    assert failing_shapes(text, patterns, redact_spans) == []


@SETS
def test_a_folded_value_is_read_whole_on_its_first_line_only(patterns):
    """The continuation PyYAML's width 80 folds onto a deeper line stays in
    clear (#3512); main read `correct` alone."""
    value = " ".join(["correct horse battery staple"] * 4)
    text = yaml.safe_dump({"db": {"password": value, "port": 1}}, sort_keys=False)
    first, rest = text.split("\n")[1].split(": ", 1)[1], text.split("\n")[2].strip()
    assert value == first + " " + rest
    assert _read(text, patterns) == [(first, P)]


def _dump(*pairs: tuple) -> str:
    env = [{"name": k, "value": v} for k, v in pairs]
    return yaml.safe_dump(
        {"env": env}, default_flow_style=True, sort_keys=False, width=10**6
    )


#: PR #3499's F1 rows (its ruling, comment 7870413142): main covered the
#: first only by a neighbour's broken quote, and the others not past the
#: first blank. Each value is now covered by its own pair's reading.
F1 = [
    (_dump(("DB_PASSWORD", "token='z',"), ("API_KEY", "mysql -u root -pS3 cret"),
           ("LOG_LEVEL", "'q'")), "mysql -u root -pS3 cret",
     [("'token=''z'','}, {name: API_KEY, value: mysql -u root -pS3 cret},"
       " {name: LOG_LEVEL, value: '''q'''}]}", "TOKEN")]),
    (_dump(("AWS_SECRET_ACCESS_KEY", "user=a mysql -u root -p\\"), ("DB_HOST", "db")),
     "user=a mysql -u root -p\\", [("user=a mysql -u root -p\\},", P)]),
    (json.dumps(_dump(("MYSQL_ROOT_PASSWORD", "p w")))[1:-1], "p w",
     [("p w}]}\\n", P)]),
]  # fmt: skip


@SETS
@pytest.mark.parametrize("text, value, reads", F1)
def test_pr_3499s_f1_rows_are_covered_whole(text, value, reads, patterns):
    assert _read(text, patterns) == reads
    at = text.index(value)
    covered = {
        i for s in find_redaction_spans(text, patterns) for i in range(s.start, s.end)
    }
    assert set(range(at, at + len(value))) <= covered


def test_the_lines_are_read_once_per_text_however_many_pairs(monkeypatch):
    """Linear (the critique's change 4): ``_YamlLines`` reads a text's lines
    at most once per ``_detect`` call, and each flow line's brackets once, so
    the reads do not grow with the pairs: one flow line, then block lines."""
    counts = {"detect": 0, "read": 0, "flow": 0}
    detect, read = secret_patterns._detect, secret_patterns._YamlLines.read
    events = secret_patterns._FLOW_EVENT

    class Counted:
        def finditer(self, *args):
            counts["flow"] += 1
            return events.finditer(*args)

    def counted(name, wrapped):
        def call(*args, **kwargs):
            counts[name] += 1
            return wrapped(*args, **kwargs)

        return call

    monkeypatch.setattr(secret_patterns, "_detect", counted("detect", detect))
    monkeypatch.setattr(secret_patterns._YamlLines, "read", counted("read", read))
    monkeypatch.setattr(secret_patterns, "_FLOW_EVENT", Counted())
    for head, glue in (("{", ", "), ("x: 1\n", "\n")):
        seen = []
        for n in (2000, 4000):
            counts.update(detect=0, read=0, flow=0)
            text = head + glue.join(f"password: a{i} b" for i in range(n))
            assert len(find_redaction_spans(text, SECRET_PATTERNS)) == n
            assert 0 < counts["read"] <= counts["detect"]
            assert counts["flow"] <= counts["read"]
            seen.append(dict(counts))
        assert seen[0] == seen[1]


#: Hostile to the extension and the line reading: many pairs on one flow
#: line or on block lines, a long plain value of words (`:` inside a word
#: included), deep `- ` items, and brackets left open before a key.
_HOSTILE = {
    "flow-pairs": lambda n: "{" + ", ".join(f"password: a{i} b" for i in range(n)),
    "block-pairs": lambda n: "x: 1\n"
    + "\n".join(f"password: a{i} b" for i in range(n)),
    "block-words": lambda n: "x: 1\npassword: " + "a:b " * n + "c\ny: 2",
    "flow-words": lambda n: "{password: " + "a:b " * n + "c}",
    "item-lead": lambda n: "x: 1\n" + "- " * n + "password: a b",
    "open-brackets": lambda n: "[{" * n + " password: a b",
}


@pytest.mark.performance  # a real-timing growth check (#2090)
@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_a_hostile_yaml_value_costs_linear_time(name):
    assert_linear_growth(
        lambda text: find_redaction_spans(text, SANITIZER_PATTERNS),
        _HOSTILE[name],
        small=64,
        label=name,
        max_escalations=1,
    )
