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


def test_the_runbook_gate_refuses_a_documented_auth_variable():
    """In a runbook body one is a credential, as `DB_PASS="..."` is."""
    for key in ("REDISCLI_AUTH", "REDIS_AUTH", "CONSUL_HTTP_AUTH", "DB_PASS"):
        assert find_security_hazards(f'export {key}="x9Secret"')[0], key
        assert not find_security_hazards(f'export {key}="$REDIS_AUTH"')[0], key


# --- the review of f717861d0 -------------------------------------------------------

#: Finding 1: a ConfigMap's file holding both added families' keys. Main
#: covers `\n  hunter2…x9Secret\n`; one join of both families lost `hunter2`.
_CONFIGMAP = (
    '{"data": {"config.yaml": "RABBITMQ_DEFAULT_PASS:\\n  hunter2\\nother: 1\\n'
    'REDISCLI_AUTH: x9Secret\\n"}}'  # pragma: allowlist secret
)


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
def test_each_added_family_is_joined_in_turn_so_mains_reading_stands(patterns):
    mains = "\\n  hunter2\\nother: 1\\nREDISCLI_AUTH: x9Secret\\n"
    start = _CONFIGMAP.index(mains)
    spans = find_redaction_spans(_CONFIGMAP, patterns)
    assert covered(spans) >= set(range(start, start + len(mains)))


#: Each a second pass read further on (#3494's review): an added family's
#: value reread once its escape is a mark (root A); a pair whose `name` is
#: glued to a span, which its mark opens (root B); a join over a value's
#: closing quote, whose opening quote a second pass then reads (the added
#: join's and the views'). Each `main` twin (`DB_PASS`, `X_PASS`,
#: `DB_PASSWORD`, `php_password`) failed on main too.
SETTLED = [
    '{"log": "{\\"REDISCLI_AUTH\\":\\tredis://:pw9x@10.0.0.5:6379}"}',  # pragma: allowlist secret
    '{"log": "{\\"DB_PASS\\":\\tredis://:pw9x@10.0.0.5:6379}"}',  # pragma: allowlist secret
    'AKIAIOSFODNN7EXAMPLEname="REDISCLI_AUTH" value="x9Secret"',  # pragma: allowlist secret
    'AKIAIOSFODNN7EXAMPLEname="DB_PASS" value="x9Secret"',  # pragma: allowlist secret
    'AKIAIOSFODNN7EXAMPLEname="DB_PASSWORD" value="x9Secret"',  # pragma: allowlist secret
    '{"log": "export DB_PASSWORD\\": \\"a b c;- CONSUL_HTTP_AUTH: \'[REDACTED]\\" '
    '--NOMAD_HTTP_AUTH\\": \\"10.0.0.510.0.0.5"}',
    '{"log": "export DB_PASSWORD\\": \\"a b c;- X_PASS: \'[REDACTED]\\" --Y_PASS\\": '
    '\\"10.0.0.510.0.0.5"}',
    '{"log": "DB_PASS\\": \\"none@{name: PHPREDIS_AUTH, value: -pS3cret}\\", \\"-e '
    'PHPREDIS_AUTH:\\n  12"}',  # pragma: allowlist secret
    '{"log": "DB_PASS\\": \\"none@{name: php_password, value: -pS3cret}\\", \\"-e '
    'php_password:\\n  12"}',  # pragma: allowlist secret
]  # fmt: skip


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize("text", SETTLED)
def test_a_join_is_read_to_its_fixed_point(text, patterns):
    assert failing_shapes(text, patterns, redact_spans) == []


@pytest.mark.parametrize("patterns", _SETS, ids=["secret", "sanitizer"])
@pytest.mark.parametrize("text", [t for t in SETTLED if t.startswith("AKIA")])
def test_a_pair_a_mark_opens_is_read_by_the_first_pass(text, patterns):
    start = text.index("x9Secret")
    assert covered(find_redaction_spans(text, patterns)) >= set(range(start, start + 8))


def test_read_units_charges_the_pairs_a_mark_opens():
    """`read_units` (#3494): the pairs a mark could open, counted as a text's
    pairs are, for the raw and the masked reading."""
    sp, glued = secret_patterns, SETTLED[2]
    opened = sp._pair_regions(glued.replace("Ename", " name"))  # as a mark opens it
    view, _ = sp._pair_view(glued, glued, opened)
    assert sp._pair_regions(glued) == [] and opened

    def count(text: str) -> int:
        return len(text) * (3 if sp._may_swallow(text) else 1)

    assert sp.read_units(glued) == count(glued) + 2 * count(view)
