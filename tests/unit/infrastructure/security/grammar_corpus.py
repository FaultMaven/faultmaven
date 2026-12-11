"""The secret grammar's realistic corpus and the bar's shared definitions
(#3268, the owner's ruling of 2026-12-04, item c).

Each ``Row`` is text as a named format emits it: ``secrets`` are the
substrings that are secrets (none for a negative), ``clear`` substrings that
must stay in clear (a value's key: the substitution is value-only,
``case-scoped-pii-redaction.md`` §"Keyed Secret Values"), and ``known`` the
open issue a row fails under, ``"(unplaced)"``, or ``"(named limit: …)"``
for a ruled limit, in the words ``case-scoped-pii-redaction.md`` states it
in. Rows were written from the formats before the grammar was run on
them. Secret values are fakes; a token, a URL with
credentials or a quoted keyed value is assembled (``+``, as
``test_secret_patterns_1980.py`` builds ``_SLACK_USER``), so no literal is
secret-shaped to the pre-commit scanners.

``tests/eval/secret_grammar/grammar_bar.py`` reads this module too:
``corpus_texts`` is the text set ``grammar_baseline.json`` is keyed by, and
``idempotent`` and ``excusable`` are the bar's one definition of each: the
capture gate accepts a loss no flag names, and the script's ``diff`` any
corpus loss, only by ``excusable``, on a marked row.
"""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Set, Tuple

from faultmaven.infrastructure.security.secret_patterns import _PLACEHOLDER
from tests.unit.infrastructure.security.test_secret_patterns_1980 import (
    _KEYS_IN_A_SUFFIXED_VALUE,
    _UNION_LOSSES,
    NEGATIVE,
    POSITIVE,
)


@dataclass(frozen=True)
class Row:
    """A positive row marks every secret in its text: a character outside
    every mark is not a secret, so ``excusable`` may give it up."""

    text: str
    secrets: Tuple[str, ...]
    source: str
    known: Optional[str] = None
    clear: Tuple[str, ...] = ()


Q = '"'  # a quote after a key's separator, kept out of the literal
B64 = "aHVudGVyMi1leGFtcGxl"  # base64 of "hunter2-example"
JWT = ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJmYWtlIn0", "ZmFrZXNpZ25hdHVyZQ"))
GHP = "ghp_" + "FAKEfake0123456789FAKEfake0123456789"
AKIA = "AKIA" + "FAKEEXAMPLE00001"
STRIPE = "sk_" + "live_" + "FAKEfakeFAKEfake00000000"
WHSEC = "whsec_" + "FAKEfakeFAKEfake0000000000000001"
SENDGRID = ".".join(
    ("SG", "FAKEfakeFAKEfake000002", "FAKEfake_FAKEfake-FAKEfake00000000000000002")
)
SQUARE = "sq0" + "atp-" + "FAKEfakeFAKEfake000003"
AZURE_KEY = ("FAKEfake+FAKEfake/" * 5)[:86] + "=="
DISCORD = "FAKEfake_FAKEfake-FAKEfake0000000000000000000000000000000000000005"


def _compact(value) -> str:
    return json.dumps(value, separators=(",", ":"))


def _runtime(line: str) -> str:
    """``line`` as the Docker json-file driver logs it: JSON in JSON."""
    return _compact({"log": line + "\n", "stream": "stdout"})


# --- negatives: text a secret key sits in that holds no secret ---------------

# fmt: off

_K = "kubectl get -o yaml"
_KJ = "kubectl get -o json"
_HELM = "Helm values.yaml"
_ENV = ".env"
_DI = "docker inspect"
_DC = "docker-compose.yml"
_GHA = "GitHub Actions YAML"
_LOG = "JSON structured log"
_RT = "container runtime JSON log"
_SP = "application.properties"
_NG = "nginx.conf"
_HA = "haproxy.cfg"
_SH = "shell history"
_TF = "Terraform tfvars"
_PY = "Python traceback"
_JV = "Java stack trace"
_AM = "Alertmanager YAML"
_LF = "logfmt log"
_TXT = "plain-text note"
_PHP = "PHP json_encode log"
_DIFF = "unified diff"

NEGATIVES = [
    Row(
        "    env:\n    - name: DB_PASSWORD\n      valueFrom:\n        secretKeyRef:\n"
        "          name: db-credentials\n          key: password",
        (),
        _K,
    ),
    Row("  passwordSecretRef:\n    name: grafana-admin\n    key: admin-password", (), _K),
    Row("kind: Secret\nmetadata:\n  name: db-credentials\ntype: Opaque", (), _K),
    Row("Name:  db-credentials\nType:  Opaque\n\nData\n====\npassword:  16 bytes", (), _K, known="(unplaced)"),
    Row("  token: null\n  tokenSecretRef: vault-token", (), _K, known="#3277"),
    Row("data:\n  PASSWORD_MIN_LENGTH: " + Q + "12" + Q, (), _K),
    Row(
        '{"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": '
        '{"key": "password", "name": "db-creds"}}}',
        (),
        _KJ,
    ),
    Row('"automountServiceAccountToken": false,', (), _KJ),
    Row("auth:\n  existingSecret: postgres-credentials\n  secretKeys:\n"
        "    adminPasswordKey: postgres-password", (), _HELM, known="#3277"),
    Row("redis:\n  auth:\n    enabled: true\n    password: " + Q + Q, (), _HELM),
    Row("  password: {{ .Values.db.password | quote }}", (), _HELM),
    Row("  password: " + Q + "{{ .Values.db.password }}" + Q, (), _HELM),
    Row("  password: " + Q + "{{ .Values.a }}-{{ .Values.b }}" + Q, (), _HELM, known="#3278"),
    Row('  token: {{ required "token is required" .Values.token | quote }}', (), _HELM),
    Row("serviceAccount:\n  automountServiceAccountToken: false", (), _HELM),
    Row("DB_PASSWORD=${DB_PASSWORD}", (), _ENV),
    Row("API_TOKEN=", (), _ENV),
    Row("SECRET_KEY_FILE=/run/secrets/secret_key", (), _ENV, known="#3277"),
    Row("TOKEN_TTL=3600", (), _ENV),
    Row("PASSWORD_RESET_ENABLED=true", (), _ENV),
    Row("# password: set in vault, not here", (), _ENV, known="(unplaced)"),
    Row('"Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin", '
        '"POSTGRES_PASSWORD_FILE=' + '/run/secrets/db_password"],', (), _DI,
        known="#3277"),
    Row('"Secrets": null,', (), _DI),
    Row("    environment:\n      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}", (), _DC),
    Row("    environment:\n      POSTGRES_PASSWORD_FILE: /run/secrets/db_password", (), _DC, known="#3277"),
    Row("    secrets:\n      - db_password\n      - api_token", (), _DC),
    Row("      - REDIS_PASSWORD=${REDIS_PASSWORD:?redis password unset}", (), _DC, known="#3278"),
    Row("          password: ${{ secrets.DOCKERHUB_TOKEN }}", (), _GHA),
    Row("          token: ${{ secrets.GITHUB_TOKEN }}", (), _GHA),
    Row("        env:\n          NPM_TOKEN: ${{ secrets.NPM_TOKEN }}", (), _GHA),
    Row("    permissions:\n      id-token: write\n      contents: read", (), _GHA, known="(unplaced)"),
    Row('{"level":"info","msg":"password reset email sent","user_id":4211}', (), _LOG),
    Row('{"level":"warn","event":"login_failed","reason":"invalid password",'
        '"attempts":3}', (), _LOG),
    Row('{"level":"info","msg":"token refreshed","token_ttl":3600}', (), _LOG),
    Row('{"level":"info","msg":"user created","password":"[REDACTED:password]"}', (), _LOG),
    Row('{"msg":"auth","password":"<PASSWORD_1a2b3c4d>","user":"bob"}', (), _LOG),
    Row('{"event":"config_loaded","password_set":true,"token":null}', (), _LOG),
    Row('{"msg":"login","password":12345678,"user":"bob"}', ("12345678",), _LOG,
        clear=('"user":"bob"',)),
    Row('{"db_password" : fake-db-pass-41, "user": "bob"}', ("fake-db-pass-41",), _LOG,
        clear=('"user": "bob"',)),
    Row('{"ts":"2026-11-02T10:14:03Z","msg":"rotating secret","secret_name":'
        '"db-credentials","secret_version":7}', (), _LOG),
    Row(_runtime(_compact({"level": "info", "msg": "password changed"})), (), _RT),
    Row('{"log":"token validation failed: expired\\n","stream":"stderr"}', (), _RT),
    Row("spring.datasource.password=${DB_PASSWORD}", (), _SP),
    Row("server.ssl.key-store-password=${KEYSTORE_PASSWORD}", (), _SP),
    Row("spring.security.oauth2.client.registration.github.client-secret="
        "${GITHUB_CLIENT_SECRET}", (), _SP),
    Row("management.endpoint.health.show-details=always", (), _SP),
    Row("spring.datasource.hikari.max-lifetime=1800000", (), _SP),
    Row("    auth_basic_user_file /etc/nginx/.htpasswd;", (), _NG),
    Row("    proxy_set_header Authorization $http_authorization;", (), _NG),
    Row("    ssl_password_file /etc/nginx/keys/global.pass;", (), _NG),
    Row("    stats auth admin:${STATS_PASSWORD}", (), _HA),
    Row("    server db1 10.0.0.5:5432 check inter 2s", (), _HA),
    Row("mysql -u root -p", (), _SH),
    Row("psql -h db.internal -U app -d orders", (), _SH),
    Row('curl -u "$API_USER:$API_PASSWORD" https://api.example.com/v1/health', (), _SH),
    Row("export PGPASSWORD=$(vault kv get -field=password secret/db)", (), _SH),
    Row("kubectl create secret generic db --from-file=password=./password.txt", (), _SH, known="#3277"),
    Row("password = var.db_password", (), _TF, known="#3278"),
    Row("password = random_password.db.result", (), _TF, known="#3278"),
    Row("manage_master_user_password = true", (), _TF),
    Row('  File "/app/auth/password.py", line 42, in verify_password', (), _PY),
    Row("KeyError: 'password'", (), _PY),
    Row("ValueError: password must be at least 12 characters", (), _PY),
    Row("    at com.example.auth.PasswordEncoder.matches(PasswordEncoder.java:57)", (), _JV),
    Row("org.springframework.security.authentication.BadCredentialsException:"
        " Bad credentials", (), _JV),
    Row("java.sql.SQLException: Access denied for user 'root'@'10.0.0.5' "
        "(using password: YES)", (), _JV),
    Row("password: none", (), _HELM, known="(unplaced)"),
    Row("password: ********", (), _K),
    Row("failed_password_attempts: 3", (), _LOG),
    Row("token_file: /var/run/secrets/kubernetes.io/serviceaccount/token", (), _HELM),
    Row("password_file: ~/.pgpass", (), _HELM, known="#3277"),
]

# --- positives: each secret the format holds ---------------------------------

POSITIVES = [
    Row("data:\n  password: " + B64 + "\n  username: YWRtaW4=", (B64,), _K),
    Row("stringData:\n  password: " + Q + "no way out" + Q, ("no way out",), _K),
    Row("stringData:\n  DB_PASSWORD: fake-db-pass-01", ("fake-db-pass-01",), _K),
    Row("    env:\n    - name: DB_PASSWORD\n      value: fake-db-pass-02",
        ("fake-db-pass-02",), _K, known="#3274"),
    Row("data:\n  API_TOKEN: fake-api-token-03", ("fake-api-token-03",), _K),
    Row('"data": {"password": ' + Q + B64 + Q + "}", (B64,), _KJ),
    Row('{"name": "API_KEY", "value": ' + Q + "fake-api-key-04" + Q + "}",
        ("fake-api-key-04",), _KJ, known="#3274"),
    Row("postgresql:\n  auth:\n    password: fake-pg-pass-05", ("fake-pg-pass-05",), _HELM),
    Row("redis:\n  password: " + Q + "correct horse battery staple" + Q,
        ("correct horse battery staple",), _HELM),
    Row("password: ['correct horse battery']", ("correct horse battery",), _HELM),
    Row("auth:\n  password: [correct horse]", ("correct horse",), _HELM),
    Row("smtp:\n  password: |\n    fake smtp pass line\n  port: 587",
        ("fake smtp pass line",), _HELM),
    Row("redis: {password: fake-redis-pass-38,sentinelPassword: fake-sentinel-pass-39}",
        ("fake-redis-pass-38", "fake-sentinel-pass-39"), _HELM),
    Row("  adminPassword: fake-admin-pass-06", ("fake-admin-pass-06",), _HELM),
    Row("DB_PASSWORD=fake-db-pass-07", ("fake-db-pass-07",), _ENV, clear=("DB_PASSWORD",)),
    Row("API_KEY=fake_api_key_0008", ("fake_api_key_0008",), _ENV),
    Row("SECRET_KEY=" + "'" + "not so secret phrase" + "'", ("not so secret phrase",), _ENV),
    Row("POSTGRES_PASSWORD=" + Q + "yes it is" + Q, ("yes it is",), _ENV),
    Row("STRIPE_SECRET_KEY=" + STRIPE, (STRIPE,), _ENV),
    Row("AWS_ACCESS_KEY_ID=" + AKIA, (AKIA,), _ENV),
    Row("GITHUB_TOKEN=" + GHP, (GHP,), _ENV),
    Row("REDIS_PASSWORD_2=fake-redis-pass-09", ("fake-redis-pass-09",), _ENV),
    Row("DB_PASSWORD_OLD=fake-db-pass-10", ("fake-db-pass-10",), _ENV),
    Row('"Env": ["POSTGRES_PASSWORD=fake-pg-pass-11", "PATH=/usr/local/bin"],',
        ("fake-pg-pass-11",), _DI),
    Row('"Env": ["MYSQL_ROOT_PASSWORD=no way out", "MYSQL_DATABASE=orders"]',
        ("no way out",), _DI),
    # #3272's named limits on an opened string, read as main reads them.
    Row('"Env": ["MYSQL_ROOT_PASSWORD=no \\"way\\" out", "MYSQL_DATABASE=orders"]',
        ('no \\"way\\" out',), _DI,
        known="(named limit: an escaped quote in an opened string)"),
    Row('"Env": ["SPRING_DATASOURCE_HIKARI_CONNECTION_TEST_PASSWORD=no way out"]',
        ("no way out",), _DI,
        known="(named limit: a key word more than 32 characters into a string)"),
    Row("env=['MYSQL_ROOT_PASSWORD=no way out', 'MYSQL_DATABASE=orders']",
        ("no way out",), _PY, clear=("MYSQL_DATABASE=orders",)),
    Row("    environment:\n      POSTGRES_PASSWORD: fake-pg-pass-12",
        ("fake-pg-pass-12",), _DC),
    Row("    environment:\n      - MYSQL_ROOT_PASSWORD=fake-root-pass-13",
        ("fake-root-pass-13",), _DC),
    Row("      RABBITMQ_DEFAULT_PASS: fake-rabbit-pass-14", ("fake-rabbit-pass-14",), _DC),
    Row("          password: fake-registry-pass-15", ("fake-registry-pass-15",), _GHA),
    Row("        env:\n          API_TOKEN: fake-api-token-16",
        ("fake-api-token-16",), _GHA),
    Row('{"level":"debug","msg":"connecting","dsn":"postgres://app:'
        + "fake-pw-17@db:5432/orders" + Q + "}", ("fake-pw-17",), _LOG),
    Row('{"event":"login","user":"bob","password":' + Q + "no way out" + Q + "}",
        ("no way out",), _LOG),
    Row('{"headers":{"Authorization":"Bearer ' + JWT + Q + "}}", (JWT,), _LOG),
    Row('{"level":"error","msg":"auth failed","token":' + Q + "fake-token-18" + Q + "}",
        ("fake-token-18",), _LOG, clear=('"level":"error"',)),
    Row('{"msg":"login","password":' + Q + "1234 abcd" + Q + "}", ("1234 abcd",), _LOG),
    Row('{"msg":"login","password":' + Q + "${X} rest" + Q + "}", ("${X} rest",), _LOG),
    Row('{"log": "password: ' + "'no way out'" + Q + "}", ("no way out",), _LOG),
    Row('msg="password: ' + "'no way out'" + Q, ("no way out",), _LF),
    Row("password: " + Q + "no way out" + Q + ".", ("no way out",), _TXT),
    # Main's span starts at `$'` / `“`, so a head that reads the value alone
    # loses those characters and names them with `--accept-loss`.
    Row("password=$'no way out'", ("no way out",), _SH),
    Row("PASSWORD=$'yes it is' ./run", ("yes it is",), _SH),
    Row("password: \u201cno way out\u201d", ("no way out",), _TXT),
    Row("password: \u2018no way out\u2019.", ("no way out",), _TXT),
    Row('echo "TOKEN=${{ secrets.DEPLOY_TOKEN }}" >> "$GITHUB_ENV"', (), _GHA),
    Row('echo "DB_PASSWORD=$(cat /run/secrets/db)" > .env', (), _SH),
    Row('{"config":{"db_password":' + Q + "fake-db-pass-19" + Q + ',"pool":5}}',
        ("fake-db-pass-19",), _LOG, clear=('"pool":5',)),
    Row(_runtime("{" + Q + "password" + Q + ":" + Q + "correct horse" + Q + "}"),
        ("correct horse",), _RT),
    Row('{"log":"connecting with password=fake-pass-20\\n","stream":"stdout"}',
        ("fake-pass-20",), _RT),
    Row(_runtime(_compact({"msg": "login user=bob password=" + Q + "correct horse" + Q})),
        ("correct horse",), _RT),
    Row("spring.datasource.password=fake-db-pass-21", ("fake-db-pass-21",), _SP, clear=("spring.datasource.password=",)),
    # #3271's named limit: a bare value ends at the first blank (the owner's
    # ruling on #3271); S2 does not read the tail.
    Row("spring.mail.password=fake mail pass", ("fake mail pass",), _SP,
        known="(named limit: a bare multi-word value's tail)"),
    Row("jwt.secret=fake-jwt-signing-secret-22", ("fake-jwt-signing-secret-22",), _SP),
    Row("spring.datasource.url=jdbc:postgresql://db:5432/orders?user=app&password="
        "fake-pass-23", ("fake-pass-23",), _SP),
    Row("    proxy_set_header Authorization " + Q + "Basic YWRtaW46ZmFrZXBhc3M=" + Q + ";",
        ("YWRtaW46ZmFrZXBhc3M=",), _NG, known="#3275"),
    Row("    stats auth admin:fake-stats-pass-24", ("fake-stats-pass-24",), _HA, known="#3275"),
    Row("mysql -h 10.0.0.5 -u root -pFakeRootPw25", ("FakeRootPw25",), _SH),
    Row("mysql -h10.0.0.5 -uroot -pFakeRootPw26 orders", ("FakeRootPw26",), _SH),
    Row("psql postgres://app:" + "fake-pw-27@db.internal:5432/orders", ("fake-pw-27",), _SH),
    Row("curl -u admin:fake-pass-28 https://api.example.com/v1/items",
        ("fake-pass-28",), _SH, known="#3275"),
    Row("curl -H " + Q + "Authorization: Bearer " + JWT + Q + " https://api.example.com",
        (JWT,), _SH),
    Row("docker login -u ci-bot -p fake-registry-pass-29 registry.example.com",
        ("fake-registry-pass-29",), _SH, known="#3275"),
    Row("mysqldump -u backup -p'fake backup pw' orders > orders.sql",
        ("fake backup pw",), _SH),
    Row("redis-cli -h 10.0.0.7 -a fake-redis-pass-30 ping", ("fake-redis-pass-30",), _SH, known="#3275"),
    Row("export AWS_SECRET_ACCESS_KEY=fakeSecretAccessKeyEXAMPLE0000000000031",
        ("fakeSecretAccessKeyEXAMPLE0000000000031",), _SH),
    Row("db_password = " + Q + "fake-tf-db-pass-32" + Q, ("fake-tf-db-pass-32",), _TF),
    Row("admin_password = " + Q + "correct horse battery" + Q,
        ("correct horse battery",), _TF),
    Row("api_token = " + Q + "no way out" + Q, ("no way out",), _TF),
    Row("sqlalchemy.exc.OperationalError: (psycopg2.OperationalError) connection to "
        "postgres://app:" + "fake-pw-33@10.0.0.5:5432/orders failed",
        ("fake-pw-33",), _PY),
    Row("requests.exceptions.HTTPError: 401 Client Error: Unauthorized for url: "
        "https://api.example.com/v1/items?api_key=fake-key-34", ("fake-key-34",), _PY),
    Row("  File \"/app/db.py\", line 12, in connect\n    conn = connect(password="
        + "'" + "fake-pass-35" + "'" + ")", ("fake-pass-35",), _PY),
    Row("Caused by: org.postgresql.util.PSQLException: FATAL: password authentication"
        " failed for user app; url=jdbc:postgresql://db:5432/orders?password="
        "fake-pass-36", ("fake-pass-36",), _JV),
    Row("javax.naming.AuthenticationException: [LDAP: error code 49]; "
        "java.naming.security.credentials=fake-ldap-pass-37",
        ("fake-ldap-pass-37",), _JV, known="(named limit: credentials is no text key)"),
    # #3174: a vendor token under no secret-named key.
    Row("Ready! Your webhook signing secret is " + WHSEC + " (^C to quit)", (WHSEC,), _SH),
    Row("    environment:\n      SENDGRID_KEY: " + SENDGRID, (SENDGRID,), _DC),
    Row('{"event":"oauth_refreshed","access":"' + SQUARE + '"}', (SQUARE,), _LOG),
    Row("AZURE_STORAGE_CONNECTION_STRING=DefaultEndpointsProtocol=https;AccountName=acct;"
        "AccountKey=" + AZURE_KEY + ";EndpointSuffix=core.windows.net", (AZURE_KEY,), _ENV),
    Row("      webhook_configs:\n      - url: https://discord.com/api/webhooks/"
        "123456789012345678/" + DISCORD, (DISCORD,), _AM),
    # #3291: a URL's `://` as JSON's `\/` (PHP's json_encode default), and a
    # scheme glued after a diff's `-`/`+`.
    Row('{"level":"error","message":"connect failed","dsn":"postgres:\\/\\/app:'
        + "fake-pw-38@db:5432\\/orders" + '"}', ("fake-pw-38",), _PHP),
    Row('{"context":{"remote":"https:\\/\\/deploy:' + "fake-pass-39"
        + '@git.example.com\\/org\\/repo.git"},"channel":"deploy"}',
        ("fake-pass-39",), _PHP),
    Row('{"level":"info","context":{"webhook_secret":"https:\\/\\/hook:' + "fake-pass-42"
        + '@hooks.example.com"}}', ("fake-pass-42",), _PHP),
    Row("--- a/requirements.txt\n+++ b/requirements.txt\n@@ -3 +3 @@\n"
        "-git+https://deploy:" + "fake-pass-40@github.com/org/pkg.git\n"
        "+git+https://deploy:" + "fake-pass-41@github.com/org/pkg.git\n",
        ("fake-pass-40", "fake-pass-41"), _DIFF),
]

# fmt: on

ROWS = NEGATIVES + POSITIVES

# --- the corpus, and the bar's definitions ------------------------------------


def floor_texts() -> List[str]:
    """``test_secret_patterns_1980.py``'s on-main corpus: unmarked rows."""
    return (
        NEGATIVE
        + [r[1] for r in POSITIVE]
        + [t for t, _ in _KEYS_IN_A_SUFFIXED_VALUE]
        + _UNION_LOSSES
    )


def corpus_texts() -> List[str]:
    """Every corpus text, once, in order: the rows, then the floor."""
    return list(dict.fromkeys([r.text for r in ROWS] + floor_texts()))


def crc(text: str) -> str:
    return f"{zlib.crc32(text.encode()):08x}"


def covered(spans: Sequence) -> Set[int]:
    return {i for s in spans for i in range(s.start, s.end)}


def placeholder(span, value: str) -> str:
    """The keyed placeholder as redaction writes it: ``<TYPE_`` and 16 hex
    digits (``DataSanitizer._hashed_placeholder``, ``redaction.py``, whose
    key needs a key service; the digest here is unkeyed, the shape the same)."""
    digest = hashlib.sha256(value.encode()).hexdigest()[:16]
    return f"<{span.entity_type}_{digest}>"


def marker(span, _value: str) -> str:
    return f"[REDACTED:{span.entity_type.lower()}]"


def bare(_span, _value: str) -> str:
    """The shape ``_redacted_cut`` (``extractors/utils.py``) and the config
    extractor write."""
    return "[REDACTED]"


def failing_shapes(
    text: str, patterns, redact_spans: Callable, shapes=(placeholder, marker, bare)
) -> List[str]:
    """The sorted names of the replace shapes whose second pass changes the
    first pass's output; empty: idempotent."""
    failing = []
    for replace in shapes:
        once = redact_spans(text, patterns, replace)
        if redact_spans(once, patterns, replace) != once:
            failing.append(replace.__name__)
    return sorted(failing)


_CLOSERS = "\"',;.)]}"
_OPENERS = "\"'[{("


def occurrences(text: str, parts: Sequence[str]) -> Set[int]:
    """Every character of every occurrence of each of ``parts``."""
    at: Set[int] = set()
    for part in parts:
        start = text.find(part)
        while start != -1:
            at.update(range(start, start + len(part)))
            start = text.find(part, start + 1)
    return at


_QUOTES = "\"'"
#: What may follow a value's closing quote inside its span (#3289).
_TAIL = ",;)]}"


def _escapes_before(text: str, at: int) -> int:
    """The backslashes directly before ``text[at]``."""
    start = at
    while start > 0 and text[start - 1] == "\\":
        start -= 1
    return at - start


def _opener(text: str, span) -> tuple[int, int] | None:
    """``(index, E)``: the quote that opens ``span``'s value and the
    backslashes before it. That is the quote directly before the span, else
    the first quote of the span's leading run of ``[{(`` and backslash runs
    that a quote follows. None when there is no such quote."""
    if span.start > 0 and text[span.start - 1] in _QUOTES:
        return span.start - 1, _escapes_before(text, span.start - 1)
    at = span.start
    while at < span.end:
        if text[at] in _QUOTES:
            return at, _escapes_before(text, at)
        run = at
        while run < span.end and text[run] == "\\":
            run += 1
        if text[at] in "[{(":
            at += 1
        elif run > at and run < span.end and text[run] in _QUOTES:
            at = run
        else:
            return None
    return None


def _mirrors(text: str, at: int, quote: str, escapes: int) -> bool:
    """Whether ``text[at]`` is ``quote`` with E backslashes before it, after
    whole value backslashes (2(E+1) characters each)."""
    run = _escapes_before(text, at)
    return (
        text[at] == quote
        and run >= escapes
        and (run - escapes) % (2 * (escapes + 1)) == 0
    )


def _closer_start(text: str, span, at: int, escapes: int) -> int | None:
    """Where the mirror of the opener at ``at`` starts, when ``span`` ends at
    it and a tail of ``,;)]}`` and escaped controls; else None. The mirror
    must pair with the opener (an even count of mirrors between them: a
    quoted key's own closing quote is one, its value's opening quote
    another), and no mirror stands directly beside it (a doubled quote,
    ``\\"\\"``, is the value's own).

    The mirror is the opener's quote with E backslashes before it, after
    whole value backslashes: a quoted value writes its own backslash as
    ``\\\\`` at depth 0 and each JSON encoding doubles every backslash, so
    at depth d, E is 2^d - 1 and a value backslash is 2(E+1) characters. An
    escaped control is ``n``, ``r`` or ``t`` after a backslash run of any
    count: once the mirror is the value's closer, the tail lies after it.
    Nothing before the mirror is taken."""
    quote, end = text[at], span.end
    while end > max(at + 1, span.start):
        run = _escapes_before(text, end - 1)
        if text[end - 1] == quote and run >= escapes:
            if not _mirrors(text, end - 1, quote, escapes):
                return None
            close = end - 1 - escapes
            between = range(at + 1, close)
            if sum(_mirrors(text, i, quote, escapes) for i in between) % 2:
                return None
            after = end + escapes
            if text[close - 1] == quote and _mirrors(text, close - 1, quote, escapes):
                return None  # a doubled quote (``\\"\\"``) is the value's own
            if after < len(text) and _mirrors(text, after, quote, escapes):
                return None
            return close
        if text[end - 1] in _TAIL:
            end -= 1
        elif text[end - 1] in "nrt" and run:
            end -= 1 + run
        else:
            return None
    return None


def edge_delimiters(text: str, spans: Sequence) -> Set[int]:
    """Characters at the edges of ``spans``: the run of quotes and closing
    punctuation that ends a span, and the run of quotes, ``[``, ``{``, ``(``
    and a ``\\`` directly before a quote that starts one.

    Escaped closers (#3289): where a span's value opens at a quote escaped
    E times, E being the count of a JSON depth of at least one (2^d - 1),
    the opener's whole escape and the mirrored closer at the span's end
    with its tail (``_closer_start``) are edges too, within the span only.
    The rule reads a span's first quote as its opener, so it is unguarded on
    a span that starts inside its value: there it can excuse that value's
    own escaped quote. Named limits, each a loss left for a person to read,
    never one excused:

    - L1: a span that starts before its opener (at the key) mirrors nothing;
    - L2: in a value wrapped in the other quote (``'\\"a\\"'``), the outer
      quote is the opener and the inner escaped quotes are content;
    - L3: an unquoted value has no opener, so its escaped closing quote is
      not mirrored, since it may be the value's own;
    - L4: the closing run of a nested document, whose outer levels close with
      fewer escapes after the mirror (``\\\\\\"x\\\\\\"\\"}\\n"``), is no tail;
    - L5: an unescaped opener proves no depth (a single quote at any depth,
      a double quote in raw text), so its value is read as main reads it: a
      value's own quote there (``\\\\'``, ``''``) cannot be told from its
      closer;
    - an escape count that is no JSON depth (``\\\\"``, ``\\\\'``) is not
      mirrored."""
    edges: Set[int] = set()
    for span in spans:
        end = span.end
        while end > span.start and text[end - 1] in _CLOSERS:
            end -= 1
            edges.add(end)
        start = span.start
        while start < end and (
            text[start] in _OPENERS
            or text[start] == "\\"
            and text[start + 1 : start + 2] in ('"', "'")
        ):
            edges.add(start)
            start += 1
        opened = _opener(text, span)
        if opened is None or not opened[1] or opened[1] & (opened[1] + 1):
            continue
        at, escapes = opened
        edges.update(range(max(at - escapes, span.start), at + 1))
        close = _closer_start(text, span, at, escapes)
        if close is not None:
            edges.update(range(close, span.end))
    return edges


#: A quote that closes a value, escaped or not (#3272's quote forms included).
_CLOSE = re.compile(r"""\\*["'\u201d\u2019]""")
#: A span that ends at a closing quote, closing punctuation after it.
_ENDS_CLOSED = re.compile(r"""["'\u201d\u2019][,;.)\]}]*\Z""")
#: A quote that opens one, with its `$` (ANSI-C) or escapes.
_OPEN = re.compile(r"""(?:\$|\\*)["'\u201c\u2018]\Z""")
#: A JSON member literal after a quoted key's `":` or `": `, as the grammar's
#: ``_MEMBER_LITERAL`` reads it (its literals, a placeholder, `<>`, `X`) and
#: ends its member (`,"`, or a closing `}`/`]` then a blank, `,` or the end),
#: at any escape depth: in an escaped literal (`\"password\":true,\"x\"`)
#: the grammar reads it decoded, where `,\"` is `,"` and `}\"` is the end.
_MEMBER_LITERAL = re.compile(
    r"""(?:(?<=":)|(?<=": ))(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"""
    rf"""|{_PLACEHOLDER}|<>|X)"""
    r"""(?=[ \t]*(?:,[ \t]*\\*"|[}\]]+(?:[\s,]|\\+"|\Z)))"""
)


def closed_value_loss(text: str, old: Sequence, new: Sequence) -> Set[int]:
    """Characters ``old`` (main's spans) covers that a reading (``new``)
    leaves in clear because it reads a value as closed (#3272): a closed
    span's delimiters, the quote that opens it and the run of quotes and
    closing punctuation after its closing quote (or after the span, where it
    ends at one and closing punctuation); what a span of main's that covers
    that close read past it (``"a b", "next=`` ...), where it starts at or
    before the reading or at or after its close (one that starts inside the
    reading is another key's value in the string, and is not excused); and
    a span of main's that starts at a
    JSON member literal (``true,"token":null}``), which is the value alone.
    A closed value the reading exempts has no span, so its close is not
    located and main's run past it is not excused: such a row fails the bar."""
    lost = covered(old) - covered(new)
    found: Set[int] = set()
    for span in new:
        before = _OPEN.search(text, max(0, span.start - 8), span.start)
        if before:
            found.update(range(before.start(), span.start))
        if not (_CLOSE.match(text, span.end) or _ENDS_CLOSED.search(text, 0, span.end)):
            continue
        end = span.end
        while end < len(text) and text[end] in _CLOSERS + "\\`\u201d\u2019":
            end += 1
        found.update(range(span.end, end))
        for wide in old:
            inside = span.start < wide.start < span.end
            if wide.start <= span.end < wide.end and not inside:
                found.update(range(span.end, wide.end))
    for wide in old:
        if _MEMBER_LITERAL.match(text, wide.start):
            found.update(range(wide.start, wide.end))
    return found & lost


def unclosed_quote_loss(text: str, old: Sequence, new: Sequence) -> Set[int]:
    """Characters of a span of ``old`` (main's) glued after ``-p`` whose line
    holds a quote left unclosed before it, that ``new`` leaves in clear,
    where earlier on that line a span of main's holds a quote ``new`` leaves
    in clear, of the kind the line leaves unpaired: the ``-p`` reader reads
    nothing after an unclosed quote (its named limit, #3355), and main read it
    only because its run had swallowed a closed value's quote (ruling 7). A quote no span of main's held (an
    apostrophe, `don't run mysql -pS3cret`) excuses nothing."""
    lost = covered(old) - covered(new)
    found: Set[int] = set()
    for wide in old:
        if not text.endswith("-p", 0, wide.start):
            continue
        start = text.rfind("\n", 0, wide.start) + 1
        line = text[start : wide.start]
        unpaired = [quote for quote in "\"'" if line.count(quote) % 2]
        if not unpaired:
            continue
        if any(
            text[i] in unpaired and i in lost
            for span in old
            if start <= span.start and span.end <= wide.start
            for i in range(span.start, span.end)
        ):
            found.update(range(wide.start, wide.end))
    return found & lost


def excusable(text: str, spans: Sequence, secrets: Sequence[str]) -> Set[int]:
    """Characters of ``spans`` (main's) a reading may leave in clear: edge
    delimiters outside every ``secrets`` occurrence, on a marked row only.
    An unmarked text gets no excuse: nothing says which characters are
    secret."""
    if not secrets:
        return set()
    return edge_delimiters(text, spans) - occurrences(text, secrets)
