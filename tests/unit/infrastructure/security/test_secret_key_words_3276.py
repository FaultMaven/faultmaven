"""#3276: every secret key word some reader reads is stated once
(``SECRET_KEY_WORDS``), with main's policy for it in each reader: the text
grammar, the config extractor's key rule and the sanitizer's dict keys.
Census v2 pins each key, with its own value, through the three readers at
main's reading, and every cell of the table is needed by a census row."""

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    ANY,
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
    *_rows(S, None, False, None, "RABBITMQ_DEFAULT_PASS RABBITMQ_PASS SMTP_PASS DB_PASS "
           "MAIL_PASS EMAIL_HOST_PASS auth_pass smtp.pass mail.smtp.pass pass PASSCODE "
           "userpass DB_PSWD bind_pw DB_PW ldap.pw pw PW bindpw TS_AUTHKEY psk _auth "
           "credentials_file monkey"),
    *_rows("done", None, False, None, "first_pass"),
    *_rows("http://backend:8080", None, False, None, "nginx_proxy_pass PROXY_PASS"),
    *_rows("0.98", None, False, None, "test_pass_rate"),
    *_rows("12", None, False, None, "TEST_PASS max_pw"),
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
    and text do not read has no word and no descriptive list."""
    return all(
        (w.word is None)
        == (w.descriptive is None)
        == (w.text is None and w.extractor is None and w.rule is None)
        for w in table
    )


def test_a_column_a_reader_does_not_read_holds_no_value():
    assert _holds_no_value_where_unread(secret_patterns.SECRET_KEY_WORDS)


def _flip(guard):
    return {None: ANY, ANY: NOT_A_PATH, NOT_A_PATH: ANY}[guard]


def _mutations():
    """Each cell of each row changed, one at a time: (id, row, field, value)."""
    for i, w in enumerate(secret_patterns.SECRET_KEY_WORDS):
        words = (w.descriptive or "").split("|")
        cells = {
            "word": [w.word + "x" if w.word else "key"],
            "descriptive": [
                "id" if w.descriptive in (None, "(?!)") else "|".join(words[1:]) or "(?!)"
            ],
            "text": (
                [TextFamily("SECRET", ("",), "")]
                if w.text is None
                else [
                    None,
                    w.text._replace(entity_type="BOGUS"),
                    w.text._replace(triggers=("zzz",)),
                    w.text._replace(guard="" if w.text.guard else secret_patterns._NOT_A_PATH),
                ]
            ),
            "extractor": [_flip(w.extractor)] + ([None] if w.extractor else []),
            "placeholder": [PLACEHOLDERS[(PLACEHOLDERS.index(w.placeholder) + 1) % 4]],
            "rule": [_flip(w.rule)] + ([None] if w.rule is not None else []),
            "tokens": [w.tokens + ("monkey",)]
            + [tuple(t for t in w.tokens if t != drop) for drop in w.tokens],
        }  # fmt: skip
        for field, values in cells.items():
            for n, value in enumerate(values):
                yield pytest.param(i, field, value, id=f"{i}-{field}-{n}")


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
    rebuild in place, a dropped family removed and a new one appended."""

    def keyed(entry):
        (family, descriptive), words = entry
        return secret_patterns._keyed(
            family.entity_type, "|".join(words), family.triggers, family.guard,
            descriptive,
        )  # fmt: skip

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
