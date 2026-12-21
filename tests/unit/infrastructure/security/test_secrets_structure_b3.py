"""The single-pass secret finder, stage B3: the structure readers (plan 7
§3 ST): JSON and YAML regions, the tree walker and string descent.

The acceptance rows gate the stage (``test_secrets_acceptance_gate_b3.py``);
these pin the rules each part states, each with a positive control, and
make every closed-list entry load-bearing by knock-out.
"""

from __future__ import annotations

import json

import pytest

from faultmaven.infrastructure.security.secrets import engine, lines, structure
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from faultmaven.utils.yaml_scan import guarded_events
from tests.eval.redaction_acceptance.bounds import PLAN7
from tests.eval.redaction_acceptance.styles import STYLES, apply
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit


def _spans(text: str) -> list[tuple[str, str]]:
    return [(text[s.start : s.end], s.type) for s in find_secrets(text)]


def _values(text: str) -> list[str]:
    return [v for v, _ in _spans(text)]


def _composes(monkeypatch) -> list[str]:
    """Every chunk handed to libyaml, in order."""
    seen: list[str] = []
    real = structure._yaml_tree

    def spy(chunk, *rest):
        seen.append(chunk)
        return real(chunk, *rest)

    monkeypatch.setattr(structure, "_yaml_tree", spy)
    return seen


# ------------------------------------------------------------------ the walker
@pytest.mark.parametrize(
    "text, want",
    [
        ("db:\n  host: x\n  password: hunter2\n", ["hunter2"]),
        ('{"user": "bob", "password": "hunter2"}', ["hunter2"]),
        ('{"auth": {"token": "t0k3nv4lue"}}', ["t0k3nv4lue"]),
        ("password: 'hunter2'\nb: 1\n", ["hunter2"]),
        ("password: |\n  line one\n  line two\nb: 1\n", ["line one\n  line two"]),
        ("passwords:\n  - alpha1\n  - beta2\n", ["alpha1", "beta2"]),
        ('{"passwords": ["alpha1", "beta2"]}', ["alpha1", "beta2"]),
    ],
)
def test_a_value_under_a_secret_key_is_read(text, want):
    assert _values(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "db:\n  host: x\n  user: bob\n",
        '{"user": "bob", "token_ttl": "3600"}',
        "password: ${DB_PASSWORD}\nb: 1\n",
        "password: [FILTERED]\nb: 1\n",
        '{"password": ""}',
    ],
)
def test_a_value_the_rules_exempt_is_not_read(text):
    assert _values(text) == []


def test_a_list_of_words_under_a_secret_key_is_read_beside_its_exemption():
    # The collection's whole text is judged first: a mark-like list is
    # exempt, a list of values is not.
    assert _values("password: [FILTERED]\nb: 1\n") == []
    assert _values("password: [hunter2]\nb: 1\n") == ["hunter2"]


@pytest.mark.parametrize(
    "text, want",
    [
        ('"automountServiceAccountToken": false,', []),
        ('"Secrets": null,', []),
        ('"password": hunter2,', ["hunter2"]),
        ("password: hunter2,", ["hunter2,"]),  # a YAML plain value keeps it
        ('db_password: \\"<DB_PASS>\\"', []),
        ('db_password: \\"hunter2\\"', ["hunter2"]),
    ],
)
def test_a_separator_or_escaped_quotes_around_a_value_are_not_the_value(text, want):
    assert _values(text) == want


def test_a_test_runner_s_verdict_is_no_key():
    assert _values("PASS: tests/x.sh\nok: 1\n") == []
    assert _values("pass: hunter2\nok: 1\n") == ["hunter2"]


def test_a_key_holding_a_written_mark_names_nothing():
    # Rule 1: an atom is never a key.
    assert _values("password[REDACTED]: hunter2\nb: 1\n") == []
    assert _values("password: hunter2\nb: 1\n") == ["hunter2"]


def test_a_value_starting_with_a_mark_is_that_mark():
    # R13: the text after it is the line reader's (B4).
    assert _values("password: [REDACTED]hunter2\nb: 1\n") == []


# ------------------------------------------------------------------ name/value
_NAME_VALUE = "env:\n  - name: DB_PASSWORD\n    value: s3cretv\n  - name: HOST\n    value: dbhost\n"


def test_a_name_value_pair_reads_its_value_under_its_name():
    assert _values(_NAME_VALUE) == ["s3cretv"]


def test_a_name_value_pair_is_matched_with_ascii_case_folded():
    # `aws ssm get-parameter` prints `Name` and `Value`.
    ssm = '{"Parameter": {"Name": "/prod/db/%s", "Type": "SecureString", "Value": "Wq8zLm2Rt5"}}'
    assert _values(ssm % "password") == ["Wq8zLm2Rt5"]
    assert _values(ssm % "host") == []


@pytest.mark.parametrize("attr", ["NAME_KEYS", "VALUE_KEYS"])
def test_the_name_value_keys_are_load_bearing(attr, monkeypatch):
    monkeypatch.setattr(structure, attr, ())
    assert _values(_NAME_VALUE) == []


# ------------------------------------------------------------------ k8s Secret
def _secret(key: str) -> str:
    return f"kind: Secret\ndata:\n  {key}: YWJjZGVmZ2g=\n  other: YmFyYmF6cXV4\n"


#: An exemplar key for each public last word.
_PUBLIC = {
    "crt": "tls.crt",
    "namespace": "namespace",
    "username": "username",
    "token-id": "token-id",
}


def test_every_public_word_has_an_exemplar():
    assert set(_PUBLIC) == structure.PUBLIC_IN_SECRET


def test_a_public_word_never_overrides_the_key_rule():
    # `secretId` names a secret: `id` is no public word inside a Secret.
    assert _values(_secret("secretId")) == ["YWJjZGVmZ2g=", "YmFyYmF6cXV4"]


def test_every_value_of_a_secret_s_data_is_a_secret():
    assert _values(_secret("anything")) == ["YWJjZGVmZ2g=", "YmFyYmF6cXV4"]
    assert _values(_secret("anything").replace("Secret", "ConfigMap")) == []


@pytest.mark.parametrize("word", sorted(_PUBLIC))
def test_a_public_word_spares_its_value_and_is_load_bearing(word, monkeypatch):
    text = _secret(_PUBLIC[word])
    assert _values(text) == ["YmFyYmF6cXV4"]
    monkeypatch.setattr(
        structure, "PUBLIC_IN_SECRET", structure.PUBLIC_IN_SECRET - {word}
    )
    assert _values(text) == ["YWJjZGVmZ2g=", "YmFyYmF6cXV4"]


# ------------------------------------------------------------------ descent
def _nest(levels: int) -> str:
    """A password ``levels`` strings deep, each level a JSON string."""
    inner: object = {"password": "q9w8e7r6"}
    for _ in range(levels):
        inner = {"k": json.dumps(inner)}
    return json.dumps(inner)


def test_a_string_holding_json_is_read_again():
    text = _nest(1)
    assert _values(text) == ["q9w8e7r6"]


def test_a_one_line_block_scalar_is_read_again():
    assert _values("app.conf: |\n    password: hunter2abc\n") == ["hunter2abc"]


def test_a_block_scalar_holding_json_is_read_again():
    assert _values('config: |\n  {"password": "x1y2z3"}\nother: 1\n') == ["x1y2z3"]


def test_descent_stops_at_its_depth(monkeypatch):
    calls: list[str] = []
    real = engine._Pass._descend

    def spy(self, content, shapes, budget):
        calls.append(content)
        return real(self, content, shapes, budget)

    monkeypatch.setattr(engine._Pass, "_descend", spy)
    assert _values(_nest(structure.DESCENT)) == ["q9w8e7r6"]
    deepest = len(calls)
    calls.clear()
    # One level deeper is not descended into: the line reader reads the
    # string it is left as, its escaped quotes included (B4).
    assert _values(_nest(structure.DESCENT + 1)) == ["q9w8e7r6"]
    assert len(calls) == deepest


def test_a_decoded_span_maps_back_to_its_escaped_source():
    text = '{"k": "{\\"password\\": \\"a\\\\u0062c\\"}"}'
    assert _values(text) == ["a\\\\u0062c"]


def test_a_mark_s_bracket_opens_no_descent(monkeypatch):
    calls: list[str] = []
    real = engine._Pass._descend

    def spy(self, content, shapes, budget):
        calls.append(content)
        return real(self, content, shapes, budget)

    monkeypatch.setattr(engine._Pass, "_descend", spy)
    # `token_ttl` names no secret, but it makes the region one that can
    # yield, so it is walked (q5).
    find_secrets('{"msg": "reset for [REDACTED] done", "token_ttl": 5}')
    assert calls == []
    find_secrets('{"msg": "reset for [a] done", "token_ttl": 5}')
    assert calls == ["reset for [a] done"]


# ------------------------------------------------------------------ finding
def test_libyaml_alone_composes_yaml(monkeypatch):
    # A key the line reader reads on no line: only a composed tree gives it.
    text = "kind: Secret\ndata:\n  conf: hunter2\n"
    assert _values(text) == ["hunter2"]
    monkeypatch.setattr(structure, "LIBYAML", False)
    assert _values(text) == []


_DEEP = "[" * (structure.MAX_DEPTH + 1) + "]" * (structure.MAX_DEPTH + 1)


def test_a_run_holding_an_alias_is_left_whole():
    # Left whole to the line reader, which reads its lines one by one.
    assert _values("kind: Secret\na: *x\ndata:\n  conf: hunter2\n") == []
    assert _values("kind: Secret\na: 1\ndata:\n  conf: hunter2\n") == ["hunter2"]


def test_a_run_nested_too_deep_is_split_at_that_line():
    assert _values(f"a: {_DEEP}\npassword: hunter2\n") == ["hunter2"]


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\nbad: @x\npassword: hunter2\n",
        "password: hunter2\nbad: @x\na: 1\n",
        "a:\n  b: 1\nbad: @x\nc:\n  password: hunter2\n",
        # A block after the error ends at a line less indented than its first.
        "options:\n    a: 1\n    bad: @x\n    b: 2\n  password: hunter2\n",
    ],
)
def test_a_run_with_an_error_is_split_at_it(text):
    assert _values(text) == ["hunter2"]


def test_each_line_of_a_run_is_composed_at_most_three_times(monkeypatch):
    seen = _composes(monkeypatch)
    text = "k: v\nbad: @x\n" * 20 + "password: hunter2\n"
    assert _values(text) == ["hunter2"]
    for line in set(text.splitlines()):
        if line.strip():
            count = sum(chunk.splitlines().count(line) for chunk in seen)
            assert count <= 3 * text.splitlines().count(line), line


@pytest.mark.parametrize(
    "text, composed",
    [
        ("[section.name]\nkey = value\n", False),  # a TOML section
        ("[INFO] started\n", False),
        ("    continuation of\n    a wrapped line\n", False),  # no key, no item
        ("[a, 'b']\n", False),  # nothing a region could yield (q5)
        ("[a, 'token']\n", True),
        ("{password: hunter2}\n", True),
        ("a: 1\n", False),
        ("token_ttl: 1\n", True),
        ("a: 'x\\y'\n", True),  # an escape may decode into a key word
    ],
)
def test_only_a_run_that_may_hold_a_span_is_composed(text, composed, monkeypatch):
    seen = _composes(monkeypatch)
    find_secrets(text)
    assert bool(seen) is composed


def test_a_written_mark_parses_as_the_text_it_replaced():
    text = '{"password": "hunter2", "note": "x", "token": "t0k3nv4lue"}'
    spans = [(s.start, s.end, s.type) for s in find_secrets(text)]
    for name, mark in STYLES.items():
        once = apply(text, spans, mark)
        again = [(s.start, s.end, s.type) for s in find_secrets(once)]
        assert apply(once, again, mark) == once, name


# ------------------------------------------------------------------ the charge
def test_a_composed_run_is_charged_its_work(monkeypatch):
    text = "token_ttl: 1\nb: 2\n"
    with_yaml = engine.steps(text)
    monkeypatch.setattr(structure, "LIBYAML", False)
    without = engine.steps(text)
    # The yield test of the run, one compose and its parse events, then the
    # walker's mapping and its four nodes and the test of each value it lends
    # the line reader; less the line reader's reading of the one line holding
    # its trigger, which the region now owns.
    run = len("token_ttl: 1\nb: 2")
    events = len(list(guarded_events("token_ttl: 1\nb: 2", structure.MAX_DEPTH)))
    assert with_yaml - without == (
        structure.YIELD_STEPS * run
        + structure.COMPOSE_STEPS
        + structure.YAML_STEPS * run
        + structure.EVENT_STEPS * events
        + 5 * structure.NODE_STEPS
        + 2 * structure.LEND_TEST_STEPS * len("1")
        - lines.CHAR_STEPS * len("token_ttl: 1")
    )


def test_every_record_is_charged_its_classification():
    # Two more records, and two more characters (their line breaks).
    assert engine.steps("a\nb\nc") - engine.steps("abc") == 2 * (
        structure.LINE_STEPS + engine.TRIGGER_STEPS
    )


def test_an_attempt_reading_into_withheld_records_withholds_its_own():
    # A JSON value opening on line 1 and closing past the cap: a second pass
    # sees the withheld lines as marks, so the first may not parse it.
    text = (
        '{"a": [\n'
        + "".join(f'  "{i:04d}",\n' for i in range(40))
        + '  "z"],\n "password": "hunter2"}\n'
    )
    whole = engine.steps(text)
    for cap in (whole // 4, whole // 2, 3 * whole // 4):
        spans = find_secrets(text, cap=cap)
        assert spans and spans[0].start == 0 and spans[0].type == "WITHHELD", cap


@pytest.mark.parametrize(
    "shape", ["yaml-error-every-line", "json-false-starts", "json-descent-run"]
)
def test_the_hostile_structure_shapes_grow_linearly(shape):
    fn, small = PLAN7[shape]
    assert_linear_growth(find_secrets, fn, small=small, label=shape)


@pytest.mark.parametrize("escape", ["\\n", "\\t", "\\r"])
def test_a_url_after_a_line_escape_starts_at_its_scheme(escape):
    # The scheme never takes the letter of a `\n`, `\t` or `\r` escape.
    text = "x" + escape + "postgres://app:pw9@db/a"
    assert _spans(text) == [("postgres://app:pw9@", "DATABASE_URL")]


@pytest.mark.parametrize("escape", ["\\b", "\\e", "\\u0020"])
def test_a_url_after_any_other_backslash_is_read(escape):
    text = escape + "https://u:pw@h"
    assert "https://u:pw@" in _values(text)[0]


def _regions(text: str, budget: int, one=None) -> structure.Regions:
    one = one or engine._Pass(text, engine.CAP)
    regions = structure.Regions(
        text,
        structure.marks.stand_in(text, one.atoms),
        one.index,
        0,
        lambda content, shapes, allowed: ([], 0),
        lambda content, allowed: ([], 0),
        lambda pos: budget,
    )
    regions.read(len(text))
    return regions


def test_the_walk_stops_where_the_budget_does(monkeypatch):
    # The compose is afforded; the walk of its 2,000 pairs is not, and it
    # stops there instead of finishing and being charged after.
    text = "token_ttl: b\n" * 2000
    events = len(list(guarded_events(text, structure.MAX_DEPTH)))
    compose = (
        structure.YIELD_STEPS * len(text)
        + structure.COMPOSE_STEPS
        + structure.YAML_STEPS * len(text)
        + structure.EVENT_STEPS * events
    )
    one = engine._Pass(text, engine.CAP)
    walked = []
    real = structure._Walker.key
    monkeypatch.setattr(
        structure._Walker, "key", lambda self, k: walked.append(k) or real(self, k)
    )
    regions = _regions(text, compose + 10 * structure.NODE_STEPS, one)
    assert regions.spent and regions.spent_at == 0
    assert len(walked) <= 11
    walked.clear()
    assert _regions(text, 10 * compose, one).spent is False
    assert len(walked) > 2000


@pytest.mark.parametrize(
    "odd",
    ["\x1b[31mred\x1b[0m", "x\x00y", "x\x7fy", "x\x9by", "x\ud800y", "x\ufffey"],
)
def test_a_character_the_yaml_reader_refuses_does_not_refuse_its_run(odd):
    # An ANSI colour code in a log line is ordinary pasted input.
    text = f"a: 1\nb: {odd}\nc: 2\npassword: hunter2abc\nd: 4\n"
    assert _values(text) == ["hunter2abc"]


@pytest.mark.parametrize("brk", ["\x85", "\u2028", "\u2029", "\r"])
def test_a_line_break_only_yaml_counts_does_not_move_the_error_line(brk):
    text = f"a: b{brk}c: d\nbad: @x\npassword: hunter2abc\n"
    assert _values(text) == ["hunter2abc"]


def test_a_crlf_text_is_read():
    assert _values("a: 1\r\npassword: hunter2abc\r\nb: 2\r\n") == ["hunter2abc"]


def test_a_value_keeps_the_characters_the_parser_was_shown_otherwise():
    assert _values("a: 1\npassword: hunt\x1berabc\nb: 2\n") == ["hunt\x1berabc"]


@pytest.mark.parametrize(
    "text",
    [
        '[{"password": "hunter2abc"}, ' + "[" * 40 + "1" + "]" * 40 + "]",
        "a: 1\npassword: hunter2abc\nb: " + "[" * 40 + "1" + "]" * 40 + "\nc: 2\n",
        "password: hunter2abc\nx:\n"
        + "".join("  " * i + f"k{i}:\n" for i in range(1, 40))
        + "  " * 40
        + "v: 1\n",
    ],
    ids=["json", "yaml-flow", "yaml-block"],
)
def test_a_value_nested_too_deep_hides_no_earlier_sibling(text):
    assert _values(text) == ["hunter2abc"]


@pytest.mark.parametrize(
    "text",
    [
        "{'password': 'hunter2abc',\n 'user': 'bob'}\n",  # a pprinted dict
        "{\n  password: 'hunter2abc',\n  user: 'bob',\n}\n",  # a JS object
        '{\n  "password": "hunter2abc",\n  "user": "bob",\n}\n',  # trailing comma
        "[\n  {password: hunter2abc},\n]\n",
        "x = 1\n{'password': 'hunter2abc',\n 'note': '}{'}\nmore text\n",
        "{a: 'x\ny', password: hunter2abc}\n",  # a string across lines
        "{a: b'c, password: hunter2abc}\n",  # a quote inside a plain scalar
    ],
)
def test_a_flow_collection_over_lines_is_read(text):
    assert _values(text) == ["hunter2abc"]


def test_no_public_word_in_a_secret_is_a_key_the_rule_reads():
    from faultmaven.infrastructure.security.secrets.keys import key_info

    for word in structure.PUBLIC_IN_SECRET:
        for key in (word, f"tls.{word}", word.upper()):
            assert key_info(key) is None, key


def test_a_secret_s_string_data_is_read_as_its_data():
    text = "apiVersion: v1\nkind: Secret\nstringData:\n  foo: hunter2abc\n"
    assert _values(text) == ["hunter2abc"]
    assert _values(text.replace("stringData", "notData")) == []


@pytest.mark.parametrize(
    "text, want",
    [
        ("password: !!str hunter2abc\n", ["hunter2abc"]),
        ("password: !vault |\n  hunter2abc\n  line2\n", ["hunter2abc\n  line2"]),
    ],
)
def test_a_tag_is_not_the_value(text, want):
    assert _values(text) == want


def test_a_key_s_escapes_are_decoded_before_the_key_rule():
    # Undecoded, the key's words are `tok`, `u`, `0065`, `n`: no secret word.
    assert _values('{"tok\\u0065n": "hunter2abc"}') == ["hunter2abc"]


def test_a_value_holding_a_mark_is_read_around_it():
    assert _values("password: hunter2[REDACTED]xyz9\n") == ["hunter2", "xyz9"]


def test_a_json_value_with_nothing_to_read_is_no_region(monkeypatch):
    walked = []
    real = structure._Walker.walk
    monkeypatch.setattr(
        structure._Walker, "walk", lambda self, n: walked.append(n) or real(self, n)
    )
    find_secrets("x [1, 2, 3] {} y\n")
    assert walked == []
    find_secrets('x [1, "a"] y\n')
    assert walked == []  # nothing it could yield (q5)
    find_secrets('x [1, "token"] y\n')
    assert walked


def test_a_region_starting_past_the_stop_is_not_returned():
    text = "a: 1\n" + '{"password": "hunter2abc"}\n'
    whole = engine._Pass(text, engine.CAP)
    assert [r[3] for r in whole.regions()] == ["PASSWORD"]
    whole.stopped = 1  # as if the cap had stopped at the second record
    assert whole.regions() == []


def test_a_chain_past_the_depth_bound_is_read_in_linear_steps():
    def nest(n):
        return '{"a":' * n + '"password=x"' + "}" * n

    # Per character, no dearer than a chain under the bound (each bracket in
    # one attempt; retrying from each one cost 15 times as much).
    under, past = nest(30), nest(4096)
    assert engine.steps(past) / len(past) <= engine.steps(under) / len(under)


@pytest.mark.parametrize(
    "line", ["-----BEGIN PRIVATE KEY-----", "--- a/config.yaml", "---", "--- !tag"]
)
def test_a_dash_run_line_is_no_yaml_line(line):
    assert structure.YAML_LINE.match(line) is None
