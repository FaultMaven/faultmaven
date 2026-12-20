"""#3495: a SQL user statement's password literal is read
(``case-scoped-pii-redaction.md`` §"A SQL user statement's password").

The clause is tied to its statement head: `PASSWORD` and `IDENTIFIED` after
`ALTER|CREATE USER|ROLE|LOGIN|GROUP`, `IDENTIFIED BY` after `GRANT`, and
`= '…'` after `SET PASSWORD FOR <user>`; plus Oracle's unquoted identifier.
Each row is read alike in both sets, gated and ungated, idempotent in every
replace shape, at JSON escape depths 0 to 2 unless it says otherwise. The
rows are the design critique's (#3495, points 1 to 14), each captured by
running the grammar.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    may_match,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

SETS = pytest.mark.parametrize(
    "patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS], ids=["secret", "sanitizer"]
)
DEPTHS = pytest.mark.parametrize("depth", [0, 1, 2])


def _ungated(patterns) -> tuple:
    return tuple(
        dataclasses.replace(p, triggers=(), scope="text", hint=None) for p in patterns
    )


_UNGATED = {id(SECRET_PATTERNS): _ungated(SECRET_PATTERNS)}
_UNGATED[id(SANITIZER_PATTERNS)] = _ungated(SANITIZER_PATTERNS)


def _escaped(text: str, depth: int) -> str:
    """``text`` as a JSON string ``depth`` levels deep, without its quotes."""
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


def _read(text: str, patterns) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


def _holds(text: str, patterns, values: list) -> None:
    """``text`` reads ``values``, gated as ungated, and a second pass changes
    nothing in any replace shape."""
    assert _read(text, patterns) == values
    assert _read(text, _UNGATED[id(patterns)]) == values
    assert failing_shapes(text, patterns, redact_spans) == []


# fmt: off
#: Each statement, and the values read in it (point 7's forms included).
READ = [
    # The issue's rows.
    ("ALTER USER app WITH PASSWORD 'x9Secret';", ["x9Secret"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD 'x9Secret';", ["x9Secret"]),  # pragma: allowlist secret
    ("CREATE USER app IDENTIFIED BY 'x9Secret';", ["x9Secret"]),  # pragma: allowlist secret
    # Point 3: a quoted name is stepped over whole.
    ("ALTER USER 'db-password'@'%' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER 'password' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER 'a;b' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app COMMENT 'rotate; see wiki' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    # Point 5: Oracle's identifier, and MySQL's double-quoted string.
    ("ALTER USER app IDENTIFIED BY Secret9x;", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER scott IDENTIFIED BY tiger DEFAULT TABLESPACE users QUOTA 10M ON users;", ["tiger"]),  # pragma: allowlist secret
    ('CREATE USER app IDENTIFIED BY "Secret9x";', ["Secret9x"]),  # pragma: allowlist secret
    ('psql -c "ALTER USER app IDENTIFIED BY \\"Secret9x\\";"', ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY 'Secret9x' REPLACE 'Old9Secret';", ["Secret9x", "Old9Secret"]),  # pragma: allowlist secret
    # Point 6: no port is exempt.
    ("ALTER USER app PASSWORD '12345';", ["12345"]),  # pragma: allowlist secret
    ("ALTER USER app WITH PASSWORD '5432';", ["5432"]),  # pragma: allowlist secret
    # Point 7.
    ("ALTER USER app WITH PASSWORD 'abc\\';", ["abc\\"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD E'Secret9x\\n';", ["Secret9x\\n"]),  # pragma: allowlist secret
    ("SET PASSWORD FOR app='Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("SET PASSWORD FOR 'my app'@'%' = 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("SET PASSWORD FOR 'app'@'%' = PASSWORD('Secret9x');", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE OR REPLACE USER app IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE GROUP g WITH PASSWORD 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ('ALTER USER "app" WITH PASSWORD \'Secret9x\';', ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER `app` IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER 'app'@'%' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("Alter User app With Encrypted Password 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER  USER   app  WITH  UNENCRYPTED  PASSWORD  'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD 'it''s9Secret';", ["it''s9Secret"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD 'Secret9x' VALID UNTIL '2027-01-01';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER ROLE app WITH PASSWORD 'Secret9x' VALID UNTIL 'infinity';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER IF NOT EXISTS 'app'@'%' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER 'app'@'%' IDENTIFIED BY 'Secret9x', 'b'@'%' IDENTIFIED BY 'Other9Secret';", ["Secret9x", "Other9Secret"]),  # pragma: allowlist secret
    ("GRANT ALL ON *.* TO 'app'@'%' IDENTIFIED BY 'Secret9x' WITH GRANT OPTION;", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app WITH PASSWORD 'Secret9x' CONNECTION LIMIT 5; SELECT 'next literal';", ["Secret9x"]),  # pragma: allowlist secret
    # Point 9, ruled: every hash form.
    ("ALTER USER app PASSWORD 'md5a3556571e93b0d20722ba62be61e8c2d';", ["md5a3556571e93b0d20722ba62be61e8c2d"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD 'SCRAM-SHA-256$4096:abc$def:ghi';", ["SCRAM-SHA-256$4096:abc$def:ghi"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY VALUES 'S:ABCDEF0123456789';", ["S:ABCDEF0123456789"]),  # pragma: allowlist secret
    ("CREATE USER app IDENTIFIED WITH mysql_native_password AS '*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19';", ["*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19"]),  # pragma: allowlist secret
    ("GRANT USAGE ON *.* TO 'app'@'%' IDENTIFIED BY PASSWORD '*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19';", ["*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19"]),  # pragma: allowlist secret
    # Where a statement is quoted, logged or embedded.
    ('psql -c "ALTER USER app WITH PASSWORD \'Secret9x\';"', ["Secret9x"]),  # pragma: allowlist secret
    ("mysql -e \"ALTER USER 'app'@'%' IDENTIFIED BY 'Secret9x';\"", ["Secret9x"]),  # pragma: allowlist secret
    ("2026-12-19 08:00:01 UTC [123] LOG:  statement: ALTER ROLE app WITH PASSWORD 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ('{"sql": "ALTER USER app WITH PASSWORD \'Secret9x\';"}', ["Secret9x"]),  # pragma: allowlist secret
    ("op.execute(\"ALTER ROLE app WITH LOGIN PASSWORD 'Secret9x'\")", ["Secret9x"]),  # pragma: allowlist secret
    # Point 8: a word starts after an escape too (a JSON-logged statement).
    ('{"message":"statement: ALTER ROLE app\\n\\tPASSWORD \'Secret9x\'"}', ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app\\n\\tIDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("x\\nALTER USER app PASSWORD 'Secret9x'", ["Secret9x"]),  # pragma: allowlist secret
    ("x\\tSET PASSWORD FOR app = 'Secret9x'", ["Secret9x"]),  # pragma: allowlist secret
    # Beside the other readers: separate spans, none swallowing the next.
    ("mysql -uroot -pRoot9Secret -e \"ALTER USER 'app'@'%' IDENTIFIED BY 'Secret9x'\"", ["Root9Secret", "Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER app WITH PASSWORD 'Secret9x'; -- password = 'Other9Secret'", ["Secret9x", "Other9Secret"]),  # pragma: allowlist secret
    ('{"alter user":"x","password":"hunter2x"}', ["hunter2x"]),  # pragma: allowlist secret
    # The review of #3510. Finding 3: Oracle's identifier with no `;` after it.
    ('{"sql":"ALTER USER app IDENTIFIED BY Tiger9x"}', ["Tiger9x"]),  # pragma: allowlist secret
    ('cur.execute("ALTER USER app IDENTIFIED BY Tiger9x")', ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x\nGRANT CONNECT TO app", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x -- rotated", ["Tiger9x"]),  # pragma: allowlist secret
    # Nit 5: an `E` or `N` prefix in either case.
    ("ALTER USER app WITH PASSWORD e'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app WITH PASSWORD E'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app WITH PASSWORD n'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app WITH PASSWORD N'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    # Nit 8: a spaced expression is exempt only after a reference's opening.
    ("ALTER USER app WITH PASSWORD '$(/bin/echo hunter2)';", ["$(/bin/echo hunter2)"]),  # pragma: allowlist secret
    # Nits 6 and 7: MySQL and MariaDB plugins, and dollar quotes.
    ("CREATE USER 'a'@'%' IDENTIFIED WITH 'caching_sha2_password' BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("GRANT ALL ON *.* TO 'a'@'%' IDENTIFIED WITH mysql_native_password BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER app IDENTIFIED VIA ed25519 USING PASSWORD('Secret9x');", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER app IDENTIFIED VIA mysql_native_password USING '*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19';", ["*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD $$Secret9x$$;", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app PASSWORD $pw$Secret9x$pw$;", ["Secret9x"]),  # pragma: allowlist secret
    # The delta review of #3510. B: Oracle's identifier ends at any other character.
    ("Run `ALTER USER app IDENTIFIED BY Tiger9x` to rotate.", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x.", ["Tiger9x"]),  # pragma: allowlist secret
    ("<code>ALTER USER app IDENTIFIED BY Tiger9x</code>", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x, then", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x/*c*/", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x # c", ["Tiger9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY Tiger9x|x", ["Tiger9x"]),  # pragma: allowlist secret
    # J: a clause between the account and `IDENTIFIED BY`.
    ("ALTER USER hr ACCOUNT UNLOCK IDENTIFIED BY Hr9pass;", ["Hr9pass"]),  # pragma: allowlist secret
    ("SET  PASSWORD FOR app = 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER IF NOT EXISTS app IDENTIFIED BY Hr9pass;", ["Hr9pass"]),  # pragma: allowlist secret
    # F: a hash plugin's `AS` string is read.
    ("CREATE USER app IDENTIFIED WITH caching_sha2_password AS '$A$005$abcdef';", ["$A$005$abcdef"]),  # pragma: allowlist secret
]

#: Prose and statements that set no password stay clear (points 4 and 6, and
#: the plan's rows): a reference, a mark, a status word or one spaced
#: expression is exempt, and an Oracle identifier never starts with a mark.
CLEAR = [
    "the password 'policy' is strict",
    "set the password to 'x9Secret' please",
    "GRANT x TO y; -- password 'abc'",
    "the grant is for q3 = 'budget cycle'",
    "grant application for visa = 'approved'",
    "alter role names for clarity = 'ok then'",
    "grant them access, then the password 'TempPass1' is emailed",
    "We grant access with password 'reset-flow' enabled by default",
    "GRANT role_x TO bob -- he asked: what is the password 'thing' for",
    "create a user and set a password 'like this'",
    "CREATE ROLE app WITH LOGIN PASSWORD NULL;",
    "ALTER USER app WITH PASSWORD '${PW}';",
    "ALTER USER app WITH PASSWORD 'true';",  # pragma: allowlist secret
    "ALTER USER app WITH PASSWORD 'null';",  # pragma: allowlist secret
    "ALTER USER app WITH PASSWORD '{{ x }}';",
    "ALTER USER app WITH PASSWORD '%s';",
    "ALTER USER app WITH PASSWORD '$1';",
    "ALTER USER app WITH PASSWORD '***';",
    "ALTER USER app WITH PASSWORD '<password>';",
    "ALTER USER app WITH PASSWORD '[REDACTED]';",
    "ALTER USER app WITH PASSWORD '<PASSWORD_0123456789abcdef>';",
    'ALTER USER app IDENTIFIED BY "${PW}";',
    "CREATE USER app IDENTIFIED BY <password>;",
    "CREATE USER app IDENTIFIED BY [REDACTED];",
    "CREATE USER app IDENTIFIED BY &pw;",
    "CREATE USER app IDENTIFIED BY :pw;",
    "CREATE USER app IDENTIFIED BY ${PW};",
    "CREATE USER app IDENTIFIED EXTERNALLY;",
    "GRANT SELECT ON t TO app;",
    "CREATE USER app; INSERT INTO t VALUES ('hello', 'world');",
    "GRANT ALL ON db.* TO 'app'@'%' WITH GRANT OPTION;",
    "ALTER USER app SET search_path = 'x';",
    "CREATE ROLE r; COMMENT ON ROLE r IS 'password rotated'",
    "SET PASSWORD_LOCK_TIME = 3",
    "ALTER USER app WITH PASSWORD '$(cat /run/pw)';",
    "ALTER USER app PASSWORD $$<PASSWORD_0123456789abcdef>$$;",
    "ALTER USER app PASSWORD $$${PW}$$;",
    "ALTER USER app PASSWORD $1;",
    "CREATE USER app IDENTIFIED VIA unix_socket;",
    # The delta review of #3510. F: a plugin's service, realm or DN is no password.
    "CREATE USER app IDENTIFIED VIA pam USING 'mariadb';",
    "CREATE USER app IDENTIFIED VIA gssapi USING 'app@EXAMPLE.COM';",
    "CREATE USER app IDENTIFIED WITH 'authentication_ldap_simple' AS 'cn=app,dc=example,dc=com';",
    # G: a template's slot is a reference.
    "f\"ALTER ROLE {role} WITH PASSWORD '{new_password}'\"",
    "ALTER USER app PASSWORD '{}';",
    "ALTER USER app PASSWORD '@@NEW_PASSWORD@@';",
    "ALTER USER app PASSWORD '%NEW_PASSWORD%';",
]

#: Prose read as it reads ("Read in prose, accepted"): each sits where a
#: statement's clause would.
PROSE_READ = [
    ("To create user accounts, set the password 'hunter2Example' in the form", ["hunter2Example"]),  # pragma: allowlist secret
    ("grant: the user identified by 'employee id' gets access", ["employee id"]),
    ("create role binding for sa identified by 'system:serviceaccount:x'", ["system:serviceaccount:x"]),
    ("Please set password for alice = 'whatever she picks'", ["whatever she picks"]),
    ("create user records identified by their employee number", ["their"]),
]

#: Named limits, each read as it reads, at every depth.
LIMITS = [
    # A shell-quoted literal: `\'` is read, the password left in clear.
    ("psql -c 'ALTER USER app WITH PASSWORD '\\''Secret9x'\\'';'", ["\\'"]),  # pragma: allowlist secret
    # A Python-escaped literal.
    ("cur.execute('ALTER USER app WITH PASSWORD \\'Secret9x\\'')", []),  # pragma: allowlist secret
    # An unclosed literal on a cut line.
    ("ALTER USER app WITH PASSWORD 'Secret9x", []),  # pragma: allowlist secret
    # A database link.
    ("CREATE DATABASE LINK l CONNECT TO app IDENTIFIED BY 'Secret9x' USING 'tns';", []),  # pragma: allowlist secret
    # MySQL's bare `REPLACE <old>`.
    ("ALTER USER app IDENTIFIED BY Secret9x REPLACE Old9Secret;", ["Secret9x"]),  # pragma: allowlist secret
    # `N'…'` after `PASSWORD =`: the keyed family's reading, as on main.
    ("CREATE LOGIN app WITH PASSWORD = N'Secret9x';", ["N'Secret9x';"]),  # pragma: allowlist secret
]
# fmt: on


@SETS
@DEPTHS
@pytest.mark.parametrize("text, values", READ)
def test_a_sql_password_is_read(text, values, depth, patterns):
    _holds(_escaped(text, depth), patterns, [_escaped(v, depth) for v in values])


@SETS
@DEPTHS
@pytest.mark.parametrize("text", CLEAR)
def test_prose_and_exempt_values_stay_clear(text, depth, patterns):
    _holds(_escaped(text, depth), patterns, [])


@SETS
@DEPTHS
@pytest.mark.parametrize("text, values", PROSE_READ)
def test_the_prose_a_clause_reads_is_pinned(text, values, depth, patterns):
    _holds(_escaped(text, depth), patterns, values)


@SETS
@DEPTHS
@pytest.mark.parametrize("text, values", LIMITS)
def test_a_named_limit_reads_as_it_reads(text, values, depth, patterns):
    _holds(_escaped(text, depth), patterns, [_escaped(v, depth) for v in values])


@SETS
def test_spacing_and_lines_are_named_limits(patterns):
    """Tab-only spacing reads raw, never in a JSON string (its `\\t` are
    text); a clause on a later line is unread raw, and read in a JSON string,
    where the newline is `\\n` text (point 13). A dollar-quoted literal
    holding a `$` or written over lines is unread."""
    tabs = "ALTER\tUSER\tapp\tWITH\tPASSWORD\t'Secret9x';"  # pragma: allowlist secret
    assert _read(tabs, patterns) == ["Secret9x"]
    assert [_read(_escaped(tabs, d), patterns) for d in (1, 2)] == [[], []]
    later = "ALTER USER app\n  WITH PASSWORD 'Secret9x';"  # pragma: allowlist secret
    assert _read(later, patterns) == []
    for dollars in ("$$Secret\n9x$$", "$$Sec$ret9x$$", "$pw$Sec$ret9x$pw$"):
        assert _read(f"ALTER USER app PASSWORD {dollars};", patterns) == []


# fmt: off
#: Point 1's rows, each with what main reads in it: raw, the value run to its
#: last character; in a JSON string, to its closing quote.
KEYED = [
    ('db_password=abc,password="setS3cret pass phrase"', 'abc,password="setS3cret pass phrase'),  # pragma: allowlist secret
    ('db_password=abc,password="resetS3cret pass phrase"', 'abc,password="resetS3cret pass phrase'),  # pragma: allowlist secret
    ('token=;token="setABC def ghi"', ';token="setABC def ghi'),
]
# fmt: on


@SETS
@DEPTHS
@pytest.mark.parametrize("text, raw", KEYED)
def test_a_statement_word_cuts_no_keyed_value(text, raw, depth, patterns):
    """Point 1: both entries are ``keyless``, so `set` inside a value starts
    no key, and the swallowed view reads the value whole, as on main."""
    value = raw if depth == 0 else _escaped(raw + '"', depth)
    _holds(_escaped(text, depth), patterns, [value])
    assert not {"alter", "create", "grant", "set"} & set(secret_patterns._KEY_TRIGGERS)


# fmt: off
#: Findings 1 and 2 of #3510's review: a statement inside a value a view
#: reads (``_opened``) or a masked round reads on its next line. Each span is
#: main's, whole: the SQL span is joined last and never splits it.
MAINS_VALUE = [
    ('user_token: token:"hunter2 ALTER USER app PASSWORD \'pw9x\' hunter3"', 'token:"hunter2 ALTER USER app PASSWORD \'pw9x\' hunter3'),  # pragma: allowlist secret
    ('password_old=password2="x y ALTER USER app PASSWORD \'pw9x\' z"', 'password2="x y ALTER USER app PASSWORD \'pw9x\' z'),  # pragma: allowlist secret
]
NEXT_LINE = [
    "password:\n  ALTER USER app PASSWORD 'pw9x' Hunter2Secret99\n",  # pragma: allowlist secret
    "db_password:\n  ALTER USER app IDENTIFIED BY 'pw9x' REPLACE OldSecret9;",  # pragma: allowlist secret
]
# fmt: on


@SETS
@DEPTHS
@pytest.mark.parametrize("text, raw", MAINS_VALUE)
def test_a_statement_inside_a_reopened_value_keeps_mains_span(
    text, raw, depth, patterns
):
    value = raw if depth == 0 else _escaped(raw + '"', depth)
    _holds(_escaped(text, depth), patterns, [value])


@SETS
@pytest.mark.parametrize("row", NEXT_LINE)
def test_a_statement_on_a_next_line_value_keeps_mains_span(row, patterns):
    """In JSON-escaped YAML, the next-line value is main's span, whole."""
    once = json.dumps({"stdout": row})
    twice = json.dumps({"log": once})
    _holds(once, patterns, [once[once.index("\\n") : -2]])
    _holds(twice, patterns, [twice[twice.index("\\\\n") :]])


_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA"
    + "x" * 64
    + "\n-----END RSA PRIVATE KEY-----"
)
_JWT = "eyJ" + "a" * 250 + "." + "b" * 250 + ".c"
# fmt: off
#: Items A, C and D of #3510's delta review: what a second pass reads, the
#: first reads (``_last_read``). A: a span over a quote, a `;` or a line
#: break in the gap; C: a one-character first password; D: a long span in
#: the gap. Each row and the passwords read in it.
SECOND_PASS = [
    ("ALTER USER app DB_PASSWORD=fake'db-pass-51 PASSWORD 'pw9x'", ["pw9x"]),  # pragma: allowlist secret
    ("CREATE USER app password=a;b IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("CREATE USER app COMMENT '" + _PEM + "' IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
    ("ALTER USER app IDENTIFIED BY 'x' REPLACE 'Old9Secret';", ["x", "Old9Secret"]),  # pragma: allowlist secret
    ("CREATE USER 'a'@'%' IDENTIFIED BY 'x', 'b'@'%' IDENTIFIED BY 'Other9Secret';", ["x", "Other9Secret"]),  # pragma: allowlist secret
    ("ALTER USER app COMMENT " + _JWT + " IDENTIFIED BY 'Secret9x';", ["Secret9x"]),  # pragma: allowlist secret
]
# fmt: on


@SETS
@DEPTHS
@pytest.mark.parametrize("text, passwords", SECOND_PASS)
def test_the_first_pass_reads_what_a_second_would(text, passwords, depth, patterns):
    text = _escaped(text, depth)
    read = "".join(_read(text, patterns))
    assert all(_escaped(p, depth) in read for p in passwords)
    assert failing_shapes(text, patterns, redact_spans) == []


@pytest.mark.parametrize(
    "word", ["offset", "dataset", "created_at", "asset_path", "settings", "grant_type"]
)
def test_a_word_holding_a_statement_word_reads_nothing(word):
    """Item H: a statement's triggers are its words with a blank, so a key
    or value that only holds one (`set` in `offset`) is not read at all."""
    assert not may_match(word, secret_patterns._SQL_PATTERNS)


def test_the_config_extractor_reads_within_its_budget():
    """Item H, as found: a large JSON config of such words reads within the
    budget and redacts its one secret, as on main."""
    record = {"offset": 1, "dataset": "d", "created_at": "c", "asset_path": "/a"}
    record["settings"] = {"reset_on_create": True, "alter_mode": "preset"}
    records = [dict(record, offset=i) for i in range(3200)]
    records[7]["password"] = "hunter2x"  # pragma: allowlist secret
    result = StructuredConfigExtractor().extract(json.dumps({"r": records}, indent=2))
    assert "read_budget_reached" not in result.file_meta
    assert result.file_meta["secrets_redacted"] == 1


def test_no_other_reading_sees_a_sql_span():
    """Both entries are ``last``: every reading but theirs scans the set
    without them, and their spans are joined after it settles."""
    for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS):
        rest, last = secret_patterns._without_last(patterns)
        assert len(last) == 2 and all(p.keyless for p in last)
        assert not any(p.last for p in rest) and len(rest) == len(patterns) - 2


@SETS
@pytest.mark.parametrize("users", [8, 12])
def test_more_than_eight_passwords_redact_the_statement(users, patterns):
    """Point 14: one match per head, the rest found by masked rounds; past
    ``_MAX_MASKED_ROUNDS`` the line is redacted whole."""
    text = (
        "CREATE USER "
        + ", ".join(f"'u{i}'@'%' IDENTIFIED BY 'Secret9x{i}'" for i in range(users))
        + ";"
    )
    found = _read(text, patterns)
    if users <= secret_patterns._MAX_MASKED_ROUNDS:
        assert found == [f"Secret9x{i}" for i in range(users)]
    else:
        assert found == [text]
    assert failing_shapes(text, patterns, redact_spans) == []


def _gate(line: str) -> tuple:
    body = "# Reset a database password\n\n## Steps\n\n```sql\n" + line + "\n```\n"
    return find_security_hazards(body)


def test_the_runbook_gate_refuses_a_literal_sql_password():
    """Point 10: a behaviour change for runbook authors. A placeholder or a
    reference stays accepted; a literal is a hardcoded credential."""
    assert _gate("ALTER USER app WITH PASSWORD '<password>';") == ([], [])
    assert _gate("ALTER USER app WITH PASSWORD '${NEW_PASSWORD}';") == ([], [])
    errors, warnings = _gate(
        "ALTER USER app WITH PASSWORD 'Secret9x';"  # pragma: allowlist secret
    )
    assert len(errors) == 1 and "hardcoded credential" in errors[0]
    assert warnings == []


@pytest.mark.parametrize(
    "line",
    [
        "GRANT ALL ON *.* TO 'app'@'%' IDENTIFIED BY 'Secret9x';",  # pragma: allowlist secret
        "ALTER USER app PASSWORD 'Secret9x'",  # pragma: allowlist secret
        "ALTER USER app IDENTIFIED BY new_password;",
        "alter user app with password 'Secret9x';",  # pragma: allowlist secret
        "psql -c \"alter user app password 'Secret9x'\"",  # pragma: allowlist secret
        # Item I of #3510's delta review: inline code, a comment, a clause after.
        "Run `alter user app password 'Secret9x'` now.",  # pragma: allowlist secret
        "ALTER USER app PASSWORD 'Secret9x' -- rotate",  # pragma: allowlist secret
        "ALTER USER app PASSWORD 'Secret9x' VALID UNTIL '2027-01-01';",  # pragma: allowlist secret
        "CREATE USER app IDENTIFIED BY Secret9x DEFAULT TABLESPACE users;",  # pragma: allowlist secret
    ],
)
def test_the_gate_refuses_a_statement_written_as_sql(line):
    """Its head in capitals, after a backtick or a double quote, or first on a
    line ending with `;` (``sql_shaped``), outside a fence too."""
    errors, _ = find_security_hazards("# Accounts\n\n## Steps\n\n" + line + "\n")
    assert len(errors) == 1 and "hardcoded credential" in errors[0]


@pytest.mark.parametrize(
    "line",
    [
        "Create user accounts identified by email address.",
        "Alter role members identified by group name in the directory.",
        "Grant the role to users identified by 'tag:prod' in the inventory.",
        # Items E, F and G of #3510's delta review.
        "- Create user accounts identified by email",
        "## Create user accounts identified by email",
        "Grant the role to users identified by 'tag:prod'",
        "Create user accounts identified by Okta's directory groups.",
        "We create user records identified by email; each gets a welcome mail.",
        "CREATE USER app IDENTIFIED VIA pam USING 'mariadb';",
        "CREATE USER app IDENTIFIED VIA gssapi USING 'app@EXAMPLE.COM';",
        "f\"ALTER ROLE {role} WITH PASSWORD '{new_password}'\"",
        "ALTER USER app PASSWORD '{}';",
        "ALTER USER app PASSWORD '@@NEW_PASSWORD@@';",
        "ALTER USER app PASSWORD '%NEW_PASSWORD%';",
    ],
)
def test_the_gate_accepts_prose_naming_accounts_identified_by_something(line):
    """Finding 4 of #3510's review and item E of its delta: the gate reads a
    SQL password only where the statement is written as SQL (``sql_shaped``);
    redaction still reads such prose as it did (``PROSE_READ``)."""
    body = "# Accounts\n\n## Steps\n\n" + line + "\n"
    assert find_security_hazards(body) == ([], [])


def test_a_lower_case_statement_without_its_end_is_a_named_gate_limit():
    """Lower case, outside inline code and a double quote, on a line that
    does not end with `;`: the gate cannot tell it from prose, so it is
    accepted; redaction still reads it."""
    line = "alter user app password 'Secret9x'"  # pragma: allowlist secret
    assert _gate(line) == ([], [])
    assert _read(line, SECRET_PATTERNS) == ["Secret9x"]
