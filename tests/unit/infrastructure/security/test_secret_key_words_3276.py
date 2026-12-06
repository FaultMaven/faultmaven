"""#3276: every word of the keyed text families, the config extractor's key
rule and the sanitizer's dict keys is stated once (``SECRET_KEY_WORDS``),
with main's policy for it in each reader. Census v2 pins each key, with its
own value, through the three readers at main's reading, and every one-cell
change the test generates is caught by a census row or the table's rule."""

import hashlib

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
           "bind_pw DB_PW ldap.pw pw PW bindpw psk _auth credentials_file monkey DB_PASS_FILE "
           "X_PASS_RATE DB_PASS_OLD DB_PASS2 passcode_old passcode2 authkey accountkey"),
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
           "java.naming.security.credentials credential signingkey_id access_key_id "
           "private_key_id"),
    *_rows("include", None, True, _KEY, "credentials"),
    *_rows("same-origin", None, True, _KEY, "credentials"),
    *_rows("github-token", None, True, _KEY, "credentialsId"),
    *_rows("Ec2InstanceMetadata", None, True, _KEY, "credential_source"),
    *_rows("/var/secrets/key.json", None, True, _KEY, "GOOGLE_APPLICATION_CREDENTIALS"),
    *_rows("none", None, False, _KEY, "credentials"),
    *_rows(S, None, False, _KEY, "AccountKey private_key_ref apikey.x accesskey.x "
           "privatekey.x key.x master_key_ref license_key_name deploy_key_arn "
           "session_key_path jwt_key_file hmac_key_id app_key"),
    *_rows("arn:aws:kms:us-east-1:111122223333:key/1234", None, True, _KEY, "encryption_key_id"),
    *_rows("alias/aws/s3", None, False, _KEY, "kms_master_key_id"),
    *_rows("2f1a", None, True, _KEY, "signing_key_id"),
    *_rows("/etc/gateway/tls/client/tls.key", None, True, _KEY, "private_key"),
    *_rows("server.key", "SECRET", True, _KEY, "private_key"),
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
    *_rows(S, "SECRET", True, _SEC, "secretkey"), *_rows(S, "SECRET", True, _KEY, "private-key"),
    *_rows(S, None, False, _PW, "password_mode pwd_mode"),
    *_rows(S, None, False, _SEC, "secret_ref secret_accessor secret_name secret_arn"),
    *_rows(S, None, False, _TOK, "token_policies token_type token_file token_id token_count "
           "token_limit token_budget"),
    *_rows(S, None, False, None, "credentials_path"),
    *_rows(S, None, False, _KEY, "private_key_name private_key_arn private_key_file"),
    *_rows("monitoring/grafana-admin", "API_KEY", True, _KEY, "api_key"),
    *_rows("monitoring/grafana-admin", "PASSWORD", True, _PW, "password"),
    *_rows("5123", "SECRET", False, _SEC, "secret-key secret_key secretkey"),
    # The words the table adds (#3276): `*_PASS` and `passcode` where the key
    # ends at the word, and the `*_key` words in text, each reader alike.
    *_rows(S, "PASSWORD", True, _PW, "RABBITMQ_DEFAULT_PASS RABBITMQ_PASS SMTP_PASS DB_PASS "
           "MAIL_PASS EMAIL_HOST_PASS PASSCODE DB_PASS_ user_passcode"),
    *_rows("http://backend:8080", "PASSWORD", True, _PW, "PROXY_PASS"),
    *_rows("12", None, False, _PW, "TEST_PASS"),
    *_rows(S, "SECRET", True, _KEY, "private_key PRIVATE_KEY PrivateKey encryption_key "
           "ENCRYPTION_KEY encryption-key signing_key access_key ACCESS_KEY shared_access_key "
           "shared-access-key master_key MASTER_KEY masterkey license_key "
           "NEW_RELIC_LICENSE_KEY APP_KEY APPKEY DD_APP_KEY AUTH_KEY AUTHKEY TS_AUTHKEY "
           "account_key account-key SHARED_KEY sharedkey CONSUMER_KEY consumer-key HMAC_KEY "
           "JWT_KEY SESSION_KEY DEPLOY_KEY PresharedKey preshared_key"),
    *_rows("RS256", "SECRET", False, _KEY, "signing_key"),
    *_rows("/S3cr3tP4ss", "PASSWORD", True, _PW, "DB_PASS"),
    *_rows("<a>b", "SECRET", True, _KEY, "license_key private_key"),
    *_rows("-----BEGIN", None, True, _KEY, "license_key private_key"),
    *_rows("[REDACTED],", None, True, _KEY, "license_key private_key"),
    *_rows("alias/my-kms-key", None, True, _KEY, "encryption_key license_key"),
    *_rows("/etc/x/lic.key", None, False, _KEY, "license_key"),
    *_rows("/etc/x/lic.key", None, False, None, "masterkey"),
    *_rows(S, None, False, _KEY, "private_key_path"),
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
    none), an added family's guard each dropped, its own descriptive list
    narrowed and its reach one short (on its first row), each token dropped and one added.
    """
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
        text = [TextFamily("SECRET", ("",), ())]
        if w.text:
            guards = (
                [tuple(g for g in w.text.guard if g != drop) for drop in w.text.guard]
                if w.text.added
                else _others(w.text.guard, ((), (NOT_A_PATH,), (NOT_A_K8S_REF,)))
            )
            text = [None, w.text._replace(triggers=("zzz",))] + [
                *(
                    w.text._replace(entity_type=e)
                    for e in _others(w.text.entity_type, entity_types)
                ),
                *(w.text._replace(guard=g) for g in guards),
            ]
            if w.text.descriptive:
                text += [
                    w.text._replace(descriptive=_show(n))
                    for n in _narrowings(_parse(w.text.descriptive)[0])
                ]
            if w.text.reach and w.text not in {
                v.text for v in secret_patterns.SECRET_KEY_WORDS[:i]
            }:
                text.append(w.text._replace(reach=w.text.reach - 1))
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
            listed = w.descriptive if w.text.descriptive is None else w.text.descriptive
            first.setdefault((w.text, listed), i)
    return {
        first[family]: (family, words)
        for family, words in secret_patterns.text_families().items()
    }


def _rebuilt_sets(full: dict, cut: dict) -> list:
    """Both text sets with each family's six patterns swapped for its
    rebuild in place, a dropped family removed and a new one appended."""

    def keyed(entry):
        (family, descriptive), words = entry
        return secret_patterns._family(family, descriptive, words)

    swap: dict = {}
    for at, entry in full.items():
        old = keyed(entry)
        swap.update(zip(old, keyed(cut[at]) if at in cut else (None,) * len(old)))
    added = tuple(
        p for at, entry in cut.items() if at not in full for p in keyed(entry)
    )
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
        tuple(key_rule(key_words(ANY, p)) for p in PLACEHOLDERS),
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


# --- the families the table adds (#3276) --------------------------------------

#: Main's patterns (every one but the added families'), in order: entity type,
#: expression, flags, triggers and scope, hashed. Moves only with a change to a
#: pattern main reads, never with an added family.
MAINS_DIGEST = "c23fd16113699657b6e2876bb0eb5087b795d66d099a3bf8fd08dd455d2b6a07"


def _added() -> int:
    """How many patterns the added families emit, last in the set."""
    return sum(
        len(secret_patterns._family(family, listed, words))
        for (family, listed), words in secret_patterns.text_families().items()
        if family.added
    )


def _mains(patterns) -> tuple:
    return tuple(patterns[: len(SECRET_PATTERNS) - _added()]) + tuple(
        patterns[len(SECRET_PATTERNS) :]
    )


def test_every_pattern_main_reads_is_byte_identical_to_mains():
    """The added families only add second-phase patterns, after main's, and
    each of main's is as main wrote it."""
    added = SECRET_PATTERNS[len(SECRET_PATTERNS) - _added() :]
    assert added and all(p.second_phase for p in added)
    rows = [
        (p.entity_type, p.regex.pattern, p.regex.flags, p.triggers, p.scope)
        for p in _mains(SECRET_PATTERNS)
    ]
    assert hashlib.sha256(repr(rows).encode()).hexdigest() == MAINS_DIGEST


_AWS = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
#: `AWS_SECRET_ACCESS_KEY` as #3174's, #3229's and #1980's tests write it.
_AWS_TEXTS = [
    form.format(k=key, v=value)
    for key in ("AWS_SECRET_ACCESS_KEY", "aws_secret_access_key")
    for form in FORMATS + ("--{k} {v}", "export {k}={v}", '{{"log": "{k}=\\"{v}\\""}}')
    for value in (_AWS, S, "/etc/aws/key", "<a>b")
] + [
    'AWS_SECRET_ACCESS_KEY=\\"-abcdef)xoxb-1234-5678-abcdef -----BEGIN PRIVATE KEY\\"',
    'AWS_SECRET_ACCESS_KEY\\":defghijklmnopqrstuvwxyz012345/-----BEGIN PRIVATE KEY-----',
    "AWS_SECRET_ACCESS_KEY=a1b2c3d4e5f6g7h8i9j0,k1l2m3n4o5p6q7r8s9t0,token: hunter2 ok",
    '-+AWS_SECRET_ACCESS_KEY=\\": \\"1\\txoxb-:hunter2',
    "export AWS_SECRET_ACCESS_KEY=fakeSecretAccessKeyEXAMPLE0000000000031",
]  # fmt: skip


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_aws_secret_access_key_keeps_mains_span_and_type(patterns):
    """`access_key` inside it is an added word; main's spans and types stand."""
    mains = _mains(patterns)
    assert [
        t for t in _AWS_TEXTS
        if find_redaction_spans(t, patterns) != find_redaction_spans(t, mains)
    ] == []  # fmt: skip


#: A value main's masked round reads after a PEM header, once the header is
#: a stand-in: the added key whose run holds the header reads the stand-in
#: too, so the value stays covered (the extended fuzz's loss, #3276 ruling).
_MASKED_TAILS = [
    "LICENSEKEY: '10.0.0.5${VAR}password2:-----BEGIN PRIVATE KEY-----hunter2",
    "LICENSEKEY: '10.0.0.5${VAR}password2:-----BEGIN PRIVATE KEY-----/DB_PASS=\"<PASSWORD_1>",
    "LICENSEKEY: 'xpassword2:-----BEGIN PRIVATE KEY-----\"hunter2",
    "LICENSEKEY: 'xpassword2:-----BEGIN PRIVATE KEY-----;hunter2",
]
#: A private key as JSON writes it, escaped: the private key's own span and type.
_PEM_JSON = [
    '"private_key": "-----BEGIN PRIVATE KEY-----\\nMIIEvQ\\n-----END PRIVATE KEY-----\\n",',
    'private_key: "-----BEGIN PRIVATE KEY-----\\nMIIEvQ\\n-----END PRIVATE KEY-----\\n"',
]  # fmt: skip


def _covered(text, patterns) -> set:
    return {
        i for s in find_redaction_spans(text, patterns) for i in range(s.start, s.end)
    }


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_a_value_after_a_masked_pem_header_stays_covered(patterns):
    """The added key reads a stand-in followed by a value, as main's
    families do, and a PEM header or a whole placeholder not: what main
    covers stays covered, and a JSON private key keeps main's span and
    type."""
    mains = _mains(patterns)
    assert [
        t for t in _MASKED_TAILS if not _covered(t, mains) <= _covered(t, patterns)
    ] == []
    assert all(
        _covered(t, patterns) >= {t.rindex("hunter2")} for t in _MASKED_TAILS[::2]
    )
    for text in _PEM_JSON:
        assert find_redaction_spans(text, patterns) == find_redaction_spans(text, mains)
        assert {s.entity_type for s in find_redaction_spans(text, patterns)} == {
            "PRIVATE_KEY"
        }
    assert [
        (s.start, s.entity_type)
        for s in find_redaction_spans("private_key=<a>b", patterns)
    ] == [(12, "SECRET")]
    assert find_redaction_spans("private_key=<a>", patterns) == []
    assert find_redaction_spans('private_key="<a>",', patterns) == []


#: The added key family built word-start (``_keys``): a trigger per word.
_WORD_STARTS = ("private", "encryption", "signing", "access", "master", "license",
                "consumer", "hmac", "jwt", "session", "deploy", "shared", "account",
                "app", "auth")  # fmt: skip


def _word_start(patterns) -> tuple:
    (family, listed), words = next(
        (f, w) for f, w in secret_patterns.text_families().items() if f[0].reach
    )
    anchored = secret_patterns._family(family, listed, words)
    built = secret_patterns._family(
        family._replace(triggers=_WORD_STARTS, reach=0), listed, words
    )
    swap = dict(zip(anchored, built, strict=True))
    assert set(swap) <= set(patterns)
    return tuple(swap.get(p, p) for p in patterns)


_FLAG_FORMS = ("--{k} {v}", "me@example.com--{k} {v}", "x-{k} {v}", "-{k} {v}",
               "[email]--{k} {v}", "run --{k} {v} --{k}={v}")  # fmt: skip


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_the_key_anchored_family_reads_what_its_word_start_build_reads(patterns):
    """Anchored on `key` (``reach``), the family reads every census key, in
    every census format and glued after a flag's `--`, as the same words
    built with a trigger at each word's start read it: span and type."""
    built = _word_start(patterns)
    keys = {row[0] for row in CENSUS} | {
        k.replace("_", sep) for k in ("x_" + w + "_key" for w in _WORD_STARTS)
        for sep in "_-"
    }  # fmt: skip
    differ = [
        text
        for key in sorted(keys)
        for value in (S, "/etc/x.key", "<a>b", "RS256")
        for form in FORMATS + _FLAG_FORMS
        for text in [form.format(k=key, v=value)]
        if find_redaction_spans(text, patterns) != find_redaction_spans(text, built)
    ]
    assert differ == []
