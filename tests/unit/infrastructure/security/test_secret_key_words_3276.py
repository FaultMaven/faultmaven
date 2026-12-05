"""#3276: a secret key word is stated once (``SECRET_KEY_WORDS``), and the
text families, the config extractor's key rule and the sanitizer's dict keys
are derived from it. Census v2 pins each key, with its own value, through the
three readers: the text grammar (both sets, six formats), the extractor and
the dict keys. The listed over-reads and the named limits are rows too."""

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
CENSUS = [
    *_rows(S, "TE", PW, "RABBITMQ_DEFAULT_PASS RABBITMQ_PASS SMTP_PASS DB_PASS MAIL_PASS "
           "EMAIL_HOST_PASS PASSCODE DB_PSWD bind_pw DB_PW ldap.pw password db_password "
           "passphrase pwd"),
    *_rows(S, "TE", KEY, "DB_CREDENTIALS ldap.bind.credentials java.naming.security.credentials "
           "private_key PRIVATE_KEY PrivateKey encryption_key ENCRYPTION_KEY signing_key "
           "access_key ACCESS_KEY shared_access_key api_key apiKey"),
    # The closed `*_key` list text reads; the extractor reads none of it.
    *_rows(S, "T", KEY, "master_key MASTER_KEY license_key NEW_RELIC_LICENSE_KEY APP_KEY "
           "DD_APP_KEY AUTH_KEY AccountKey account_key SHARED_KEY CONSUMER_KEY HMAC_KEY "
           "JWT_KEY SESSION_KEY DEPLOY_KEY PresharedKey"),
    ("TS_AUTHKEY", S, True, False, None),
    ("client_secret", S, True, True, SEC), ("auth_token", S, True, True, TOK),
    # Named limits in text: the extractor and the dict keys read them.
    *_rows(S, "E", PW, "auth_pass smtp.pass mail.smtp.pass pass pw PW _auth"),
    *_rows(S, "E", KEY, "credentials CREDENTIALS credential psk"),
    *_rows(S, "", None, "userpass bindpw"),
    # Negatives. The extractor and the dict keys are fail-safe by policy: the
    # dict reads every key holding the token `key` (#654), and the extractor a
    # bare `credentials` whatever its value.
    ("first_pass", "done", False, True, PW), ("nginx_proxy_pass", "http://backend:8080", False, True, PW),
    ("test_pass_rate", "0.98", False, True, PW), ("TEST_PASS", "12", False, False, PW),
    ("ssl_pass_through", "enabled", False, False, PW), ("tests_pass", "all", False, True, PW),
    ("health_check.pass", "ok", False, True, PW), ("result.pass", "14", False, False, PW),
    ("two-pass", "enabled", False, False, PW), ("smoke-pass", "2026-12-01", False, True, PW),
    ("BYPASS", "true", False, False, None), ("PASSED", "3", False, False, None),
    ("max_pw", "12", False, False, PW),
    ("credentials", "include", False, True, KEY), ("credentials", "same-origin", False, True, KEY),
    ("credentials", "none", False, False, KEY), ("credential_source", "Ec2InstanceMetadata", False, True, KEY),
    ("credentialsId", "github-token", False, False, None),
    ("GOOGLE_APPLICATION_CREDENTIALS", "/var/secrets/key.json", False, False, None),
    ("credentials", "/var/secrets/key.json", False, False, None),
    ("DB_CREDENTIALS", "/run/secrets/db", False, False, None),
    *_rows(S, "", None, "credentials_ref credentials_name credentialsRef"),
    ("encryption_key_id", "arn:aws:kms:us-east-1:111122223333:key/1234", False, False, KEY),
    ("kms_master_key_id", "alias/aws/s3", False, False, KEY), ("signing_key_id", "2f1a", False, False, KEY),
    ("private_key_id", "2f1a", False, False, KEY), ("webapp_key_id", "12", False, False, KEY),
    ("private_key", "/etc/gateway/tls/client/tls.key", False, False, KEY),
    ("private_key_path", "/etc/ssl/k.pem", False, False, KEY), ("private_key_file", "key.pem", False, False, KEY),
    ("PWD", "/home/app", False, False, PW), ("token_type", "jwt", False, False, TOK),
    ("happ_key", "1", False, False, KEY), ("mapped_key", "foo", False, False, KEY),
    ("snapshot_key", "s3/path", False, False, KEY),
    *_rows("user_42", "", KEY, "primary_key partition_key routing_key cache_key public_key "
           "sort_key idempotency_key"),
    # Listed over-reads in text.
    ("PROXY_PASS", "http://backend:8080", True, True, PW), ("TESTS_PASS", "all", True, True, PW),
    ("CHECK_PASS", "ok", True, True, PW), ("DB_PASS_FILE", "/run/secrets/db", True, True, PW),
    ("kernel.pw", "3", True, False, PW), ("aws_credentials", "default", True, True, KEY),
    ("app_key", "user_42", True, False, KEY), ("session_key", "user:42", True, False, KEY),
    ("auth_key", "none", True, False, KEY), ("access-key", "none", True, False, KEY),
    ("private_key", "server.key", True, True, KEY), ("ssl_private_key", "tls.key", True, True, KEY),
    ("encryption_key", "alias/my-kms-key", True, True, KEY),
    ("master_key", "mymaster", True, False, KEY), ("signing_key", "RS256", True, False, KEY),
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


#: A PEM value keeps main's PRIVATE_KEY span and type in each form (the
#: block takes no value guard: the tie goes to the PEM shape).
_PEM_BODY = "-----BEGIN PRIVATE KEY-----{n}MIIEvQIBADANBg{n}-----END PRIVATE KEY-----"


@pytest.mark.parametrize(
    "text,body",
    [
        ('"private_key": "' + _PEM_BODY.format(n="\\n") + '\\n",', _PEM_BODY.format(n="\\n")),
        ('private_key: "' + _PEM_BODY.format(n="\n") + '\n"', _PEM_BODY.format(n="\n")),
        ("privateKey: |\n  " + _PEM_BODY.format(n="\n  "), _PEM_BODY.format(n="\n  ")),
    ],
)  # fmt: skip
def test_a_pem_value_keeps_the_pem_span_and_type(text, body):
    for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS):
        spans = find_redaction_spans(text, patterns)
        assert [(s.entity_type, text[s.start : s.end]) for s in spans] == [
            ("PRIVATE_KEY", body)
        ]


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
