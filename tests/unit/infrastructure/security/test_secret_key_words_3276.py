"""#3276: every word of the keyed text families, the config extractor's key
rule and the sanitizer's dict keys is stated once (``SECRET_KEY_WORDS``),
with main's policy for it in each reader. Census v2 pins each key, with its
own value, through the three readers at main's reading, and every one-cell
change the test generates is caught by a census row or the table's rule."""

import hashlib
import json
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    ANY,
    NOT_A_K8S_REF,
    NOT_A_PATH,
    PLACEHOLDERS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    KeyWord,
    TextFamily,
    find_redaction_spans,
    key_rule,
    key_tokens,
    key_words,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

S, Q = "Xy7pQ2mR9vLk4W", "/q2Wn8Lr+Tz4xY7"  # Q: base64 that `is_path` accepts
_PW, _SEC, _TOK, _KEY = PLACEHOLDERS
FORMATS = ("{k}={v}", "{k}: {v}", "      {k}: {v}", '{{"{k}": "{v}"}}', "{k} = {v}",
           '{k} = "{v}"')  # fmt: skip


def _rows(value, text, extractor, placeholder, keys):
    return [(k, value, text, extractor, placeholder) for k in keys.split()]


#: (key, value, the text entity type, the extractor reads it, the dict
#: placeholder), each at main's reading.
CENSUS = [
    *_rows(S, None, False, None, "auth_pass smtp.pass mail.smtp.pass pass userpass DB_PSWD "
           "bind_pw DB_PW ldap.pw pw PW bindpw TS_AUTHKEY psk _auth credentials_file monkey "
           "DB_PASS_FILE X_PASS_RATE DB_PASS_OLD DB_PASS2 passcode_old passcode2 db_pass"),
    *_rows("done", None, False, None, "first_pass"),
    *_rows("http://backend:8080", None, False, None, "nginx_proxy_pass"),
    *_rows("0.98", None, False, None, "test_pass_rate"),
    *_rows("12", None, False, None, "max_pw"),
    *_rows("enabled", None, False, None, "ssl_pass_through two-pass"),
    *_rows("all", None, False, None, "tests_pass"),
    *_rows("ok", None, False, None, "health_check.pass"),
    *_rows("14", None, False, None, "result.pass"),
    *_rows("2026-12-01", None, False, None, "smoke-pass"),
    *_rows("true", None, False, None, "BYPASS"),
    *_rows("3", None, False, None, "PASSED kernel.pw"),
    *_rows(S, None, True, _KEY, "credentials CREDENTIALS DB_CREDENTIALS ldap.bind.credentials "
           "java.naming.security.credentials credential private_key PRIVATE_KEY PrivateKey "
           "encryption_key ENCRYPTION_KEY signing_key access_key ACCESS_KEY shared_access_key "
           "signingkey_id"),
    *_rows("include", None, True, _KEY, "credentials"),
    *_rows("same-origin", None, True, _KEY, "credentials"),
    *_rows("github-token", None, True, _KEY, "credentialsId"),
    *_rows("Ec2InstanceMetadata", None, True, _KEY, "credential_source"),
    *_rows("/var/secrets/key.json", None, True, _KEY, "GOOGLE_APPLICATION_CREDENTIALS"),
    *_rows("none", None, False, _KEY, "credentials"),
    *_rows(S, None, False, _KEY, "master_key MASTER_KEY license_key NEW_RELIC_LICENSE_KEY "
           "APP_KEY DD_APP_KEY AUTH_KEY AccountKey account_key SHARED_KEY CONSUMER_KEY "
           "HMAC_KEY JWT_KEY SESSION_KEY DEPLOY_KEY PresharedKey private_key_ref apikey.x "
           "accesskey.x privatekey.x key.x"),
    *_rows("arn:aws:kms:us-east-1:111122223333:key/1234", None, True, _KEY, "encryption_key_id"),
    *_rows("alias/aws/s3", None, False, _KEY, "kms_master_key_id"),
    *_rows("2f1a", None, True, _KEY, "signing_key_id"),
    *_rows("/etc/gateway/tls/client/tls.key", None, True, _KEY, "private_key"),
    *_rows("server.key", None, True, _KEY, "private_key"),
    *_rows("/etc/ssl/k.pem", None, False, _KEY, "private_key_path"),
    *_rows("user_42", None, False, _KEY, "primary_key partition_key routing_key cache_key "
           "public_key sort_key idempotency_key"),
    *_rows(S, "PASSWORD", True, _PW, "password db_password passphrase pwd OLDPWD"),
    *_rows(S, "API_KEY", True, _KEY, "api_key apiKey api_key_id"),
    *_rows(S, "SECRET", True, _SEC, "client_secret"),
    *_rows(S, "TOKEN", True, _TOK, "auth_token"),
    *_rows(Q, None, True, _KEY, "credentials encryption_key private_key2 private_key "
           "credentials2"),
    *_rows(Q, "API_KEY", True, _KEY, "api_key api_key2"),
    *_rows(Q, "PASSWORD", True, _PW, "password password2"),
    *_rows(Q, None, False, _PW, "pwd"),
    *_rows(Q, "SECRET", True, _SEC, "secret secret2"),
    *_rows(Q, "TOKEN", True, _TOK, "token token2"),
    *_rows(Q, None, False, None, "pwd2"),
    *_rows("x", "PASSWORD", True, _KEY, "userpwd_credentials"),
    *_rows("/S3cr3tP4ss", "PASSWORD", True, _PW, "password"),
    *_rows("/home/app", None, False, _PW, "PWD"),
    *_rows("/home/app", None, False, None, "OLDPWD"),
    *_rows(S, None, False, _PW, "passwordKey pwd_key password.x passwd.x pwd.x"),
    *_rows(S, None, False, _SEC, "secret_ttl secret.x apisecret.x secretkey.x "
           "secretaccesskey.x"),
    *_rows(S, None, False, _TOK, "token_ttl token.x accesstoken.x authtoken.x"),
    *_rows("monitoring/grafana-admin", None, True, _SEC, "secret"),
    *_rows("monitoring/grafana-admin", None, True, _TOK, "token"),
    # Each needed by a narrowing of a word, a list or a guard.
    *_rows(S, "API_KEY", True, _KEY, "api-key"), *_rows(S, "PASSWORD", True, _PW, "passwd"),
    *_rows(S, "SECRET", True, _SEC, "secretkey"), *_rows(S, None, True, _KEY, "private-key"),
    *_rows(S, None, False, _PW, "password_mode pwd_mode"),
    *_rows(S, None, False, _SEC, "secret_ref secret_accessor secret_name secret_arn"),
    *_rows(S, None, False, _TOK, "token_policies token_type token_file token_id token_count "
           "token_limit token_budget"),
    *_rows(S, None, False, None, "credentials_path"),
    *_rows(S, None, False, _KEY, "private_key_name private_key_arn private_key_file"),
    *_rows("monitoring/grafana-admin", "API_KEY", True, _KEY, "api_key"),
    *_rows("monitoring/grafana-admin", "PASSWORD", True, _PW, "password"),
    *_rows("5123", "SECRET", False, _SEC, "secret-key secret_key secretkey"),
    # The words the table adds (#3276 part A): upper-case `*_PASS` and
    # `passcode` where the key ends at the word, every reader alike.
    *_rows(S, "PASSWORD", True, _PW, "RABBITMQ_DEFAULT_PASS RABBITMQ_PASS SMTP_PASS DB_PASS "
           "MAIL_PASS EMAIL_HOST_PASS PASSCODE DB_PASS_ user_passcode"),
    *_rows("http://backend:8080", "PASSWORD", True, _PW, "PROXY_PASS"),
    *_rows("12", None, False, _PW, "TEST_PASS"),
    *_rows("/S3cr3tP4ss", "PASSWORD", True, _PW, "DB_PASS"),
    *_rows("monitoring/grafana-admin", "PASSWORD", True, _PW, "DB_PASS"),
    # They only add: a key another word reads keeps that reading and its type
    # in every reader (a first build retyped these PASSWORD in the dict keys).
    *_rows(S, "SECRET", True, _SEC, "SECRET_PASS AWS_SECRET_PASS secret_passcode"),
    *_rows(S, "TOKEN", True, _TOK, "TOKEN_PASS token_passcode"),
    *_rows(S, "API_KEY", True, _KEY, "API_KEY_PASS"),
    *_rows(S, "PASSWORD", True, _KEY, "KEY_PASS ACCESS_KEY_PASS PRIVATE_KEY_PASS "
           "CREDENTIALS_PASS"),
    *_rows("/home/app", "PASSWORD", True, _PW, "OLDPWD_PASS"),
    # #3494: the four documented `*AUTH` password variables, upper case, a
    # prefix read; no other `*_AUTH` key and no suffix.
    *_rows(S, "PASSWORD", True, _PW, "REDISCLI_AUTH REDIS_AUTH CONSUL_HTTP_AUTH "
           "NOMAD_HTTP_AUTH MY_REDIS_AUTH"),
    *_rows("/S3cr3tP4ss", "PASSWORD", True, _PW, "REDISCLI_AUTH"),
    *_rows("monitoring/grafana-admin", "PASSWORD", True, _PW, "REDISCLI_AUTH"),
    *_rows(S, None, False, None, "REDISCLI_AUTH_FILE rediscli_auth REDIS_1_AUTH SMTP_AUTH "
           "PG_AUTH BASIC_AUTH"),
]  # fmt: skip


def _text(key, value, sets):
    """The entity type text reads the value as in every format, or None;
    a span touching only part of the value fails."""
    seen = set()
    for form in FORMATS:
        text = form.format(k=key, v=value)
        at = text.index(value, len(key))
        for patterns in sets:
            spans = find_redaction_spans(text, patterns)
            cover = [
                s.entity_type
                for s in spans
                if s.start <= at and s.end >= at + len(value)
            ]
            touch = [s for s in spans if s.end > at and s.start < at + len(value)]
            assert cover or not touch, (key, value, form)
            seen.add(cover[0] if cover else None)
    assert len(seen) == 1, (key, value, seen)
    return seen.pop()


def _reading(key, value, sets=(SECRET_PATTERNS, SANITIZER_PATTERNS)) -> tuple:
    return (
        _text(key, value, sets),
        StructuredConfigExtractor()._is_secret_key(key, value),
        DataSanitizer._sensitive_key_redaction(key, value),
    )


@pytest.mark.parametrize("key,value,text,extractor,placeholder", CENSUS)
def test_each_reader_reads_a_key_word_as_main_did(
    key, value, text, extractor, placeholder
):
    assert _reading(key, value) == (text, extractor, placeholder)


def _holds_no_value_where_unread(table) -> bool:
    """A column a reader does not read holds no value: a row the key rules
    and text do not read has no word and no descriptive list (a word with
    none ends its key, #3276)."""
    return all(
        (w.word is None) == (w.text is None and w.extractor is None and w.rule is None)
        and (w.word is not None or w.descriptive is None)
        for w in table
    )


def test_a_column_a_reader_does_not_read_holds_no_value():
    assert _holds_no_value_where_unread(secret_patterns.SECRET_KEY_WORDS)


def _parse(expr, at=0):
    """``expr`` (a key word or a descriptive list) as alternatives, each a
    list of [atom, optional]: an atom is a literal, a `[...]` class (a set;
    one holding a range is a literal), a `(?:...)` group (its alternatives),
    a `(?-i:...)` group (a tuple of its opener and alternatives), or a
    lookbehind, a literal; `(?!)` is one literal."""
    alts, seq = [], []
    while at < len(expr) and expr[at] != ")":
        if expr.startswith("(?!)", at):
            atom, at = "(?!)", at + 4
        elif expr.startswith("(?<=", at):
            end = expr.index(")", at)
            atom, at = expr[at : end + 1], end + 1
        elif expr.startswith("(?:", at) or expr.startswith("(?-i:", at):
            opener = expr[at : expr.index(":", at) + 1]
            atom, at = _parse(expr, at + len(opener))
            atom = atom if opener == "(?:" else (opener, atom)
            at += 1
        elif expr[at] == "[":
            end = expr.index("]", at)
            body = expr[at + 1 : end]
            ranged = "-" in body.strip("-")
            atom, at = expr[at : end + 1] if ranged else set(body), end + 1
        elif expr[at] == "|":
            alts.append(seq)
            seq, at = [], at + 1
            continue
        else:
            atom, at = expr[at], at + 1
        optional = expr.startswith("?", at)
        seq.append([atom, optional])
        at += optional
    return alts + [seq], at


def _show(alts) -> str:
    def atom(a):
        if isinstance(a, set):
            return "[" + "".join(sorted(a, key="_-".find)) + "]"
        if isinstance(a, tuple):
            return a[0] + _show(a[1]) + ")"
        return "(?:" + _show(a) + ")" if isinstance(a, list) else a

    return "|".join("".join(atom(a) + "?" * o for a, o in seq) for seq in alts)


def _narrowings(alts):
    """Each one-step narrowing: an alternative dropped, a class member
    dropped, an optional atom dropped or made required; nested too."""
    for i, seq in enumerate(alts):
        if len(alts) > 1:
            yield alts[:i] + alts[i + 1 :]
        for j, (atom, optional) in enumerate(seq):

            def put(*new, i=i, j=j):
                return alts[:i] + [seq[:j] + list(new) + seq[j + 1 :]] + alts[i + 1 :]

            if optional:
                yield put()
                yield put([atom, False])
            if isinstance(atom, set) and len(atom) > 1:
                yield from (put([atom - {c}, optional]) for c in sorted(atom))
            if isinstance(atom, list):
                yield from (put([inner, optional]) for inner in _narrowings(atom))
            if isinstance(atom, tuple):
                yield from (
                    put([(atom[0], inner), optional]) for inner in _narrowings(atom[1])
                )


def _others(value, choices):
    return [c for c in choices if c != value]


def _mutations():
    """Every one-cell change of the table this test generates: each
    narrowing of a word or a descriptive list (a missing list gains `id`),
    every other value of each guard, placeholder and entity type, the text
    family moved off its trigger or dropped (or one added where there is
    none), each token dropped and one added."""
    entity_types = ("API_KEY", "PASSWORD", "SECRET", "TOKEN")
    for i, w in enumerate(secret_patterns.SECRET_KEY_WORDS):
        expressions = {
            field: (
                [_show(n) for n in _narrowings(_parse(value)[0])] if value else ["key"]
            )
            for field, value in (("word", w.word), ("descriptive", w.descriptive))
        }
        if w.descriptive in (None, "(?!)"):
            expressions["descriptive"] = ["id"]
        text = [TextFamily("SECRET", ("",), ANY)]
        if w.text:
            text = [None, w.text._replace(triggers=("zzz",))] + [
                *(
                    w.text._replace(entity_type=e)
                    for e in _others(w.text.entity_type, entity_types)
                ),
                *(
                    w.text._replace(guard=g)
                    for g in _others(w.text.guard, (ANY, NOT_A_PATH, NOT_A_K8S_REF))
                ),
            ]
        cells = {
            **expressions,
            "text": text,
            "extractor": _others(w.extractor, (None, ANY, NOT_A_PATH)),
            "placeholder": _others(w.placeholder, PLACEHOLDERS),
            "rule": _others(w.rule, (None, ANY, NOT_A_PATH)),
            "tokens": [w.tokens + ("monkey",)]
            + [tuple(t for t in w.tokens if t != drop) for drop in w.tokens],
        }  # fmt: skip
        for field, values in cells.items():
            for value in values:
                yield pytest.param(i, field, value, id=f"{i}-{field}-{value}")


def test_the_expression_reader_round_trips_every_table_expression():
    for w in secret_patterns.SECRET_KEY_WORDS:
        for value in (w.word, w.descriptive):
            if value:
                assert _show(_parse(value)[0]) == value


def _families(table) -> dict:
    """Each text family's words, keyed by its first row (stable under a
    one-cell change), as ``text_families`` groups them."""
    first: dict = {}
    for i, w in enumerate(table):
        if w.text:
            first.setdefault((w.text, w.descriptive), i)
    return {
        first[family]: (family, words)
        for family, words in secret_patterns.text_families().items()
    }


def _rebuilt_sets(full: dict, cut: dict) -> list:
    """Both text sets with each family's six patterns swapped for its
    rebuild in place, a dropped family removed and a new one appended. An
    added family is marked with its place in its table (#3494)."""
    place = {id(t): {at: n for n, at in enumerate(t, 1)} for t in (full, cut)}

    def keyed(table, at):
        (family, descriptive), words = table[at]
        return secret_patterns._keyed(
            family.entity_type, "|".join(words), family.triggers,
            secret_patterns._TEXT_GUARDS[family.guard],
            descriptive, place[id(table)][at] if family.added else 0,
        )  # fmt: skip

    swap: dict = {}
    for at in full:
        old = keyed(full, at)
        swap.update(zip(old, keyed(cut, at) if at in cut else (None,) * len(old)))
    added = tuple(p for at in cut if at not in full for p in keyed(cut, at))
    return [
        tuple(q for q in (swap.get(p, p) for p in patterns) if q is not None) + added
        for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS)
    ]


def _census_under(table, monkeypatch) -> list:
    """Census v2 read by the three readers rebuilt from ``table`` as their
    modules build them."""
    full = _families(secret_patterns.SECRET_KEY_WORDS)
    monkeypatch.setattr(secret_patterns, "SECRET_KEY_WORDS", table)
    sets = _rebuilt_sets(full, _families(table))
    extractor, sanitizer = StructuredConfigExtractor, DataSanitizer
    monkeypatch.setattr(extractor, "_SECRET_KEY_RE", key_rule(key_words(ANY)))
    monkeypatch.setattr(
        extractor, "_PATH_GUARDED_KEY_RE", key_rule(key_words(NOT_A_PATH))
    )
    monkeypatch.setattr(
        sanitizer,
        "_SENSITIVE_KEY_CATEGORIES",
        tuple((p, key_tokens(p)) for p in PLACEHOLDERS),
    )
    monkeypatch.setattr(
        sanitizer,
        "_SUFFIXED_KEY_RULES",
        tuple(key_rule(key_words(ANY, p, added=False)) for p in PLACEHOLDERS),
    )
    monkeypatch.setattr(
        sanitizer,
        "_ADDED_KEY_RULES",
        tuple((p, key_rule(key_words(ANY, p, added=True))) for p in PLACEHOLDERS),
    )
    monkeypatch.setattr(
        sanitizer,
        "_PATH_GUARDED_RULES",
        tuple((p, key_rule(key_words(NOT_A_PATH, p))) for p in PLACEHOLDERS),
    )
    readings = []
    for key, value, *_ in CENSUS:
        try:
            readings.append(_reading(key, value, sets))
        except AssertionError:  # text reads a value in some formats only
            readings.append("partial")
    return readings


def test_the_rebuilt_readers_read_the_census_as_the_modules_do(monkeypatch):
    table = secret_patterns.SECRET_KEY_WORDS
    assert _census_under(table, monkeypatch) == [tuple(r[2:]) for r in CENSUS]


@pytest.mark.parametrize("index,field,value", list(_mutations()))
def test_every_cell_of_the_table_is_needed(index, field, value, monkeypatch):
    """Change one cell, and the table breaks its own rule or a census row
    reads otherwise."""
    table = list(secret_patterns.SECRET_KEY_WORDS)
    table[index] = table[index]._replace(**{field: value})
    assert isinstance(table[index], KeyWord)
    if not _holds_no_value_where_unread(table):
        return
    assert _census_under(tuple(table), monkeypatch) != [tuple(r[2:]) for r in CENSUS]


# --- the family the table adds (#3276 part A) -------------------------------------

#: Main's patterns (every one but the added family's), in order: entity type,
#: expression, flags, triggers and scope, hashed after #3272's opened string
#: and JSON member literal (the opened string's tail and its bare key's word
#: start included), which change the extent every keyed pattern reads,
#: after #3355 step B's list judge reading a mark whole, after #3473's
#: member literal read before the list form, after #3480's list walk
#: stepping over an exempt `-p` element, and after #3495's two SQL
#: statement entries (read last since #3510's review).
#: Moves only with a change to a pattern main reads or a new one among them,
#: never with one of the added family.
MAINS_DIGEST = "738d43f0e06c021493e4b842da338f29c42838715cc82ab57418c87ba2832309"  # pragma: allowlist secret


def _added(patterns) -> tuple:
    return tuple(p for p in patterns if p.added)


def test_every_pattern_main_reads_is_byte_identical_to_mains():
    """The added families (#3276's `*_PASS` and #3494's `*AUTH` variables)
    only add patterns, three each, marked ``added`` and read last; each of
    main's is as main wrote it."""
    added = _added(SECRET_PATTERNS)
    assert len(added) == 6 and not any(p.suffix for p in added)
    assert len(_added(SANITIZER_PATTERNS)) == 6
    rows = [
        (p.entity_type, p.regex.pattern, p.regex.flags, p.triggers, p.scope)
        for p in SECRET_PATTERNS
        if p not in added
    ]
    assert hashlib.sha256(repr(rows).encode()).hexdigest() == MAINS_DIGEST


def test_the_key_triggers_are_mains():
    """The swallowed views cut where main's do: no added family brings a
    trigger of its own (#3494's are in the pairs' gate only)."""
    assert secret_patterns._KEY_TRIGGERS == [
        "://", "akia", "api", "asia", "authorization", "bearer", "eyj", "gho_",
        "ghp_", "ghr_", "ghs_", "ghu_", "github_pat_", "glpat-", "k8s", "mariadb",
        "mysql", "pass", "pk-", "private key", "proxy-authorization", "pwd",
        "secret", "sk-", "token", "xapp-", "xox",
    ]  # fmt: skip


def _covered(text, patterns) -> set:
    return {
        i for s in find_redaction_spans(text, patterns) for i in range(s.start, s.end)
    }


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize(
    "text,value",
    [
        ("DB_PASS: '10.0.0.5password2: 12345", "12345"),
        ("user_passcode: '10.0.0.5password2: 12345", "12345"),
        ("DB_PASS=10.0.0.5mysql -phunter2", "hunter2"),
    ],
)
def test_a_value_main_reads_after_an_added_key_stays_covered(patterns, text, value):
    """#3310's finding A and #3201's example, under an added key: what main's
    patterns cover stays covered, and the sanitizer, which reads the address,
    covers the value."""
    mains = tuple(p for p in patterns if p not in _added(patterns))
    assert _covered(text, patterns) >= _covered(text, mains)
    if patterns is SANITIZER_PATTERNS:
        start = text.rindex(value)
        assert _covered(text, patterns) >= set(range(start, start + len(value)))


#: The stop event of #3276's second build: an added key's span, read before
#: the second view, made the view's read from `-p` bridge two spans, so it
#: was dropped and `hunter2<a>S3cret!` left in clear.
_EVENT = 'pwd:10.0.0.5mysql -phunter2<a>S3cret!@10.0.0.5RABBITMQ_DEFAULT_PASS": "abc,'


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return '{"log": "' + text + '"}' if depth else text


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize(
    "text,values",
    [
        (_EVENT, ("hunter2<a>S3cret!", "abc,")),
        ("--passcode 10.0.0.5token2: 12345", ("12345",)),
    ],
)
def test_the_added_reading_is_joined_last_so_it_only_adds(
    patterns, text, values, depth
):
    """Every character main's patterns cover stays covered, raw and escaped;
    the sanitizer, which reads the address, covers each value."""
    text = _escaped(text, depth)
    mains = tuple(p for p in patterns if p not in _added(patterns))
    assert _covered(text, patterns) >= _covered(text, mains)
    if patterns is SANITIZER_PATTERNS and depth == 0:
        for value in values:
            start = text.rindex(value)
            assert _covered(text, patterns) >= set(range(start, start + len(value)))
    if patterns is SECRET_PATTERNS and values[-1] == "abc,":
        start = text.rindex("abc,")  # escaped at depth 1 and 2, the same four
        assert _covered(text, patterns) >= set(range(start, start + 4))


def _read(text, patterns) -> list:
    return [
        (text[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(text, patterns)
    ]


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize(
    "text,read",
    [
        # Decoded, mapped back to raw: one and two escapes deep.
        ('{"log": "\\"DB_PASS\\": \\"hunter2\\""}', [("hunter2", "PASSWORD")]),
        (
            '{"log": "\\\\\\"DB_PASS\\\\\\": \\\\\\"hunter2\\\\\\""}',
            [("hunter2", "PASSWORD")],
        ),
        # Every line holding a word is read, not only the first.
        (
            "DB_PASS=abc1234\nSMTP_PASS=def5678",
            [("abc1234", "PASSWORD"), ("def5678", "PASSWORD")],
        ),
        # A word written with a `\u` escape is a named limit.
        ('{"log": "\\"DB\\u005fPASS\\": \\"hunter2\\""}', []),
    ],
)
def test_the_added_reading_reads_each_line_and_level(patterns, text, read):
    assert _read(text, patterns) == read


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_the_added_reading_reads_the_masked_text(patterns):
    """`hunter2` after the private key's header is a value only once the
    header's span is masked."""
    text = "MYSQL_ROOT_PASS=-----BEGIN PRIVATE KEY-----hunter2,X_PASS_RATE: ${VAR}"
    start = text.index("hunter2")
    assert _covered(text, patterns) >= set(range(start, start + 7))


def test_a_joined_span_takes_the_leftmost_spans_type():
    """The join merges the added value with the spans the rest reads in it,
    typed as the leftmost: nothing is lost, the IP's type is."""
    text = "2-Passcode=postgres://u:pw9x@10.0.0.5/db"
    assert _read(text, SANITIZER_PATTERNS) == [
        ("postgres://u:pw9x@10.0.0.5/db", "DATABASE_URL")
    ]
    mains = tuple(p for p in SANITIZER_PATTERNS if not p.added)
    assert _read(text, mains) == [
        ("postgres://u:pw9x@", "DATABASE_URL"),
        ("10.0.0.5", "IP_ADDRESS"),
    ]


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize(
    "key,value",
    [
        ("SECRET_PASS", "monitoring/grafana-admin"),
        ("TOKEN_PASS", "monitoring/grafana"),
        ("PWD_PASS", "/home/app"),
        ("OLDPWD_PASS", "/home/app"),
    ],
)
def test_another_words_value_guard_does_not_stop_an_added_word(patterns, key, value):
    """As it does not stop `password`: each is read as its `PASSWORD` twin
    is, a Kubernetes ref or a path included."""

    def read(k):
        text = f"{k}: {value} not found"
        return [
            (text[s.start : s.end], s.entity_type)
            for s in find_redaction_spans(text, patterns)
        ]

    assert read(key) == read(key + "WORD") == [(value, "PASSWORD")]


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_without_the_added_reading_every_span_is_mains(patterns, monkeypatch):
    """Every reading before the last join scans main's patterns only: with
    the added words found nowhere, each text reads as main's patterns read
    it, span for span and type for type."""
    mains = tuple(p for p in patterns if p not in _added(patterns))
    texts = [
        _escaped(t, d) for t in (_EVENT, "DB_PASS=hunter2 password: x") for d in (0, 1)
    ]
    texts += [  # each reaches a swallowed view: raw, and at a decoded level
        "pwd2:\n  10.0.0.5none/--SMTP_PASS-: '<a>",
        '{"log": "a b_10.0.0.5PASSCODE:mysql -u root -phunter2\\", \\""}',
    ]
    full = [find_redaction_spans(t, patterns) for t in texts]
    monkeypatch.setattr(secret_patterns, "_ADDED_WORDS", (re.compile("(?!)"),))
    assert [find_redaction_spans(t, patterns) for t in texts] == [
        find_redaction_spans(t, mains) for t in texts
    ]
    assert [find_redaction_spans(t, patterns) for t in texts] != full


@pytest.mark.parametrize(
    "text,read",
    [
        ("DB_PASS_=abc", True),  # a trailing separator still ends the key
        ("DB_PASS-=abc", True),
        ("--DB_PASS value", False),  # named limit: a flag of the word
        ("db_pass=abc", False),  # named limit: lower-case pass forms
        ("DB_PW=abc", False),  # named limit: pw
        ("DB_PSWD=abc", False),  # named limit: pswd
    ],
)
def test_the_named_limits_are_as_stated(text, read):
    assert bool(find_redaction_spans(text, SECRET_PATTERNS)) is read


def test_a_word_the_table_adds_decides_only_a_key_no_other_word_reads(monkeypatch):
    """Over main's words, each with an added word after it, the dict keys
    give the placeholder they give without the added rules, wherever that is
    one: the family only adds, type included."""
    words = sorted({key for key, _, _, _, placeholder in CENSUS if placeholder})
    keys = [w + end for w in words for end in ("_PASS", "_PASS_", "_passcode")]
    values = [S, "/home/app"]
    now = {
        (k, v): DataSanitizer._sensitive_key_redaction(k, v)
        for k in keys
        for v in values
    }
    monkeypatch.setattr(DataSanitizer, "_ADDED_KEY_RULES", ())
    without = {
        (k, v): DataSanitizer._sensitive_key_redaction(k, v)
        for k in keys
        for v in values
    }
    assert {kv: p for kv, p in now.items() if without[kv]} == {
        kv: p for kv, p in without.items() if p
    }
    assert any(p and not without[kv] for kv, p in now.items())


@pytest.mark.parametrize("key", ["DB_PASS ", "DB_PASS:"])
def test_a_dict_key_with_a_blank_or_colon_after_the_word_is_the_named_limit(key):
    assert DataSanitizer._sensitive_key_redaction(key, S) is None
