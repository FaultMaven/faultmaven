"""#3174 — the provider token shapes the shared grammar lacked.

A token of each added kind (Stripe, SendGrid, Square, Azure connection-string
keys, a Discord webhook's token) is one ``API_KEY`` span bare, under a key, in
a JSON string and in a URL, on every grammar path: the sanitizer, KB
preparation, the config extractor and the runbook scan. The near-misses the
design critique listed (``msg.payload``, ``risk_live_…``, a base64 blob
starting ``EAAA``, ``AccountKey=<your-key>``, a webhook URL with no token) stay
in clear, and each shape costs linear time.

Every token is assembled (``+``/``join``), as ``_SLACK_USER`` is in
``test_secret_patterns_1980.py``, so no literal is secret-shaped to the
pre-commit scanners.
"""

from __future__ import annotations

import json

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from faultmaven.modules.preprocessing.extractors import config_extractor
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.security]

_BODY = "aB3dEfGh1JkLmn0PqRsTuvWx"  # 24 alphanumerics
_B64 = "Ab3+dEf/Gh1JkLmn0PqRsTuvWxYz" * 4
STRIPE_SECRET = "sk_" + "live_" + _BODY
STRIPE_RESTRICTED = "rk_" + "test_" + _BODY
STRIPE_WEBHOOK = "whsec_" + _BODY
SVIX_WEBHOOK = "whsec_" + "Ab3+dEf/Gh1JkLmn0PqRsTuv" + "=="  # base64
SENDGRID = ".".join(
    ("SG", "aB3dEfGh1JkLmn0PqRsTuv", ("Zq7Wm2Kx9Lp4Rt6Yv3Bn_-" * 2)[:43])
)
SQUARE_TOKEN = "sq0" + "atp-" + _BODY
SQUARE_SECRET = "sq0" + "csp-" + "30a-4C_tVOnTh14Piza2BfTPBXyLafLPWSzY1qAjeBfM"
AZURE_ACCOUNT_KEY = _B64[:86] + "=="
AZURE_SAS_KEY = _B64[:43] + "="
DISCORD_TOKEN = "Zq7Wm2Kx9Lp4Rt6Yv3Bn_-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefgh"
DISCORD_HOOK = "https://discord.com/api/webhooks/123456789012345678/" + DISCORD_TOKEN
DISCORD_LEGACY = DISCORD_HOOK.replace("discord.com", "discordapp.com")
AZURE_STORAGE = (
    "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey="
    + AZURE_ACCOUNT_KEY
    + ";EndpointSuffix=core.windows.net"
)
AZURE_BUS = (
    "Endpoint=sb://ns.servicebus.windows.net/;SharedAccessKeyName="
    "RootManageSharedAccessKey;SharedAccessKey=" + AZURE_SAS_KEY
)

#: (kind, the secret, the text it is written in bare).
KINDS = [
    ("stripe-secret", STRIPE_SECRET, STRIPE_SECRET),
    ("stripe-restricted", STRIPE_RESTRICTED, STRIPE_RESTRICTED),
    ("stripe-webhook", STRIPE_WEBHOOK, STRIPE_WEBHOOK),
    ("stripe-webhook-base64", SVIX_WEBHOOK, SVIX_WEBHOOK),
    ("sendgrid", SENDGRID, SENDGRID),
    ("square-token", SQUARE_TOKEN, SQUARE_TOKEN),
    ("square-secret", SQUARE_SECRET, SQUARE_SECRET),
    ("azure-account-key", AZURE_ACCOUNT_KEY, AZURE_STORAGE),
    ("azure-shared-access-key", AZURE_SAS_KEY, AZURE_BUS),
    ("discord-webhook", DISCORD_TOKEN, DISCORD_HOOK),
    ("discord-webhook-legacy-host", DISCORD_TOKEN, DISCORD_LEGACY),
]


def _spellings(written: str) -> list[str]:
    """The token bare in a log line, under a secret-named key and a neutral
    one, in a JSON string, JSON-escaped in a runtime log, and in a URL."""
    return [
        f"request failed with {written} at 10:02:11",
        f"API_KEY={written}",
        f"  vendor_setting: {written}",
        json.dumps({"config": written}),
        json.dumps({"log": f"connect with\n{written}\n"}),
        f"GET https://proxy.example.com/relay?target={written}&retry=1",
    ]


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize("kind,secret,written", KINDS, ids=[k[0] for k in KINDS])
def test_each_kind_is_one_api_key_span_in_every_spelling(
    kind, secret, written, patterns
):
    for text in _spellings(written):
        position = text.index(secret)
        holding = [
            s
            for s in find_redaction_spans(text, patterns)
            if s.start <= position and position + len(secret) <= s.end
        ]
        assert [s.entity_type for s in holding] == ["API_KEY"], (kind, text)


@pytest.mark.parametrize("kind,secret,written", KINDS, ids=[k[0] for k in KINDS])
def test_no_grammar_path_lets_a_kind_through(kind, secret, written):
    text = f"deploy failed: {written}"
    sanitizer = DataSanitizer()
    registry: dict = {}
    assert secret not in sanitizer.sanitize_text_with_registry(text, registry)
    assert "API_KEY" in registry
    assert secret not in sanitizer.apply_regex_redaction(text, {})
    document, report = redact_sensitive_content(text)
    assert secret not in document
    assert [entry["type"] for entry in report["redactions"]] == ["api_key"]
    for config in (f"VENDOR_SETTING={written}\n", json.dumps({"vendor": written})):
        result = StructuredConfigExtractor().extract(config)
        every_field = result.file_extract + (result.search_map or "")
        assert secret not in every_field + json.dumps(result.file_meta), kind
        assert result.file_meta["secrets_redacted"] >= 1
    errors, _warnings = find_security_hazards(f"# Runbook\n\nRun with {written}\n")
    assert any("an API key" in error for error in errors), (kind, errors)


#: Text that looks like a kind and holds none: a near-miss prefix, a
#: non-secret of the same structure, a placeholder, and the design critique's
#: list (#3174, amendment D).
NEGATIVES = [
    "pk_" + "live_" + _BODY,  # a publishable key is not a secret
    "risk_" + "live_" + _BODY,
    "sk_" + "test_123",  # a doc stub
    "endpoint = 'whsec_...'",
    "node.send(msg.payload.toString())",
    "dmesg.txt and msg.get('Body') and syslog.msg.SG.x",
    "release SG.1.2.3 shipped with SG.4.5",
    SENDGRID[:-1],  # 68 characters
    SENDGRID[:-4] + ".abc",  # three parts
    "client_id=sq0idp-uaPHILoPzWZk3tlJqlML0g",  # an application id
    "$client = 'sq0csp--xxxx';",
    "payload EAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==",
    "etag d41d8cd98f00b204e9800998ecf8427e-us-east-1",
    "AccountName=acct;AccountKey=<your-key>;EndpointSuffix=core.windows.net",
    "AccountName=acct;AccountKey=***;EndpointSuffix=core.windows.net",
    "AccountKey=" + AZURE_ACCOUNT_KEY[1:],  # 87 characters
    "SharedAccessKeyName=RootManageSharedAccessKey;",
    "POST https://discord.com/api/webhooks/123456789012345678",
    "POST https://discord.com/api/webhooks/{webhook.id}/{webhook.token}",
    "POST https://discord.com/api/webhooks/1234/TOKEN",
    "AC" + "0123456789abcdef0123456789abcdef",  # a Twilio account SID
    "SK" + "0123456789abcdef0123456789abcdef",  # a Twilio API key SID, declined
    "whsec_" + "test",  # a stub: under the 20-character minimum
    "path/whsec_/x",
]


@pytest.mark.parametrize("text", NEGATIVES)
def test_a_near_miss_is_not_a_kind(text):
    assert find_redaction_spans(text, SANITIZER_PATTERNS) == []


@pytest.mark.parametrize(
    "placeholder",
    [
        "sk_" + "test_" + "X" * 24,
        ".".join(("SG", "X" * 22, "X" * 43)),
        ".".join(("SG", "x" * 22, "y" * 43)),
        "AccountName=acct;AccountKey=" + "X" * 86 + "==;EndpointSuffix=x",
        "SharedAccessKeyName=root;SharedAccessKey=" + "X" * 43 + "=",
    ],
    ids=[
        "stripe",
        "sendgrid",
        "sendgrid-x-and-y",
        "azure-account-key",
        "azure-shared-access-key",
    ],
)
def test_a_runbook_placeholder_of_a_kind_is_a_warning(placeholder):
    """The runbook scan judges what follows a fixed prefix (``TOKEN_PREFIX_RE``):
    an X-filled key, SendGrid's two parts and base64 padding included, is a
    placeholder, not a credential."""
    errors, warnings = find_security_hazards(f"Set it to {placeholder}")
    assert errors == []
    assert any("an API key" in warning for warning in warnings)


def test_a_real_shaped_runbook_key_is_still_an_error():
    errors, _ = find_security_hazards(f"Set it to {SENDGRID}")
    assert any("an API key" in error for error in errors)


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize("joint", ["/", "+"])
def test_two_joined_webhook_secrets_are_both_read(joint, patterns):
    """A ``/`` or ``+`` that starts another ``whsec_`` ends the first body,
    so each secret is its own span and no match reads over the next one."""
    second = "whsec_" + "Zq7Wm2Kx9Lp4Rt6Yv3BnQ8"
    text = STRIPE_WEBHOOK + joint + second
    spans = find_redaction_spans(text, patterns)
    assert [text[s.start : s.end] for s in spans] == [STRIPE_WEBHOOK, second]


@pytest.mark.parametrize(
    "text", [f"rotate {SENDGRID}.", f"rotate {SENDGRID}...", f"saved {SENDGRID}.txt"]
)
def test_a_sendgrid_key_is_its_69_characters(text):
    """A sentence's `.` or `...` after a key ends it; so does a file
    extension: `SG.<key>.txt` reads the key and keeps `.txt`."""
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == [SENDGRID]


def test_the_swallowed_views_triggers_are_mains():
    """A vendor pattern is ``keyless``: its triggers start no key, so the
    swallowed view (#3229) cuts a value only where main's does."""
    assert secret_patterns._KEY_TRIGGERS == [
        "://", "akia", "api", "asia", "authorization", "bearer", "eyj", "gho_",
        "ghp_", "ghr_", "ghs_", "ghu_", "github_pat_", "glpat-", "k8s", "mariadb",
        "mysql", "pass", "pk-", "private key", "proxy-authorization", "pwd",
        "secret", "sk-", "token", "xapp-", "xox",
    ]  # fmt: skip


#: Each new trigger inside a swallowed value, with the end of the one span
#: main's grammar (``b953a1316``) reads in each of three spellings: a value
#: run over the next key, the same in a JSON log, and an empty value before
#: a quoted one. Captured by running that module, never typed.
_SWALLOWED = {
    "dmesg.": (50, 64, 31),
    "sk_live_": (52, 66, 33),
    "sk_test_": (52, 66, 33),
    "rk_live_": (52, 66, 33),
    "rk_test_": (52, 66, 33),
    "whsec_": (50, 64, 31),
    "sq0atp-": (51, 65, 32),
    "sq0csp-": (51, 65, 32),
    "accountkey": (54, 68, 35),
    "SharedAccessKey": (59, 73, 40),
    "discord.com/api": (47, 57, 32),  # main cuts at its own `api`
    "discordapp.com/api": (50, 60, 35),
}


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize("trigger", sorted(_SWALLOWED))
def test_a_new_trigger_in_a_swallowed_value_covers_what_main_did(trigger, patterns):
    texts = [
        f'db_password=abc,password="{trigger}S3cret pass phrase"',
        json.dumps({"log": f'db_password=abc,password="{trigger}S3cret pass phrase"'}),
        f'token=;token="{trigger}ABC def ghi"',
    ]
    for text, start, end in zip(texts, (12, 21, 6), _SWALLOWED[trigger]):
        covered = {
            i
            for s in find_redaction_spans(text, patterns)
            for i in range(s.start, s.end)
        }
        assert set(range(start, end)) <= covered, text


@pytest.mark.parametrize(
    "secret,text",
    [
        (AZURE_ACCOUNT_KEY, json.dumps({"storage": AZURE_STORAGE}).replace("/", "\\/")),
        (DISCORD_TOKEN, json.dumps({"hook": DISCORD_HOOK}).replace("/", "\\/")),
    ],
    ids=["azure", "discord"],
)
def test_a_json_escaped_slash_is_the_named_limit(secret, text):
    """A JSON writer that escapes ``/`` as ``\\/`` breaks the shape (an
    account key holds ``/``; a webhook URL is ``/``-joined), and the decoded
    reading decodes only a literal holding an escaped quote (#3212). Pinned
    as the limit it is: no pattern reads it."""
    escaped = secret.replace("/", "\\/")
    start = text.index(escaped)
    found = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert not any(s.start <= start and start + len(escaped) <= s.end for s in found)


def test_a_webhook_secret_is_read_up_to_a_json_escaped_slash():
    """``whsec_``'s body holds ``/``, so JSON's ``\\/`` ends it: the span stops
    at the ``\\`` and the tail after it stays in clear, a named limit."""
    tail = "Zq7Wm2Kx9Lp4Rt6Yv3BnQ8"
    text = json.dumps({"signing": STRIPE_WEBHOOK + "/" + tail}).replace("/", "\\/")
    escape = text.index("\\")
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert [(text[s.start : s.end], s.end) for s in spans] == [(STRIPE_WEBHOOK, escape)]
    assert text.index(tail) >= escape + 2


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize("body", [4, 19, 20])
def test_a_webhook_secret_is_read_before_an_escaped_slash_from_20_characters(
    body, patterns
):
    """Under 20 body characters before ``\\/`` nothing is read; at 20 the
    span ends at the backslash."""
    text = '{"s":"whsec_' + _BODY[:body] + '\\/EfGh1JkLmn0PqRsTuvWxYz"}'
    escape = text.index("\\")
    found = [(s.start, s.end) for s in find_redaction_spans(text, patterns)]
    assert found == ([] if body < 20 else [(text.index("whsec_"), escape)])


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
@pytest.mark.parametrize("links", [7, 8])
def test_a_crafted_webhook_chain_is_cut_at_the_round_cap(links, patterns):
    """19-character ``whsec_`` bodies glued by ``/`` are read one masked round
    a link (the ``whsec-round-chain`` growth row below): 7 links settle into
    8 spans, and 8 reach ``_MAX_MASKED_ROUNDS``, so the line is one span."""
    assert secret_patterns._MAX_MASKED_ROUNDS == 8
    text = ("whsec_" + "a" * 19 + "/") * links + "whsec_" + "a" * 20
    found = [(s.start, s.end) for s in find_redaction_spans(text, patterns)]
    if links == 7:
        assert found == [(26 * i, 26 * i + 26) for i in range(8)]
    else:
        assert found == [(0, len(text))]


@pytest.mark.parametrize("patterns", [SECRET_PATTERNS, SANITIZER_PATTERNS])
def test_a_keyless_patterns_triggers_start_no_key(patterns):
    """A ``keyless`` pattern's triggers start no key: a vendor token's
    (scope ``token``, read on raw text without a key) and a SQL statement
    word's (#3495, scope ``keyed``, read after its statement head). The
    swallowed view holds such a trigger only where a pattern that is not
    ``keyless`` declares it too."""
    keyless = [p for p in patterns if p.keyless]
    assert {p.scope for p in keyless} == {"token", "keyed"}
    keyed = {t for p in SANITIZER_PATTERNS if not p.keyless for t in p.triggers}
    for p in keyless:
        assert not (set(p.triggers) - keyed) & set(secret_patterns._KEY_TRIGGERS)
    assert not {"alter", "create", "grant", "set"} & set(secret_patterns._KEY_TRIGGERS)


def test_the_extractors_numeric_shortcut_stays_on():
    """No added trigger holds ``=`` or only number characters, and no added
    pattern has a hint, so the extractor's computed premise still holds."""
    assert config_extractor._NUMBERS_UNREAD


_HOSTILE = {
    "stripe-prefix-run": lambda n: "sk_live_" * n,
    "stripe-long-body": lambda n: "x sk_test_" + "a" * n,
    "stripe-webhook-run": lambda n: "whsec_whsec_" * n,
    "sendgrid-dot-run": lambda n: "SG." * n,
    "sendgrid-part-run": lambda n: "SG.a" * n,
    "sendgrid-long-part": lambda n: "SG." + "a" * n + ".b",
    "square-prefix-run": lambda n: "sq0atp-sq0csp-" * n,
    "azure-key-run": lambda n: "AccountKey=" * n,
    "azure-long-value": lambda n: "AccountKey=" + "A" * n,
    "azure-sas-run": lambda n: "SharedAccessKey=" + "SharedAccessKey=A" * n,
    "discord-id-run": lambda n: "discord.com/api/webhooks/" + "1" * n,
    "discord-hook-run": lambda n: "discord.com/api/webhooks/1/" * n,
    "whsec-base64-run": lambda n: "whsec_" + "a+/" * n + "===",
    "whsec-joined-run": lambda n: "whsec_" + "a" * 20 + "/whsec_" * n,
    # Each 19-character body is read only once the next is masked: a chain
    # of masked rounds, cut at the round cap.
    "whsec-round-chain": lambda n: ("whsec_" + "a" * 19 + "/") * n
    + "whsec_"
    + "a" * 20,
}
#: A shape that adds one character per unit: too cheap to decide below 4096.
_SMALL = dict.fromkeys(
    ("azure-long-value", "stripe-long-body", "sendgrid-long-part", "discord-id-run"),
    4096,
)


@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_a_kinds_hostile_shape_costs_linear_time(name):
    assert_linear_growth(
        lambda text: find_redaction_spans(text, SANITIZER_PATTERNS),
        _HOSTILE[name],
        small=_SMALL.get(name, 64),
        label=name,
        max_escalations=1,
    )
