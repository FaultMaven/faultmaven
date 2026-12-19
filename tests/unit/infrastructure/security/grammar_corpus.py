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
    # #3180: lists over lines, no MySQL client among their items.
    Row("        command:\n        - /bin/sh\n        - -c\n        - pg_isready -U app -p 5432\n",
        (), _K),
    Row("        args:\n        - --port=8080\n        - -p\n        - " + Q + "9090" + Q + "\n", (), _K),
    Row('        "args": [\n            "--port=8080",\n            "-p",\n'
        '            "9090"\n        ],', (), _KJ),
    Row('            "Cmd": [\n                "nginx",\n                "-g",\n'
        '                "daemon off;"\n            ],', (), _DI),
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
        ("fake-db-pass-02",), _K),
    Row("data:\n  API_TOKEN: fake-api-token-03", ("fake-api-token-03",), _K),
    Row('"data": {"password": ' + Q + B64 + Q + "}", (B64,), _KJ),
    Row('{"name": "API_KEY", "value": ' + Q + "fake-api-key-04" + Q + "}",
        ("fake-api-key-04",), _KJ),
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
    # #3508: a YAML plain scalar is read to its end, in block and flow form.
    Row("environment:\n  DB_PASSWORD: correct horse battery\n  LOG_LEVEL: info\n",
        ("correct horse battery",), _DC, clear=("info",)),
    Row("env:\n- name: MYSQL_ROOT_PASSWORD\n  value: p w\n", ("p w",), _K),
    Row("{env: [{name: MYSQL_ROOT_PASSWORD, value: p w}]}", ("p w",), _K),
    Row("    healthcheck:\n      test: [" + Q + "CMD-SHELL" + Q + ", " + Q
        + "REDISCLI_AUTH=fake-redis-pass-46 redis-cli ping" + Q + "]",
        ("fake-redis-pass-46",), _DC),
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
    # #3473: a member literal glued to its member's end; a pass's mark there
    # is the value alone, so a second pass leaves `},status=401` in clear.
    Row('level=warn msg="auth rejected" body={"user":"bob","password":84726193},status=401',
        ("84726193",), _LF, clear=("status=401",)),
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
    # #3180: a MySQL client's list over lines, in the _K, _KJ and _DI sources.
    Row("    livenessProbe:\n      exec:\n        command:\n        - mysqladmin\n        - ping\n"
        "        - -uroot\n        - -pFakeRootPw43\n", ("FakeRootPw43",), _K),
    Row('            "command": [\n                "mysqladmin",\n                "ping",\n'
        '                "-uroot",\n                "-pFakeRootPw44"\n            ],',
        ("FakeRootPw44",), _KJ),
    Row('            "Healthcheck": {\n                "Test": [\n                    "CMD",\n'
        '                    "mysqladmin",\n                    "ping",\n                    "-h",\n'
        '                    "localhost",\n                    "-pFakeRootPw45"\n                ],',
        ("FakeRootPw45",), _DI),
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
    # #3496: a quote its line leaves unpaired, beside or after the value.
    Row("mysqldump -h db.internal -u backup -pFakeBackupPw46 orders > orders.sql"
        "  # don't run on the primary", ("FakeBackupPw46",), _SH),
    Row("I can't log in, I ran mysql -h db -u app -pFakeAppPw47 shop and got ERROR 1045",
        ("FakeAppPw47",), _TXT),
    Row('{"level":"error","msg":"connect failed","password":' + Q + "fake-pass-48" + Q
        + ',"stack":"Traceback (most recent call la', ("fake-pass-48",), _LOG),
    Row('2026-12-19T10:01:02.123456789Z {"level":"error","db_password":' + Q
        + "fake-db-pass-49" + Q + ',"msg":"connect fai', ("fake-db-pass-49",),
        "kubectl logs --timestamps"),
    Row('api-1  | {"level":"error","password":' + Q + "fake-pass-50" + Q
        + ',"msg":"dial tcp 10.0.0.5:5432: connect: connection ref', ("fake-pass-50",),
        "docker compose logs"),
    Row("DB_PASSWORD=fake'db-pass-51", ("fake'db-pass-51",), _ENV),
    Row("spring.datasource.password=fake'db-pass-52", ("fake'db-pass-52",), _SP),
    Row("[client]\nuser = root\npassword = fake'ini-pass-59\n", ("fake'ini-pass-59",),
        "my.cnf"),
    Row('mysql -uroot -pFakeRootPw53 -e "select id\nfrom users"', ("FakeRootPw53",), _SH),
    Row("I can't log in, ran mysql -uroot -p'FakeRootPw54' orders and got 1045",
        ("FakeRootPw54",), _TXT),
    Row("[2026-12-19 10:01:02] INFO workers' config: password=fake-pass-55",
        ("fake-pass-55",), "plain-text log"),
    Row("ran it on the admins' host with mysql -h db -u app -pFakeAppPw56 shop",
        ("FakeAppPw56",), _TXT),
    Row("'cause it fails: mysql -uroot -pFakeRootPw57", ("FakeRootPw57",), _TXT),
    Row("connecting to postgres://app:" + "fake-pw58'@db:5432/shop fails", ("fake-pw58'",),
        _TXT),
    # PR #3497's review and ruling: quotes no reader's region pairs, a cut line.
    Row("I got the 'can't connect' error so I ran mysql -uroot -pFakeRootPw60 prod", ("FakeRootPw60",), _TXT),
    Row("tell 'em to run mysql -uroot -pFakeRootPw61 prod first", ("FakeRootPw61",), _TXT),
    Row('mysql -uroot -pFakeRootPw62" && echo done', ("FakeRootPw62",), _SH),
    Row("\x1b[33mWARN\x1b[0m: tell 'em to rotate, password=fake-pass-63", ("fake-pass-63",), "terminal capture"),
    Row('$ mysql -e "select 1\n> from t" --password=FakeRootPw64 db\n' "$ git commit -m 'wip", ("FakeRootPw64",), "terminal capture"),
    Row("2026-12-19 WARN user=bob' login failed password=fake-pass-65", ("fake-pass-65",), "plain-text log"),
    Row("time=2026-12-19T10:01:02Z level=info bin=mysql args=" + Q + "-uroot -pFakeRootPw66 -e select 1 from du", ("FakeRootPw66",), _LF),
    Row("api-1  | level=info bin=mysql args=" + Q + "-uroot -pFakeRootPw67 -e sel", ("FakeRootPw67",), "docker compose logs"),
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


def edge_delimiters(text: str, spans: Sequence) -> Set[int]:
    """Characters at the edges of ``spans``: the run of quotes and closing
    punctuation that ends a span, and the run of quotes, ``[``, ``{``, ``(``
    and a ``\\`` directly before a quote that starts one.

    Named limit (#3289): an escaped closing quote (``\\"``, and a JSON
    ``\\n`` after it) is not an edge. Where this set is the whole excuse, a
    reading that leaves one in clear is charged with a lost character: on
    ``grammar_bar diff --stored`` text that fails ``diff``; on the fuzz it
    is printed and fails nothing. On a corpus row ``closed_value_loss``
    excuses a reading that ends at an escaped closing quote; a loss it does
    not excuse can be named with ``grammar_bar capture --accept-loss`` so
    ``capture`` writes the baseline, but ``diff`` still fails on it and the
    PR states it. Three rules that mirrored the opener's escape onto a
    closer were measured (#3294's delta, #3375, #3376), and each read a
    value's own quote as its closer in some grammar (an escaped, doubled or
    backtick-escaped quote, or a quoted key's)."""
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


def excusable(text: str, spans: Sequence, secrets: Sequence[str]) -> Set[int]:
    """Characters of ``spans`` (main's) a reading may leave in clear: edge
    delimiters outside every ``secrets`` occurrence, on a marked row only.
    An unmarked text gets no excuse: nothing says which characters are
    secret."""
    if not secrets:
        return set()
    return edge_delimiters(text, spans) - occurrences(text, secrets)
