"""#3276: a secret key word is stated once (``SECRET_KEY_WORDS``), and the
text families, the config extractor's key rule and the sanitizer's dict keys
are derived from it. Census v2 pins each key, with its own value, through the
three readers: the text grammar (both sets, six formats), the extractor and
the dict keys."""

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    key_rule,
    key_tokens,
    key_words,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)

S = "Xy7pQ2mR9vLk4W"
PW, KEY, SEC, TOK = (
    "[PASSWORD_REDACTED]", "[KEY_REDACTED]", "[SECRET_REDACTED]", "[TOKEN_REDACTED]"
)  # fmt: skip
FORMATS = ("{k}={v}", "{k}: {v}", "      {k}: {v}", '{{"{k}": "{v}"}}', "{k} = {v}",
           '{k} = "{v}"')  # fmt: skip


def _rows(value, reads, placeholder, keys):
    """``keys`` with ``value``: read in text (``T``) and by the extractor
    (``E``) as ``reads`` says, and by the dict keys as ``placeholder``."""
    return [(k, value, "T" in reads, "E" in reads, placeholder) for k in keys.split()]


#: (key, value, text reads it, the extractor reads it, the dict placeholder).
#: Text does not yet read `*_PASS`, `pw`, `passcode`, `pswd`, `credentials` or
#: the `*_key` words (#3276 open); the extractor and the dict keys are
#: fail-safe by policy: the dict reads every key holding the token `key`
#: (#654), and the extractor a bare `credentials` whatever its value.
CENSUS = [
    *_rows(S, "TE", PW, "password db_password passphrase pwd"),
    *_rows(S, "TE", KEY, "api_key apiKey"),
    ("client_secret", S, True, True, SEC), ("auth_token", S, True, True, TOK),
    *_rows(S, "E", KEY, "credentials CREDENTIALS DB_CREDENTIALS ldap.bind.credentials "
           "java.naming.security.credentials credential private_key PRIVATE_KEY PrivateKey "
           "encryption_key ENCRYPTION_KEY signing_key access_key ACCESS_KEY shared_access_key"),
    *_rows(S, "", KEY, "master_key MASTER_KEY license_key NEW_RELIC_LICENSE_KEY APP_KEY "
           "DD_APP_KEY AUTH_KEY AccountKey account_key SHARED_KEY CONSUMER_KEY HMAC_KEY "
           "JWT_KEY SESSION_KEY DEPLOY_KEY PresharedKey"),
    *_rows(S, "", None, "RABBITMQ_DEFAULT_PASS RABBITMQ_PASS SMTP_PASS DB_PASS MAIL_PASS "
           "EMAIL_HOST_PASS auth_pass smtp.pass mail.smtp.pass pass PASSCODE userpass DB_PSWD "
           "bind_pw DB_PW ldap.pw pw PW bindpw TS_AUTHKEY psk _auth"),
    # Negatives.
    ("first_pass", "done", False, False, None), ("nginx_proxy_pass", "http://backend:8080", False, False, None),
    ("PROXY_PASS", "http://backend:8080", False, False, None), ("test_pass_rate", "0.98", False, False, None),
    ("TEST_PASS", "12", False, False, None), ("max_pw", "12", False, False, None),
    ("ssl_pass_through", "enabled", False, False, None), ("two-pass", "enabled", False, False, None),
    ("tests_pass", "all", False, False, None), ("health_check.pass", "ok", False, False, None),
    ("result.pass", "14", False, False, None), ("smoke-pass", "2026-12-01", False, False, None),
    ("BYPASS", "true", False, False, None), ("PASSED", "3", False, False, None),
    ("kernel.pw", "3", False, False, None),
    ("credentials", "include", False, True, KEY), ("credentials", "same-origin", False, True, KEY),
    ("credentials", "none", False, False, KEY), ("credential_source", "Ec2InstanceMetadata", False, True, KEY),
    ("private_key", "server.key", False, True, KEY), ("PWD", "/home/app", False, False, PW),
    ("token_type", "jwt", False, False, TOK),
    *_rows("user_42", "", KEY, "primary_key partition_key routing_key cache_key public_key "
           "sort_key idempotency_key"),
    # A `*_key` word's and `credentials`'s descriptive list and path guard
    # hold in every reader; the dict keys still read `*_key` by the token.
    ("credentialsId", "github-token", False, False, None),
    *_rows(S, "", None, "credentials_ref credentials_name credentials_arn credentialsRef"),
    ("GOOGLE_APPLICATION_CREDENTIALS", "/var/secrets/key.json", False, False, None),
    ("credentials", "/var/secrets/key.json", False, False, None),
    ("DB_CREDENTIALS", "/run/secrets/db", False, False, None),
    ("encryption_key_id", "arn:aws:kms:us-east-1:111122223333:key/1234", False, False, KEY),
    ("kms_master_key_id", "alias/aws/s3", False, False, KEY), ("signing_key_id", "2f1a", False, False, KEY),
    ("private_key_id", "2f1a", False, False, KEY), ("access_key_id", "AKIA-not-a-secret", False, False, KEY),
    ("private_key", "/etc/gateway/tls/client/tls.key", False, False, KEY),
    ("private_key_path", "/etc/ssl/k.pem", False, False, KEY), ("private_key_file", "key.pem", False, False, KEY),
]  # fmt: skip


def _text(key, value, sets) -> bool:
    """Whether text reads the value in every format (True) or touches it in
    none (False); anything between fails."""
    read = []
    for form in FORMATS:
        text = form.format(k=key, v=value)
        at = text.index(value, len(key))
        spans = [find_redaction_spans(text, patterns) for patterns in sets]
        covers = [
            any(s.start <= at and s.end >= at + len(value) for s in p) for p in spans
        ]
        touches = any(
            s.end > at and s.start < at + len(value) for p in spans for s in p
        )
        assert all(covers) or not touches, (key, value, form)
        read.append(all(covers))
    assert len(set(read)) == 1, (key, value, read)
    return read[0]


def _reading(key, value, sets=(SECRET_PATTERNS, SANITIZER_PATTERNS)) -> tuple:
    return (
        _text(key, value, sets),
        StructuredConfigExtractor()._is_secret_key(key, value),
        DataSanitizer._sensitive_key_redaction(key, value),
    )


@pytest.mark.parametrize("key,value,text,extractor,placeholder", CENSUS)
def test_each_reader_reads_a_key_word_as_the_table_states(
    key, value, text, extractor, placeholder
):
    assert _reading(key, value) == (text, extractor, placeholder)


@pytest.mark.parametrize("index", range(len(secret_patterns.SECRET_KEY_WORDS)))
def test_every_table_row_is_needed_by_a_census_row(index, monkeypatch):
    """Drop a row of the table, rebuild the three readers from what is left
    as the modules build them, and a census row reads otherwise."""
    table = secret_patterns.SECRET_KEY_WORDS
    full = secret_patterns.text_families()
    monkeypatch.setattr(
        secret_patterns, "SECRET_KEY_WORDS", table[:index] + table[index + 1 :]
    )
    cut = secret_patterns.text_families()
    swap: dict = {}
    for family, (keywords, triggers) in full.items():
        old = secret_patterns._keyed(
            family.entity_type, keywords, triggers, family.guard, family.descriptive
        )
        new = (None,) * len(old)
        if family in cut:
            new = secret_patterns._keyed(
                family.entity_type, *cut[family], family.guard, family.descriptive
            )
        swap.update(zip(old, new))
    sets = [
        tuple(q for q in (swap.get(p, p) for p in patterns) if q is not None)
        for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS)
    ]
    extractor, sanitizer = StructuredConfigExtractor, DataSanitizer
    places = sanitizer._PLACEHOLDERS
    monkeypatch.setattr(extractor, "_SECRET_KEY_RE", key_rule(key_words()))
    monkeypatch.setattr(
        extractor, "_PATH_GUARDED_KEY_RE", key_rule(key_words(path=True))
    )
    monkeypatch.setattr(
        sanitizer,
        "_SENSITIVE_KEY_CATEGORIES",
        tuple((p, key_tokens(p)) for p in places),
    )
    monkeypatch.setattr(
        sanitizer, "_SUFFIXED_KEY_RULES", tuple(key_rule(key_words(p)) for p in places)
    )
    monkeypatch.setattr(
        sanitizer,
        "_PATH_GUARDED_RULES",
        tuple(key_rule(key_words(p, path=True)) for p in places),
    )
    changed = []
    for key, value, *expected in CENSUS:
        try:
            if list(_reading(key, value, sets)) != expected:
                changed.append(key)
        except AssertionError:  # text reads a value in some formats only
            changed.append(key)
    assert changed, table[index]
