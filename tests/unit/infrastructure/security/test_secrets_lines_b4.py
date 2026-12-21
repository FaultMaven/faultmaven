"""Stage B4's line reader (``secrets.lines``) and rule 3a, unit by unit.

The acceptance rows are judged in ``test_secrets_acceptance_gate_b4.py``;
these pin each rule of the reader's docstring on a minimal text.
"""

from __future__ import annotations

import time

import pytest

from faultmaven.infrastructure.security.secrets import engine, lines, structure
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from tests.eval.redaction_acceptance import properties, rowset
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit


def _values(text: str) -> list[str]:
    return [text[s.start : s.end] for s in find_secrets(text)]


def _read(text: str) -> list[str]:
    spans, _ = lines.read_text(text, [])
    return [text[a:b] for a, b, _ in spans]


# ------------------------------------------------------------------ pairs
@pytest.mark.parametrize(
    "text, want",
    [
        ("password=Hunter2x9", ["Hunter2x9"]),
        ("a=1 password: Hunter2x9 b=2", ["Hunter2x9"]),
        ("token=abc123,password=Hunter2x9", ["abc123", "Hunter2x9"]),
        ('password := "hunter2"', ["hunter2"]),
        ("password => 'hunter2'", ["hunter2"]),
        ('os.environ["DB_PASSWORD"] = "hunter2"', ["hunter2"]),
        ("auth password:hunter2 rejected", ["hunter2 rejected"]),
        ("password: hunter2 # rotated", ["hunter2"]),
        ("password == Hunter2x9", []),
        ("url=http://x/?a=1&token=abc123&b=2", ["abc123"]),
    ],
)
def test_every_keyed_pair_on_a_line_is_read(text, want):
    assert _read(text) == want


def test_a_quoted_value_is_the_string_s_content():
    assert _read('password="no way out", user=bob') == ["no way out"]
    # A quote glued to more text does not enclose the value.
    assert _read('password: "abc"def9') == ['"abc"def9']
    # Escaped quotes from a string not decoded enclose it too.
    assert _read('{"log":"password: \\"hunter2\\" ok"}') == ["hunter2"]


def test_a_key_inside_a_secret_value_is_that_value():
    text = 'user_token: \\"a@b.compwd2: Q9\\", \\"token\\": \\"x1y2\\"'
    assert _read(text) == ["a@b.compwd2: Q9", "x1y2"]


def test_a_quoted_key_that_is_a_value_is_read_both_ways():
    assert _read('x.password:"password" = hunter2') == ["password", "hunter2"]


def test_a_reference_opening_a_value_is_one_unit():
    assert _read("export PGPASSWORD=$(vault kv get -field=password secret/db)") == []
    assert _read("REDIS_PASSWORD=${REDIS_PASSWORD:?redis password unset}") == []


@pytest.mark.parametrize(
    "text",
    [
        "reset_password=true for 14 accounts in the batch",
        "Access denied for user 'root'@'h' (using password: YES)",
        'echo "TOKEN=${{ secrets.DEPLOY_TOKEN }}" >> "$GITHUB_ENV"',
        "--- PASS: TestLogin (0.00s)",
    ],
)
def test_what_is_no_value_stays_clear(text):
    assert _values(text) == []


@pytest.mark.parametrize(
    "text, want",
    [
        # A phrase makes a pair, or names another thing (``NOT_BEFORE``)...
        ("api key: Zq9xK2abc", ["Zq9xK2abc"]),
        ("(using password: YES)", []),
        # ...but never kills a key alone names, and a word a value already
        # read holds is no phrase (it is a mark's edge on pass 2).
        ("export REDIS_AUTH=x9Secret", ["x9Secret"]),
        ("DB_PASSWORD=hunter2 using password: YES", ["hunter2 using", "YES"]),
    ],
)
def test_a_phrase_key(text, want):
    assert _values(text) == want


def test_an_index_names_an_item_of_its_key():
    text = "password#2=Hunter2a\npassword.2=Hunter2b\npassword[0]=Hunter2c"
    assert _values(text) == ["Hunter2a", "Hunter2b", "Hunter2c"]


def test_a_name_pair_ending_the_text_has_no_value():
    assert _values("the pw is here name=") == []


def test_a_node_property_is_yaml_s_only():
    # After `=` a leading `!` or `&` is the value's; after `:` it is a tag.
    assert _values("DB_PASSWORD=!Winter2026 rotated") == ["!Winter2026 rotated"]
    assert _values("password: !!str hunter2abc") == ["hunter2abc"]


def test_a_kubectl_file_flag_pair_names_a_file():
    assert (
        _values("kubectl create secret generic x --from-file=password=./pw.txt") == []
    )
    assert _values("password=./hunter2") == ["./hunter2"]


def test_a_bracket_opened_before_the_value_closes_it():
    assert _values("? {password: hunter2abc}\n: x\n") == ["hunter2abc"]
    assert _values("x = [1, {password: s3cr3t}], b") == ["s3cr3t"]
    # A closer nothing opened is the value's.
    assert _values("DB_PASSWORD=Xy7)pQ9zz") == ["Xy7)pQ9zz"]
    assert _values("PASSWORD=a}b{c") == ["a}b{c"]


def test_a_yaml_key_written_as_one_run_is_one_key():
    # A parser reads `user_token=token` as the key: its `=` is no separator.
    assert _values('user_token=token: "hunter2"') == ["token", "hunter2"]
    assert _values('{"log":"password: \\"hunter2\\" ok"}') == ["hunter2"]


# ------------------------------------------------------------------ lists
def test_a_one_line_list_is_read_item_by_item():
    assert _read('passwords: ["a b", "c d"]') == ["a b", "c d"]
    assert _read("password: [${A}]") == []
    assert _read("secrets: [db_password, api_key]") == []
    assert _read("password: {a: b}") == []
    # Text glued after the close: one plain value.
    assert _read("password: [FILTERED]Hunter2x9") == ["[FILTERED]Hunter2x9"]


def test_a_compose_prefixed_list_reads_as_its_parsed_form():
    text = 'web-1  | passwords: ["a b", "c d"]'
    assert _values(text) == ["a b", "c d"]


# ------------------------------------------------------------------ next lines
def test_a_value_on_the_next_line_is_read():
    assert _read("password:\n  Vnext9fake\n") == ["Vnext9fake"]
    assert _read("2026-12-20T10:00:00Z password:\n2026-12-20T10:00:00Z Vnext9\n") == [
        "Vnext9"
    ]
    assert _read("password:\nnext: 1\n") == []


def test_a_comment_line_reads_no_line_ahead():
    assert _read("# password:\n  Vnext9fake\n") == []
    assert _read("password:\n# Vnext9fake\n") == []


def test_a_name_and_value_pair_over_two_lines():
    text = "- name: DB_PASSWORD\n  value: Vpair9fake\n"
    assert _read(text) == ["Vpair9fake"]


# ------------------------------------------------------------------ SQL
@pytest.mark.parametrize(
    "text, want",
    [
        ("ALTER USER app IDENTIFIED BY Tiger9x;", ["Tiger9x"]),
        ("CREATE ROLE app WITH LOGIN PASSWORD 'Tiger9x';", ["Tiger9x"]),
        ("ALTER LOGIN app WITH PASSWORD = N'Tiger9x';", ["Tiger9x"]),
        ("ALTER USER app IDENTIFIED BY VALUES 'S:ABC1';", ["S:ABC1"]),
        ("ALTER USER app PASSWORD EXPIRE;", []),
        ("ALTER USER app IDENTIFIED BY RANDOM PASSWORD;", []),
        ("Use ALTER USER to rotate passwords for accounts identified by LDAP.", []),
        ("UPDATE users SET password = :pwd WHERE id = :id", []),
        ("SELECT id FROM users WHERE email = ? AND password = ?", []),
        ("UPDATE users SET password = 'Hunter2x9' WHERE id = 1", ["Hunter2x9"]),
        # MySQL's current password, and a second account's clause.
        (
            "ALTER USER app IDENTIFIED BY 'x9' REPLACE 'Old9Secret';",
            ["x9", "Old9Secret"],
        ),
        (
            "CREATE USER 'a'@'%' IDENTIFIED BY 'x9', 'b'@'%' IDENTIFIED BY 'Other9x';",
            ["x9", "Other9x"],
        ),
    ],
)
def test_sql(text, want):
    assert _read(text) == want


# ------------------------------------------------------------------ XML, code
def test_xml_elements_and_attributes():
    assert _read("<password>Hunter2x9</password>") == ["Hunter2x9"]
    assert _read('<add key="DbPassword" value="Hunter2x9"/>') == ["Hunter2x9"]
    assert _read("<name>db.password</name>\n<value>Hunter2x9</value>") == ["Hunter2x9"]


def test_a_written_mark_is_no_xml_element():
    assert _values("x <PASSWORD_0123456789abcdef> y\n" + "a\n" * 20) == []


def test_a_setter_call():
    assert _read('os.environ.setdefault("API_TOKEN", "tok9x8y7")') == ["tok9x8y7"]


# ------------------------------------------------------------------ regions
def test_a_comment_in_a_parsed_block_is_read():
    text = "db:\n  host: h\n  # password: Hunter2x9Q\n  user: app\n"
    assert _values(text) == ["Hunter2x9Q"]


def test_a_region_s_bytes_are_read_by_it_alone():
    # The line reader reads no byte a region owns: one span, not two.
    text = "db:\n  password: Hunter2x9Q\n"
    assert [(s.start, s.end) for s in find_secrets(text)] == [(16, 26)]


# ------------------------------------------------------------------ rule 3a
@pytest.mark.parametrize(
    "text, want",
    [
        (
            'apiVersion: v1\nkind: Secret\nstringData:\n  password: "abc"def9\n'
            "  conf: s3cr3tvalue9\n",
            ['"abc"def9', "s3cr3tvalue9"],
        ),
        (
            '{"url": "postgres://user:pa"ss@host/db", "password": "hunter2abc"}',
            ['postgres://user:pa"ss@', "hunter2abc"],
        ),
        (
            "a:\n  password: @hunter2x9\n  token: `abcd1234\n  secret: |\n"
            "    line1secret\n    line2secret\n",
            ["@hunter2x9", "`abcd1234", "line1secret\n    line2secret"],
        ),
    ],
)
def test_rule_3a_stands_in_the_breaking_values(text, want):
    assert _values(text) == want


def test_rule_3a_holds_the_mark_half_open():
    # An unclosed list's error mark is at the end of the stream: the value
    # ending there is not stood in, so the list stays a list.
    assert _values("password: [correct horse]\n") == ["correct horse"]


def test_rule_3a_rounds_are_bounded():
    assert structure.STAND_IN_ROUNDS == 4


def test_rule_3a_keeps_the_stood_in_text_for_the_split():
    # A round stands `@abc12345` in; the next failure gives no value. The
    # split then reads the text as stood in, and both passes agree.
    text = (
        "env:\n  - name: DB_PASSWORD\n    token: @abc12345\n    value: s3cretvalue\n"
        "  - name: X\n    value: y\nbad ]: [\n"
    )
    assert _values(text) == ["@abc12345", "s3cretvalue"]


def test_a_culprit_read_the_budget_cuts_short_fails_closed():
    # Under a cap that cuts the culprit read, the pass is withheld rather
    # than charged less than the read it skipped (rule 5).
    text = 'api-1  | {"level":"error","password":"fake-pass-50","msg":"dial tcp'
    assert properties.run(load("secrets"), [("t", text)], {"cap_stable"}) == []


# ------------------------------------------------------------------ cost
_HOSTILE = [
    "SELECT " * 20_000,
    "a=${" * 20_000,
    "password: [" * 20_000,
    "<password>" * 20_000,
    'password: "' * 20_000,
    "x.password:" * 20_000,
    "GRANT x " * 20_000,
    "<a name='password' " * 20_000,
    "a=password:b: v " * 20_000,
    "pw=${a " * 5_000,
]


@pytest.mark.parametrize("text", _HOSTILE)
def test_a_hostile_line_is_read_in_linear_time(text):
    small = text[: len(text) // 4]
    # The steps are exact; the time is the best of three, so a busy worker
    # does not read as a quadratic one.
    assert engine.steps(text) <= 5 * engine.steps(small)
    quarter, whole = _best(small), _best(text)
    # Four times the text, well under sixteen times the time.
    assert whole < 8 * quarter + 0.05


def _best(text: str) -> float:
    times = []
    for _ in range(3):
        started = time.perf_counter()
        find_secrets(text)
        times.append(time.perf_counter() - started)
    return min(times)


# ------------------------------------------------------------------ pre-check
def test_the_pre_check_skips_no_line_a_full_read_finds_a_span_on():
    # A line is read in full only when a trigger can start a key, or a SQL
    # word, a `<`, a `(` or a name/value word is on it; the skip moves no
    # step. On every committed non-blind row, reading every line in full
    # finds what the pre-checked read finds, at the same steps.
    def always(self, a, b):
        original(self, a, b)
        return True

    original = lines.Lines._may_yield
    for r in rowset.load(["issue", "review", "corpus"]):
        if not r.text:
            continue
        checked = lines.read_text(r.text, [])
        lines.Lines._may_yield = always
        try:
            full = lines.read_text(r.text, [])
        finally:
            lines.Lines._may_yield = original
        assert (sorted(checked[0]), checked[1]) == (sorted(full[0]), full[1]), r.id
