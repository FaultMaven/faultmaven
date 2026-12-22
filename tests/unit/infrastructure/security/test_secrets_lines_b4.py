"""Stage B4's line reader (``secrets.lines``) and rule 3a, unit by unit.

The acceptance rows are judged in ``test_secrets_acceptance_gate_b4.py``;
these pin each rule of the reader's docstring on a minimal text.
"""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secrets import engine, lines, structure
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from tests.eval.redaction_acceptance import bounds, properties, rowset
from tests.eval.redaction_acceptance.engines import load
from tests.wallclock.growth import assert_linear_growth

pytestmark = pytest.mark.unit


def _values(text: str) -> list[str]:
    return [text[s.start : s.end] for s in find_secrets(text)]


def _read(text: str) -> list[str]:
    return [text[a:b] for a, b, _ in lines.read_text(text, [])]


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
        # A collection only opened is on the lines below; quoted, a value.
        ("password: {", []),
        ("password=[[ ", []),
        ('password: "{"', ["{"]),
        ("password: {9Xq2w", ["{9Xq2w"]),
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
        "reset_password=true",
        "input_token: 1234 output_token: 88",
        "password:8080",
        "token:12:30:45",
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


@pytest.mark.parametrize(
    "text, want",
    [
        ("<password>\n  Hunter2x9\n</password>", ["Hunter2x9"]),
        ("<password><![CDATA[Hunter<2x9]]></password>", ["Hunter<2x9"]),
        # A `<` that opens no tag is text; a comment is skipped, not a veto.
        ("<password>Hunter<2x9</password>", ["Hunter<2x9"]),
        ("<password><!-- old --> Hunter2x9</password>", ["<!-- old --> Hunter2x9"]),
        # One element that holds only text is its parent's value.
        ("<secret><value>Hunter2x9</value></secret>", ["Hunter2x9"]),
        (
            "<credentials><password>Hunter2x9</password><user>bob</user></credentials>",
            ["Hunter2x9"],
        ),
        # Any other tag before the close: no value (a named limit).
        ("<password>Hunter2x9\n<user>bob</user>", []),
        # A `<` a value holds vetoes nothing, on either pass (W1).
        ('<password>k token="a<b" </password>', ['k token="a<b"']),
    ],
)
def test_an_element_s_value(text, want):
    assert _values(text) == want


def test_an_element_has_no_window():
    # A limit counted in characters moves when a mark is written before it.
    filler = "line of text\n" * 2000
    text = f"<password>{filler}Hunter2x9</password>"
    assert _values(text) == [f"{filler}Hunter2x9"]


@pytest.mark.parametrize(
    "text, want",
    [
        (
            "UPDATE u SET password = crypt('Hunter2x9', gen_salt('bf')) WHERE id = 1",
            ["Hunter2x9", "bf"],
        ),
        (
            "UPDATE u SET password = md5('Hunter2x9'), secret = other_col WHERE id = 1",
            ["Hunter2x9", "other_col"],
        ),
        (
            "UPDATE u SET password = E'Hunt\\'2x9' WHERE token = N'Zx81kd92LqPm77'",
            ["Hunt\\'2x9", "Zx81kd92LqPm77"],
        ),
        ("UPDATE u SET password = $q$Hunter2x9$q$ WHERE id = 1", ["Hunter2x9"]),
        # A bind is a name in one case, as `main` judges it.
        ("update cfg set password=:Winter2026x", [":Winter2026x"]),
        ("update cfg set password=:new_password", []),
        # A `;` or a head a value holds ends and starts nothing.
        ("update t set token='a;b', password=?", ["a;b"]),
        (
            "secret=select x from y password: Hunter2x9",
            ["select x from y", "Hunter2x9"],
        ),
        # A pair outside the clause's grammar is read as on any line.
        ("update t set x=1; export password=?Hunter2x9", ["?Hunter2x9"]),
        (
            'psql -c "update u set password=Hunter2x9 where id=1" token=abc123def',
            ["Hunter2x9", "abc123def"],
        ),
    ],
)
def test_a_dml_statement_owns_no_bytes(text, want):
    assert _values(text) == want


@pytest.mark.parametrize(
    "text, want",
    [
        ("password:12345678", ["12345678"]),
        ("password:12345abcQ", ["12345abcQ"]),
        # Each its own mark, so an address reads alike wherever it stands (CR).
        ("token:10.0.0.1:8080 ok", ["10.0.0.1", ":8080"]),
        ("reset_password=NewPass123x", ["NewPass123x"]),
        ("input_token=abc123def456ghi", ["abc123def456ghi"]),
        ("postgres://app:pw-17@db:5432/orders", ["pw-17"]),
    ],
)
def test_a_glued_or_counted_value(text, want):
    assert _values(text) == want


def test_a_bracket_a_value_holds_closes_nothing():
    # `[` is in the first value: on the next pass it is a mark's.
    text = "token=<![CDATA[token=]]>"
    assert properties.run(load("secrets"), [("t", text)], {"idempotent"}) == []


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
            ['pa"ss', "hunter2abc"],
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


def test_a_culprit_read_is_stable_under_any_cap():
    text = 'api-1  | {"level":"error","password":"fake-pass-50","msg":"dial tcp'
    assert properties.run(load("secrets"), [("t", text)], {"cap_stable"}) == []


@pytest.mark.parametrize("count", [4, 5, 9])
def test_rule_3a_past_its_rounds_stands_every_value_in(count):
    # No give-up: what follows the values is read as it is after four.
    values = [f"@brk{i}Xq9" for i in range(count)]
    text = (
        "service: billing\n"
        + "".join(f"password{i}: {v}\n" for i, v in enumerate(values))
        + "image: registry/billing:1.4.2\nnotes: plain\n"
    )
    assert _values(text) == values
    pairs = ", ".join(f'"password{i}": {v}' for i, v in enumerate(values))
    assert _values('{"a": 1, ' + pairs + ', "b": "plain"}') == values


# ------------------------------------------------------------------ cost
#: A unit repeated on one line, and how many times at the smallest size.
_HOSTILE = [
    ("SELECT ", 512),
    ("a=${", 512),
    ("password: [", 256),
    ("<password>", 256),
    ('password: "', 256),
    ("x.password:", 256),
    ("GRANT x ", 512),
    ("<a name='password' ", 128),
    ("a=password:b: v ", 128),
    ("pw=${a ", 256),
    ("pass,", 512),
    ("'pass", 512),
    ("'password=$( '", 256),
    ("<password>x ", 256),
    ("UPDATE t SET a=1, password=f('x') ", 64),
    ("[app password=p]: ok ", 128),
    ('password:]\\": ', 128),
    ("{url: https://u:p@h/x, password: [a]}, ", 64),
    # Quotes and keys side by side: the string a key stands in is found once.
    ("''''' token=x ", 256),
    ("' password=v ", 256),
    ("\\' token=x ", 256),
    ("'a \"b password=v ' ", 256),
    ("password=v ''", 256),
]
#: The same, after a head or before a tail that makes the unit cost.
_HOSTILE_IN = [
    ("password <a ", "a", "", 4096),
    ("<add password=", "Zq9", " />", 2048),
    ("", "name=token [x] ", " value=v", 128),
    ('<p name="db.secret">', "secret: |\n    pw9{{ x }}", "", 64),
    ("", "&token='=<a>#'x'", "", 128),
    ("[", '{"name":"DB_PASSWORD","value":""},', "]", 128),
    ("password: [", "a,", "]", 512),
    ("", "[REDACTED]?password=,$$", "", 256),
    ("password=", "name: </p>", "", 1024),
    ("? ;    token: \\[", "1[REDACTED]\\']]]>", "", 256),
]


@pytest.mark.parametrize("unit, small", _HOSTILE)
def test_a_hostile_line_is_read_in_linear_time(unit, small):
    assert_linear_growth(
        find_secrets, lambda n: unit * n, small=small, label=f"{unit!r} repeated"
    )


@pytest.mark.parametrize("head, unit, tail, small", _HOSTILE_IN)
def test_a_hostile_text_is_read_in_linear_time(head, unit, tail, small):
    assert_linear_growth(
        find_secrets,
        lambda n: head + unit * n + tail,
        small=small,
        label=f"{unit!r} repeated after {head!r}",
    )


def test_a_line_a_value_before_it_reaches_into_is_not_kept_by_its_text():
    # Its own reading there lacks what the look-ahead took; the same text
    # later on is read in full.
    repeated = '<add key="ApiSecret" value="s3cr3tval"/>\n'
    got = find_secrets("level=info name=db.password\n" + repeated * 2)
    assert len(got) == 2, "the second copy is a secret too"


# ------------------------------------------------------------------ pre-check
def test_the_pre_check_skips_no_line_a_full_read_finds_a_span_on():
    # A line is read in full only when a trigger can start a key, or a SQL
    # word, a `<`, a `(` or a name/value word is on it; On every committed non-blind row, reading every line in full
    # finds what the pre-checked read finds.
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
        assert sorted(checked) == sorted(full), r.id


def test_every_line_reader_bound_reaches_the_line_reader(monkeypatch):
    # H6: a hostile text with no trigger word ends before the reader it is
    # named for, and bounds nothing.
    seen = []
    real = lines.Lines._read_line
    monkeypatch.setattr(
        lines.Lines, "_read_line", lambda self, *a: seen.append(1) or real(self, *a)
    )
    for name, (fn, _) in bounds.PLAN7.items():
        if name.startswith("ln-"):
            seen.clear()
            load("secrets").find(fn(64))
            assert seen, name
