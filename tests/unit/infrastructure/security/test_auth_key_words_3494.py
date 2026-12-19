"""#3494: a value keyed by a variable named `*AUTH` whose value is documented
as a password (redis-cli's `REDISCLI_AUTH`, Hyperf's `REDIS_AUTH`, Consul's
and Nomad's `*_HTTP_AUTH`) is read, through one ``SECRET_KEY_WORDS`` entry
the table adds. A list, not the suffix: a key ending in `AUTH` that is not on
it (`PG_AUTH=md5`, an authentication method) stays clear."""

import dataclasses
import json
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = (SECRET_PATTERNS, SANITIZER_PATTERNS)
_UNGATED = {
    id(patterns): tuple(
        dataclasses.replace(p, triggers=(), scope="text", hint=None) for p in patterns
    )
    for patterns in _SETS
}


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return '{"log": "' + text + '"}' if depth else text


#: (text, value, depths): each value read in each spelling, as PASSWORD.
READ = [
    ("REDISCLI_AUTH=x9Secret redis-cli ping", "x9Secret", 3),  # pragma: allowlist secret
    ("export REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("REDISCLI_AUTH: x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ('{"REDISCLI_AUTH": "x9Secret"}', "x9Secret", 3),  # pragma: allowlist secret
    ("    environment:\n      - REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("docker run -e REDISCLI_AUTH=x9Secret redis", "x9Secret", 3),  # pragma: allowlist secret
    ("docker run --env REDISCLI_AUTH=x9Secret redis", "x9Secret", 3),  # pragma: allowlist secret
    ("env REDISCLI_AUTH=x9Secret redis-cli ping", "x9Secret", 3),  # pragma: allowlist secret
    ("ENV REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("kubectl set env deploy/redis REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("helm install r ./chart --set env.REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("Environment=REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ('$env:REDISCLI_AUTH = "x9Secret"', "x9Secret", 3),  # pragma: allowlist secret
    ('REDISCLI_AUTH="x9 Secret" redis-cli ping', "x9 Secret", 3),  # pragma: allowlist secret
    ('test: ["CMD-SHELL", "REDISCLI_AUTH=x9Secret redis-cli ping"]', "x9Secret", 3),  # pragma: allowlist secret
    ("MY_REDISCLI_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("- name: REDISCLI_AUTH\n  value: x9Secret", "x9Secret", 1),  # pragma: allowlist secret
    ('{"name": "REDISCLI_AUTH", "value": "x9Secret"}', "x9Secret", 2),  # pragma: allowlist secret
    ("export REDIS_AUTH=x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("REDIS_AUTH: x9Secret", "x9Secret", 3),  # pragma: allowlist secret
    ("CONSUL_HTTP_AUTH=operations:JPIMCmhDHzTukgO6", "operations:JPIMCmhDHzTukgO6", 3),  # pragma: allowlist secret
    ("NOMAD_HTTP_AUTH=admin:x9Secret7Pw", "admin:x9Secret7Pw", 3),  # pragma: allowlist secret
    # `REDIS_AUTH`'s over-reads, accepted (`(null)` is read for
    # `REDIS_PASSWORD` too); a bare key reads a count.
    *((f"REDIS_AUTH={v}", v, 3) for v in ("(null)", "enabled", "on", "none", "1")),
]  # fmt: skip


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize(
    "text,value,depth",
    [(t, v, d) for t, v, depths in READ for d in range(depths)],
)
def test_a_documented_auth_variable_is_read(text, value, depth, patterns, monkeypatch):
    """The value is covered, as PASSWORD, idempotently, and gated as ungated:
    per pattern and at the pairs' gate."""
    text = _escaped(text, depth)
    start = text.index(value, text.index("AUTH"))
    spans = find_redaction_spans(text, patterns)
    assert any(
        s.start <= start and start + len(value) <= s.end and s.entity_type == "PASSWORD"
        for s in spans
    ), spans
    assert failing_shapes(text, patterns, redact_spans) == []
    assert find_redaction_spans(text, _UNGATED[id(patterns)]) == spans
    monkeypatch.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
    assert find_redaction_spans(text, patterns) == spans


#: A key ending in `AUTH` off the list stays clear: a method name, a mode, a
#: flag; a reference and prose; the list's near misses and named limits.
CLEAR = [
    "PG_AUTH=md5", "DB_AUTH=scram-sha-256", "MONGO_AUTH=SCRAM-SHA-1", "SMTP_AUTH=login",
    "LDAP_AUTH=simple", "NGINX_AUTH=basic", "KAFKA_SASL_AUTH=PLAIN",
    "MYSQL_AUTH=mysql_native_password", "TLS_CLIENT_AUTH=require-and-verify",  # pragma: allowlist secret
    "BASIC_AUTH=true", "SKIP_AUTH=1", "AUTH=oauth", "AUTH_MODE=local",
    "API_AUTH=Bearer abc", "SMTP_AUTH: login",
    "REDISCLI_AUTH=${REDIS_PASSWORD}", "CONSUL_HTTP_AUTH=${CONSUL_AUTH}",
    "the REDISCLI_AUTH variable", "REDISCLI_AUTH is unset",
    *(f"REDIS_AUTH={v}" for v in ("true", "false", "yes", "null", "required")),
    "REDIS_AUTH_ENABLED=true", "REDISCLI_AUTH_FILE=/run/secrets/redis",
    # Named limits: lower case (`getenv` is case-sensitive, as #3276 ruled),
    # and phpRedisAdmin's numbered `REDIS_<n>_AUTH`.
    "rediscli_auth=x9Secret", "Rediscli_Auth=x9Secret",  # pragma: allowlist secret
    "REDIS_1_AUTH=x9Secret",  # pragma: allowlist secret
]  # fmt: skip


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("text", CLEAR)
def test_a_key_ending_in_auth_off_the_list_stays_clear(text, depth, patterns):
    assert find_redaction_spans(_escaped(text, depth), patterns) == []


#: The family's limits, as they read: the key is read as a `PASSWORD` key
#: is, so each stays clear as its `DB_PASSWORD` twin does.
LIMITS = [
    ("- name: REDISCLI_AUTH\n  value: x9Secret", (1, 2)),  # pragma: allowlist secret
    ("ENV REDISCLI_AUTH x9Secret", (0, 1, 2)),  # pragma: allowlist secret
    ("setenv REDISCLI_AUTH x9Secret", (0, 1, 2)),  # pragma: allowlist secret
]


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize("text,depth", [(t, d) for t, depths in LIMITS for d in depths])
def test_the_familys_limits_are_as_they_read(text, depth, patterns):
    twin = text.replace("REDISCLI_AUTH", "DB_PASSWORD")
    spans = find_redaction_spans(_escaped(text, depth), patterns)
    assert covered(spans) == set()
    assert find_redaction_spans(_escaped(twin, depth), patterns) == []


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_shell_reference_is_read_as_the_family_reads_it(depth, patterns):
    """`$REDIS_PASSWORD` is read, as `REDIS_PASSWORD=$X` is on main (#3278's
    rule): the commonest healthcheck spelling."""
    text = _escaped("REDISCLI_AUTH=$REDIS_PASSWORD redis-cli ping", depth)
    twin = text.replace("REDISCLI_AUTH", "REDIS_PASSWORD")
    spans = find_redaction_spans(text, patterns)
    assert [(text[s.start : s.end], s.entity_type) for s in spans] == [
        (twin[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(twin, patterns)
    ]
    assert text[spans[0].start :].startswith("$REDIS_PASSWORD")


def test_the_runbook_gate_is_unchanged():
    """The gate reads no keyed family: a documented `*AUTH` variable in a
    runbook body is published as `DB_PASS="..."` is."""
    for key in ("REDISCLI_AUTH", "REDIS_AUTH", "CONSUL_HTTP_AUTH", "DB_PASS"):
        assert find_security_hazards(f'export {key}="x9Secret"') == ([], [])
