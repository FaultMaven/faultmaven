"""The runbook gate on the secret finder (redactor stage D, C6).

The gate reads a body once with the finder the redactor uses, and judges what
it finds: a credential refuses the body, a placeholder, a reference or a
well-known example is a warning. The acceptance rows of the consumer ``C6``
hold the cases; here is each rule of the judgement, with its positive control,
and the verdict on the 91 shipped runbooks."""

from __future__ import annotations

import pathlib
import time
from types import SimpleNamespace

import pytest

from faultmaven.infrastructure.security.secrets import clock, engine
from faultmaven.infrastructure.security.secrets.shapes import SHAPES
from faultmaven.modules.knowledge.domain.services import runbook_validator as rv
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from faultmaven.utils.line_endings import normalize_line_endings
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]

PACK = pathlib.Path(__file__).resolve().parents[4] / "resources/knowledge/pack"
R24 = "aB3dE5gH7jK9" + "mN1pQ3rS5tU7"

#: The shipped runbooks the gate says something about: the lines and types it
#: names, every one a warning. The other 81 are silent. (Prometheus's `...`,
#: `changeit`, `guest`, `P@ssw0rd1234!`, a sed's `.*`, two error messages.)
PACK_WARNINGS = {
    "aws-iam-role-assumption-failure.md": ["a token on line 434 (TOKEN)"],
    "azure-vm-boot-failure.md": ["a password on line 58 (PASSWORD)"],
    "datadog-agent-no-metrics.md": ["an API key on line 102 (API_KEY)"],
    "eks-cluster-authentication.md": ["a token on line 26 (TOKEN)"],
    "kafka-producer-timeout.md": ["a password on lines 273 and 287 (PASSWORD)"],
    "mysql-replication-broken.md": ["a password on line 245 (PASSWORD)"],
    "prometheus-high-cardinality.md": ["an API key on line 141 (API_KEY)"],
    "rabbitmq-memory-alarm.md": ["a password on lines 44 and 75 (PASSWORD)"],
    "rabbitmq-queue-backlog.md": ["a password on lines 47 and 80 (PASSWORD)"],
    "terraform-plan-failures.md": ["a secret on line 181 (SECRET)"],
}


def _verdict(text: str) -> str:
    errors, warnings = find_security_hazards(text)
    return "refused" if errors else "warned" if warnings else "silent"


def test_the_verdicts_on_the_shipped_runbooks():
    bodies = sorted(PACK.rglob("*.md"))
    assert len(bodies) == 91
    said = {}
    for path in bodies:
        body = normalize_line_endings(path.read_text(encoding="utf-8"))
        errors, warnings = find_security_hazards(body)
        assert errors == [], path.name
        if warnings:
            said[path.name] = [
                w.removeprefix("Security: ").split(" is a placeholder")[0]
                for w in warnings
            ]
    assert said == PACK_WARNINGS


def test_a_urls_token_prefixes_are_the_finders_own():
    """#3293: a prefix is stated once, on its shape. A URL's password takes the
    ones a provider's token has there, as written: ``Asia$unrise9`` is a password,
    no AWS key id."""
    stated = {shape.prefix for shape in SHAPES if shape.prefix}
    assert set(rv._URL_TOKEN_PREFIX_RE.pattern.split("|")) < set(
        "|".join(stated).split("|")
    )
    for userinfo, real in (
        ("u:ghp_xxxxxxxxxxxx", False),
        ("u:ghp_xxxx$uperS3cret", True),
        ("u:Asia$unrise9", True),
        ("u:api_key_Horse9", True),
    ):
        assert rv._url_is_real(userinfo, True) is real, userinfo


def test_every_type_the_finder_gives_has_a_name():
    assert {shape.type for shape in SHAPES} <= set(rv._CREDENTIAL_NAMES)
    assert rv._KEYED_TYPES | {"PRIVATE_KEY"} <= set(rv._CREDENTIAL_NAMES)


@pytest.mark.parametrize(
    "text",
    [
        "password: hunter2",
        "db.password=Zk9vQ2xw",
        "mysql -uroot -pS3cretPw9 app",
        "curl -u admin:S3cretPw9 https://h",
        "    apiKey: " + R24,
        "client_secret: " + "bXk4c2VjcmV0" + "dmFsdWVoZXJl",  # opaque
        'password = "correcthorse"',  # a quoted assignment: letters are enough
        "The password is Quillfish92.",
        "spring.datasource.password=ENC(G6N718UuyPE5bHyWKyuLQSm02auQPUtm)",
    ],
)
def test_a_value_a_name_makes_a_secret_is_refused(text):
    assert _verdict(text) == "refused"


@pytest.mark.parametrize(
    "value",
    ["password123", "P@ssw0rd1234!", "example123", "test1234", "admin123", "v1"]
    + ["your_api_key_123", "123456", "12345678", "aaaaaaaa", "changeme1"]
    + ["00000000-0000-0000-0000-000000000000"],
)
def test_a_well_known_example_is_a_warning(value):
    assert _verdict(f"password: {value}") == "warned"


@pytest.mark.parametrize(
    "value", ["adminS3cret", "example9kQ", "test-Zk9vQ2", "12345a"]
)
def test_an_example_s_word_inside_a_value_excuses_nothing(value):
    assert _verdict(f"password: {value}") == "refused"


@pytest.mark.parametrize(
    "line",
    [
        "ssl_passphrase_command = '/usr/local/bin/pg-pass %p'",
        'credential_process = "aws-vault exec prod2 --json"',
        'auth_token_validity = "3600"',
        'secret_key = "config/master2.key"',
        'api_token_env = "CF_API_TOKEN_2"',
        "auth-secret: basic-auth-2",
        "token: eyJhbGciOiJIUzI1NiJ9.<payload>.<signature>",
    ],
)
def test_what_names_a_place_is_a_warning(line):
    """A command, a file, a variable, a Secret's name (stage D review, F6)."""
    assert _verdict(line) == "warned"


@pytest.mark.parametrize(
    "header",
    [
        "Bearer eyJhbGciOiJIUzI1NiJ9.<payload>.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
        "Basic eyJ1c2VyIjoiYWRtaW4iLCJwdyI6Ilhr.<x>",
    ],
)
def test_a_header_with_a_placeholder_part_is_refused(header):
    assert _verdict(f"Authorization: {header}") == "refused"


@pytest.mark.parametrize("value", ["prod/hunter", "valid", "unknown", "write"])
@pytest.mark.parametrize("key", ["secret", "client_secret", "API_TOKEN", "api-key"])
def test_a_quoted_assignment_is_a_credential_whatever_its_letters(key, value):
    assert _verdict(f'{key} = "{value}"') == "refused"


def test_letters_only_and_a_passphrase_are_warnings_unless_quoted():
    """Named limits: on the shipped runbooks each such value is a message."""
    assert _verdict("password: correcthorse") == "warned"
    assert _verdict("password: correct horse battery 9") == "warned"
    assert _verdict('password = "correct horse"') == "refused"


@pytest.mark.parametrize(
    "prefix, filler",
    [
        ("ghp_", "X" * 36),
        ("xoxb-", "x" * 12),
        ("glpat-", "x" * 20),
        ("sk_live_", "x" * 24),
        ("sk-", "x" * 40),
        ("sk-proj-", "x" * 40),
        ("sk-ant-api03-", "x" * 40),
        ("xapp-1-", "x" * 40),
        ("AKIA", "X" * 16),
    ],
)
def test_a_provider_token_is_judged_by_what_follows_its_prefix(prefix, filler):
    real = (R24 + R24)[: len(filler)]
    if prefix == "AKIA":
        real = real.upper()
    for line in ("export KEY={}", "Set it to {}", "Authorization: Bearer {}"):
        assert _verdict(line.format(prefix + filler)) != "refused", line
        assert _verdict(line.format(prefix + real)) == "refused", line
    assert _verdict(f"https://u:{prefix}{real}@h.example.com/x") == "refused"


def test_what_is_glued_to_a_filler_is_the_secret():
    assert _verdict("Bearer xapp-1-" + "x" * 12 + "$uperS3cret") == "refused"
    assert _verdict("Bearer sk_live_${TOKEN}") == "warned"
    assert _verdict("<code>ghp_" + "x" * 36 + "</code>") == "warned"


def test_a_url_is_read_once_and_its_reference_can_print_a_literal():
    assert _verdict("postgres://u:${DB_PASSWORD}@db/x") == "warned"
    assert _verdict('postgres://u:{{"hunter2"}}@db/x') == "refused"
    _, warnings = find_security_hazards("postgres://u:<password>@db/x")
    assert len(warnings) == 1 and "(DATABASE_URL)" in warnings[0]


def test_github_s_fixed_password_leaves_the_user_judged_in_an_http_url_only():
    real = "ghp_" + (R24 + R24)[:36]
    assert _verdict(f"https://{real}:x-oauth-basic@github.com/o/r") == "refused"
    assert _verdict("https://<token>:x-oauth-basic@github.com/o/r") == "warned"
    assert _verdict("redis://u:x-oauth-basic@cache") == "refused"


def test_a_provider_s_token_as_a_url_s_user_is_refused():
    aws = "AKIA" + "Q3EGVX7Z2LMNBT5R"
    assert _verdict(f"postgres://{aws}:<password>@db/app") == "refused"
    assert _verdict(f"https://{aws}@h.example.com/x") == "refused"
    assert _verdict("postgres://AKIA" + "X" * 16 + ":<password>@db/app") == "warned"


def test_an_assignment_goes_on_over_a_line_continuation():
    assert _verdict('password = "$(ec\\\nho hunter2)"') == "refused"
    assert _verdict('password = "$(cat /run/secrets/pw)"') == "warned"


def test_a_placeholder_beside_a_credential_is_not_reported():
    errors, warnings = find_security_hazards('password = "hunter2-prod"')
    assert len(errors) == 1 and warnings == []


@pytest.mark.parametrize("limit", ["cap", "deadline"])
def test_a_body_not_read_in_its_limits_is_refused(monkeypatch, limit):
    monkeypatch.setattr(rv.engine, "read", lambda *a, **k: engine.Reading([], limit))
    errors, _ = find_security_hazards("a plain body")
    assert len(errors) == 1 and errors[0].startswith("Security: the body could not")


def test_the_gate_reads_with_its_own_deadline(monkeypatch):
    asked = {}

    def read(text, **kwargs):
        asked.update(kwargs)
        return engine.Reading([], None)

    monkeypatch.setattr(rv.engine, "read", read)
    find_security_hazards("a plain body")
    assert asked["deadline"] is not None and asked["network"] is False


def test_a_collection_during_a_read_does_not_refuse_a_clean_body(monkeypatch):
    """#3544: a full garbage collection is charged to the thread that reads. Here
    the finder's clock jumps 5 s after its third reading, as one would make it."""
    readings = []

    def thread_time():
        readings.append(5.0 if len(readings) >= 3 else 0.0)
        return time.thread_time() + readings[-1]

    monkeypatch.setattr(clock, "time", SimpleNamespace(thread_time=thread_time))
    errors, _ = find_security_hazards("password: <password>\n" * 5)
    assert errors == []
    assert 5.0 in readings, "the read ended before the clock jumped"


@pytest.mark.parametrize(
    "unit",
    [
        "postgres://u:<p>@h ",
        "password: hunter2\n",
        'token = "x" ',
        "sk_live_$",
        "ghp_" + "x" * 36 + "<a>",
        'password = "\\\n',
    ],
)
def test_judging_many_findings_is_linear(unit):
    assert_linear_growth(
        find_security_hazards, lambda n: unit * n, small=100, label=unit
    )
