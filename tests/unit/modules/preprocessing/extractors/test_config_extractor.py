"""
Tests for StructuredConfigExtractor.

The secrets are the finder's, read in the file as written; these tests hold what
the extractor adds: a stand-in per secret, one parse, and what prints and counts.
"""

import dataclasses
import json
import random

import pytest
import tomli
import yaml

from faultmaven.container.providers.infrastructure import create_extractors
from faultmaven.infrastructure.security.secrets import reading
from faultmaven.modules.preprocessing import preprocessing_service as ps
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.extractors import config_extractor
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
    _StandIns,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]


class TestConfigExtractor:
    @pytest.fixture
    def extractor(self):
        return StructuredConfigExtractor()

    def test_properties(self, extractor):
        assert extractor.strategy_name == "direct"
        assert extractor.llm_calls_used == 0

    # --- Secret redaction (regex first-pass) ---

    def test_password_key_redacted(self, extractor):
        """Keys matching 'password' are redacted."""
        config = json.dumps({"database": {"password": "mysecret", "host": "localhost"}})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "mysecret" not in result.file_extract
        assert "localhost" in result.file_extract

    def test_api_key_value_redacted(self, extractor):
        """Long alphanumeric values (>= 20 chars) are redacted by regex."""
        config = json.dumps({"token": "abcdefghijklmnopqrstuvwxyz", "public": "key"})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract

    def test_sk_key_value_redacted(self, extractor):
        """OpenAI-style sk-... keys are redacted by regex."""
        config = json.dumps({"api_key": "sk-abcdefghijklmnopq", "public": "key"})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract

    def test_short_value_not_redacted(self, extractor):
        """Short values (< 16 chars) should NOT be redacted by value check."""
        config = json.dumps({"log_level": "debug", "timeout": "30"})
        result = extractor.extract(config)
        assert "debug" in result.file_extract
        assert "30" in result.file_extract

    def test_hostname_not_redacted(self, extractor):
        """Hostnames should NOT be redacted (not matching secret patterns)."""
        config = json.dumps({"hostname": "my-server.example.com"})
        result = extractor.extract(config)
        assert result.file_extract.splitlines() == ["hostname: my-server.example.com"]

    # --- Config format parsing ---

    def test_json_config(self, extractor):
        """JSON config parsed and formatted."""
        config = json.dumps({"server": {"port": 8080, "host": "0.0.0.0"}})
        result = extractor.extract(config)
        assert "port" in result.file_extract
        assert "8080" in result.file_extract

    def test_env_file(self, extractor):
        """Key=value .env format parsed."""
        content = """
DATABASE_HOST=localhost
DATABASE_PORT=5432
API_KEY=sk-verylongsecretkey123456789
LOG_LEVEL=info
"""
        result = extractor.extract(content)
        assert "localhost" in result.file_extract
        assert "[REDACTED]" in result.file_extract  # API_KEY key matches secret pattern
        assert "info" in result.file_extract

    def test_ini_sections(self, extractor):
        """INI format with sections parsed."""
        content = """
[database]
host=localhost
port=5432

[logging]
level=debug
"""
        result = extractor.extract(content)
        assert "database" in result.file_extract
        assert "localhost" in result.file_extract
        assert "debug" in result.file_extract

    def test_toml_sections_parsed_as_toml(self, extractor):
        """Multi-section TOML parses structurally (#2773)."""
        content = """
[server]
host = "0.0.0.0"
port = 8080

[database]
url = "postgres://db"
pool = { min = 1, max = 10 }
"""
        result = extractor.extract(content)
        assert result.file_meta["format"] == "toml"
        # server, host, port, database, url, pool, min, max
        assert result.file_meta["total_keys"] == 8

    def test_toml_1_1_inline_table_parsed_and_redacted(self, extractor):
        """TOML 1.1 (a multi-line inline table with a trailing comma) parses as
        TOML and its secret is redacted (#2773). Python 3.11's tomllib reads
        TOML 1.0 only; there the line fallback leaves the key in clear."""
        secret = "sk-abcdefghijklmnopqrstuvwx1234567890"
        content = f"""
[provider]
name = "openai"
client = {{
    kind = "api",
    value = "{secret}",
}}
"""
        result = extractor.extract(content)
        assert result.file_meta["format"] == "toml"
        assert secret not in result.file_extract
        assert "[REDACTED]" in result.file_extract

    def test_toml_integer_past_digit_limit_falls_back_redacted(self, extractor):
        """tomli refuses an integer past CPython's 4300-digit limit with a
        ValueError; the extractor falls back and still redacts (#2773)."""
        content = '[db]\npassword = "hunter2hunter2"\nseed = ' + "1" * 4400 + "\n"
        result = extractor.extract(content)
        assert result.file_meta["format"] != "toml"
        assert "hunter2hunter2" not in result.file_extract
        assert "[REDACTED]" in result.file_extract

    def test_toml_nesting_past_limit_falls_back(self, extractor):
        """An inline array nested 500 deep reads as not TOML, whether or not
        the installed tomli refuses it itself (only 2.5+ does); the extractor
        falls back instead of raising (#2773)."""
        content = "deep = " + "[" * 500 + "]" * 500 + "\n"
        result = extractor.extract(content)
        assert result.file_meta["format"] != "toml"

    def test_json_nesting_past_limit_falls_back(self, extractor):
        """json.loads accepts 600 levels, which the extractor's recursive
        walkers cannot; it reads as not JSON instead of raising."""
        content = '{"a": ' * 600 + "1" + "}" * 600
        result = extractor.extract(content)
        assert result.file_meta["format"] != "json"

    def test_yaml_self_reference_falls_back(self, extractor):
        """SafeLoader builds a list that contains itself; it reads as not
        YAML instead of recursing without end."""
        result = extractor.extract("loop: &a [*a]\n")
        assert result.file_meta["format"] != "yaml"

    def test_yaml_alias_fan_out_falls_back(self, extractor):
        """Each level a list of ten aliases to the one before: 10^5 nodes from
        a few hundred characters, which every walker would expand again. It
        reads as not YAML instead (the guard stops at the source's length)."""
        lines = ["a0: &a0 [x]"]
        for level in range(1, 6):
            refs = ", ".join([f"*a{level - 1}"] * 10)
            lines.append(f"a{level}: &a{level} [{refs}]")
        content = "\n".join(lines) + "\n"
        result = extractor.extract(content)
        assert result.file_meta["format"] != "yaml"

    def test_yaml_anchors_and_merge_keys_still_parse(self, extractor):
        """Anchors as configs use them (shared defaults merged into services)
        stay well inside the guard."""
        content = (
            "x-defaults: &defaults\n"
            "  restart: always\n"
            "  logging: {driver: json-file}\n"
            "services:\n"
            "  api:\n"
            "    <<: *defaults\n"
            "    image: api:1\n"
            "  worker:\n"
            "    <<: *defaults\n"
            "    image: worker:1\n"
            "    ports: &ports [8080, 8443]\n"
            "  proxy:\n"
            "    ports: *ports\n"
        )
        result = extractor.extract(content)
        assert result.file_meta["format"] == "yaml"
        assert "restart" in result.file_extract

    @pytest.mark.parametrize("line", ["password: !!bool yes", "a: !!bool maybe"])
    def test_a_boolean_yaml_refuses_falls_to_the_next_parser(self, extractor, line):
        """PyYAML raises ``KeyError`` for a ``!!bool`` that is no boolean word,
        a stand-in included."""
        result = extractor.extract(f"{line}\nport: 1\n")
        assert (
            "port" in result.file_extract
            and "redacted_" not in result.file_extract.lower()
        )

    def test_nesting_at_limit_parses(self, extractor):
        """Nesting up to the limit still parses structurally."""
        content = '{"a": ' * 99 + "[1]" + "}" * 99
        result = extractor.extract(content)
        assert result.file_meta["format"] == "json"

    # --- False-positive prevention (tightened key patterns) ---

    def test_auth_type_not_redacted(self, extractor):
        """AUTH_TYPE is a mode selector, not a secret."""
        config = json.dumps({"AUTH_TYPE": "bearer"})
        result = extractor.extract(config)
        assert "bearer" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_auth_method_not_redacted(self, extractor):
        """auth_method describes auth approach, not a credential."""
        config = json.dumps({"auth_method": "oauth2"})
        result = extractor.extract(config)
        assert "oauth2" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_authentication_mode_not_redacted(self, extractor):
        """authentication_mode is config metadata, not a secret."""
        config = json.dumps({"authentication_mode": "saml"})
        result = extractor.extract(config)
        assert "saml" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_oauth_redirect_uri_not_redacted(self, extractor):
        """oauth_redirect_uri is a URL, not a secret."""
        config = json.dumps({"oauth_redirect_uri": "https://app.example.com/callback"})
        result = extractor.extract(config)
        assert "https://app.example.com/callback" in result.file_extract

    def test_token_type_not_redacted(self, extractor):
        """token_type describes the kind of token, not a credential."""
        config = json.dumps({"token_type": "bearer"})
        result = extractor.extract(config)
        assert "bearer" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_token_expiry_not_redacted(self, extractor):
        """token_expiry is a numeric setting, not a secret."""
        config = json.dumps({"token_expiry": "3600"})
        result = extractor.extract(config)
        assert "3600" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_keycloak_url_not_redacted(self, extractor):
        """keycloak_url is a service URL, not a secret."""
        config = json.dumps({"keycloak_url": "https://keycloak.example.com"})
        result = extractor.extract(config)
        assert result.file_extract.splitlines() == [
            "keycloak_url: https://keycloak.example.com"
        ]

    def test_key_format_not_redacted(self, extractor):
        """key_format describes a format, not a credential."""
        config = json.dumps({"key_format": "pem"})
        result = extractor.extract(config)
        assert "pem" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    # --- Non-secret value bypass ---

    def test_require_password_boolean_not_redacted(self, extractor):
        """require_password=true is a boolean flag, not a credential."""
        config = json.dumps({"require_password": "true"})
        result = extractor.extract(config)
        assert "true" in result.file_extract
        assert "[REDACTED]" not in result.file_extract

    def test_token_with_bearer_enum_is_redacted(self, extractor):
        """A word under a token's key is its value (#3174)."""
        config = json.dumps({"token": "bearer"})
        result = extractor.extract(config)
        assert "bearer" not in result.file_extract

    def test_secret_key_with_real_value_still_redacted(self, extractor):
        """require_password with an actual password value is still redacted."""
        config = json.dumps({"require_password": "hunter2isMyPass", "public": "key"})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "hunter2isMyPass" not in result.file_extract

    # --- Regression: real secrets still redacted ---

    def test_client_secret_redacted(self, extractor):
        """client_secret contains an actual secret value."""
        config = json.dumps({"client_secret": "s3cr3t-v4lu3-h3r3", "public": "key"})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "s3cr3t-v4lu3-h3r3" not in result.file_extract

    def test_nested_auth_token_redacted(self, extractor):
        """Nested auth.auth_token should still be redacted."""
        config = json.dumps(
            {"auth": {"auth_token": "mytoken12345678", "public": "key"}}
        )
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "mytoken12345678" not in result.file_extract

    def test_database_password_nested_redacted(self, extractor):
        """database.password still redacted with dotted path."""
        config = json.dumps({"database": {"password": "dbpass123"}})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "dbpass123" not in result.file_extract

    def test_signing_key_redacted(self, extractor):
        """signing_key is a secret-holding key."""
        config = json.dumps({"signing_key": "supersecretkey12345", "public": "key"})
        result = extractor.extract(config)
        assert "[REDACTED]" in result.file_extract
        assert "supersecretkey12345" not in result.file_extract

    def test_access_key_env_redacted(self, extractor):
        """AWS access key in .env format still redacted."""
        content = "AWS_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE\nPUBLIC_KEY=123"
        result = extractor.extract(content)
        assert "[REDACTED]" in result.file_extract

    def test_a_config_of_secrets_only_prints_its_keys(self, extractor):
        config = json.dumps({"client_secret": "s3cr3t-v4lu3-h3r3"})
        result = extractor.extract(config)
        assert result.file_extract == "client_secret: [REDACTED]"


# --- #3174: a secret under a key that names none ---

JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n"
    "VTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u+qKhbwKfBstIs+bMY2Zkp18gnTxK\n"
    "-----END RSA PRIVATE KEY-----\n"
)
PEM_YAML = "tls:\n  key: |\n" + "".join(f"    {line}\n" for line in PEM.splitlines())


def _extract(content: str):
    return StructuredConfigExtractor().extract(content)


def _every_field(result) -> str:
    return (
        result.file_extract + (result.search_map or "") + json.dumps(result.file_meta)
    )


@pytest.mark.parametrize(
    ("content", "secret", "shown"),
    [
        (
            {"tls": {"key": PEM}},
            "MIIEowIBAAKCAQEAu1SU1",
            "  key: [REDACTED]",
        ),
        (PEM_YAML + "host: db\n", "MIIEowIBAAKCAQEAu1SU1", "  key: [REDACTED]"),
        (
            {"dsn": "postgres://app:Sup3rS3cret@db.example.com:5432/app"},
            "Sup3rS3cret",
            "dsn: postgres://app:[REDACTED]@db.example.com:5432/app",
        ),
        (
            {"mirror": "https://deploy:hunter2pass@registry.example.com/v2"},
            "hunter2pass",
            "mirror: https://deploy:[REDACTED]@registry.example.com/v2",
        ),
        (
            {"ci": "ghp_0000EXAMPLE0000EXAMPLE0000EXAMPLE000"},
            "0000EXAMPLE0000EXAMPLE",
            "ci: [REDACTED]",
        ),
        (
            {"hook": "xoxb-0000-EXAMPLE-SLACK-TOKEN-AbCdEfGhIj"},
            "EXAMPLE-SLACK-TOKEN",
            "hook: [REDACTED]",
        ),
        ({"gl": "glpat-xxxxXXXXxxxxXXXXxxxx"}, "glpat-", "gl: [REDACTED]"),
        (
            {"llm": "sk-proj-aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789aBcDeFgHiJ"},
            "aBcDeFgHiJk",
            "llm: [REDACTED]",
        ),
        (
            {"llm": "pk-aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"},
            "aBcDeFgHiJk",
            "llm: [REDACTED]",
        ),
        (
            {"note": "rotated AKIAIOSFODNN7EXAMPLE today"},
            "AKIAIOSFODNN7EXAMPLE",
            "note: rotated [REDACTED] today",
        ),
        (
            {"run": "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"},
            "wJalrXUtnFEMI",
            "run: aws_secret_access_key = [REDACTED]",
        ),
        ({"token_header": JWT}, JWT[:24], "token_header: [REDACTED]"),
        (
            {"auth_header": "Bearer abcDEF123456.ghiJKL789"},
            "abcDEF123456",
            "auth_header: Bearer [REDACTED]",
        ),
        (
            {"authorization": "Basic dXNlcjpwYXNzd29yZA=="},
            "dXNlcjpwYXNz",
            "authorization: Basic [REDACTED]",
        ),
        (
            {"curl_header": "Authorization: Basic dXNlcjpwYXNzd29yZA=="},
            "dXNlcjpwYXNz",
            "curl_header: Authorization: Basic [REDACTED]",
        ),
        (
            {"ref": "k8s-secret-0123456789abcdef0123456789abcdef"},
            "0123456789abcdef0123",
            "ref: [REDACTED]",
        ),
        (
            {"note": "use apikey-0123456789abcdef0123456789abcdef now"},
            "0123456789abcdef0123",
            "note: use [REDACTED] now",
        ),
        ("PGPASSWORD=hunter2\nHOST=db\n", "hunter2", "PGPASSWORD: [REDACTED]"),
        ({"pwd": "hunter2"}, "hunter2", "pwd: [REDACTED]"),
        (
            {"clientSecret": "c1i3nt-s3cr3t"},
            "c1i3nt",
            "clientSecret: [REDACTED]",
        ),
        (
            {"githubToken": "abc-def-ghi"},
            "abc-def-ghi",
            "githubToken: [REDACTED]",
        ),
        (
            {"args": "--password=hunter2 --verbose"},
            "hunter2",
            "args: --password=[REDACTED]",
        ),
        (
            {"args": "--api-key=abc123short"},
            "abc123short",
            "args: --api-key=[REDACTED]",
        ),
    ],
    ids=[
        "pem_json_leaf",
        "pem_yaml_leaf",
        "database_url",
        "credential_url",
        "github",
        "slack",
        "gitlab",
        "sk_key",
        "pk_key",
        "aws_key_id_in_prose",
        "aws_secret_key",
        "jwt",
        "bearer",
        "basic_authorization_key",
        "basic_in_value",
        "k8s_secret",
        "api_key_hex",
        "keyed_password_compound",
        "keyed_pwd",
        "keyed_secret_camel",
        "keyed_token_camel",
        "keyed_password_flag",
        "keyed_api_key_flag",
    ],
)
def test_each_grammar_kind_is_redacted_under_a_key_that_names_no_secret(
    content, secret, shown
):
    if isinstance(content, dict):
        content = json.dumps({**content, "host": "db"})
    result = _extract(content)

    assert secret not in _every_field(result)
    assert shown in result.file_extract.split("\n")
    assert result.file_meta["secrets_redacted"] == 1


@pytest.mark.parametrize(
    ("content", "detected", "shown"),
    [
        (json.dumps({"app": {"token_header": JWT, "port": 8080}}), "json", "  "),
        (f"app:\n  token_header: {JWT}\n  port: 8080\n", "yaml", "  "),
        (f'[app]\ntoken_header = "{JWT}"\nport = 8080\n', "toml", "  "),
        (f"[app]\ntoken_header = {JWT}\nport = 8080\n", "key-value", "  "),
        (f"TOKEN_HEADER={JWT}\nPORT=8080\n", "key-value", "TOKEN_"),
        (f"export TOKEN={JWT}\nexport PORT=8080\n", "key-value", "export "),
        (f"TOKEN_HEADER={JWT}\nPORT=8080\nHOST=db\nready\n", "key-value", "TOKEN_"),
    ],
    ids=["json", "yaml", "toml", "ini", "env", "export", "key_value_fallback"],
)
def test_every_format_redacts_through_the_grammar(content, detected, shown):
    result = _extract(content)

    assert result.file_meta["format"] == detected
    assert JWT[:24] not in _every_field(result)
    assert any(
        line.startswith(shown) and line.endswith(": [REDACTED]")
        for line in result.file_extract.split("\n")
    )
    assert "8080" in result.file_extract


def test_export_token_is_redacted():
    result = _extract("export TOKEN=abc-def-ghi\nexport HOST=db\n")

    assert "abc-def-ghi" not in _every_field(result)
    assert result.file_extract == "export TOKEN: [REDACTED]\nexport HOST: db"
    assert result.file_meta["secrets_redacted"] == 1


@pytest.mark.parametrize("form", ["json", "export"])
@pytest.mark.parametrize(
    "key",
    [
        "credentials",
        "credential",
        "access_key",
        "private_key",
        "signing_key",
        "encryption_key",
    ],
)
def test_the_key_families_the_grammar_does_not_read_stay_redacted(key, form):
    """Pin 3: only the extractor's key rule reads these keys."""
    content = (
        json.dumps({key: "plainvalue1", "host": "db"})
        if form == "json"
        else f"export {key.upper()}=plainvalue1\nexport HOST=db\n"
    )
    result = _extract(content)

    assert "plainvalue1" not in _every_field(result)
    assert result.file_meta["secrets_redacted"] == 1


#: #3201: a secret-named key with a suffix, the issue's and stored ones, and
#: the words only the key rule reads, suffixed.
SUFFIXED_KEYS = [
    "password2", "password_2", "password-2", "PASSWORD2", "db_password2", "secret2",
    "token2", "api_key2", "apikey2", "password_old", "password_new", "password#2",
    "password[0]", "DB_PASSWORD_PROD", "secretId", "secret_id", "secret_value",
    "secret_access_key", "aws_secret_access_key", "credentials_2", "private_key_old",
    "signing_key2", "encryption_key_new", "access_key_prod",
    # The #3209 review: a boundary run, camel humps, the grammar's left
    # boundary (a word wherever it starts).
    "DB_PASSWORD__OLD", "SECRET__VALUE", "Jwt__Secret__Current", "password--old",
    "password_#2", "password-[0]", "passwordForTheProductionDatabases",
    "secretValueForProductionDatabase", "tokenForServiceAccountAuthentication",
    "db_access_key2", "db_access_key", "ssh_private_key2", "aws_access_key_old",
    "clientSecret", "clientSecretValue", "dbPassword2",
]  # fmt: skip
#: Read by the grammar alone: the key rule reads the segment after the last
#: `.` (`2`).
GRAMMAR_ONLY_KEYS = ["password.2"]
#: Keys left clear, each by a descriptive last segment (`privateKeySecretRef`
#: is stored); each entry of the key rule's own lists is needed by one.
DESCRIPTIVE_KEYS = {
    "privateKeySecretRef": "ca-key-pair",
    "privateKeySecretName": "ca-key-pair",
    "encryption_key_arn": "arn:aws:kms:us-east-1:123456789012:key/kms-1",
    "private_key_path": "/etc/ssl/private/server.key",
    "signing_key_file": "/etc/keys/signing.pem",
    "credentials_file": "/root/.aws/credentials",
    "credentials_path": "/var/run/secrets/gcp/key.json",
    "secret_id_ttl": "2160h",
    "secretIdTtl": "2160h",
    "secretKeyRef": "db-creds",
    "SecretName": "prod-db",
    "token_policies": "default",
    "token_type": "jwt",
    "password_mode": "bearer",
}


@pytest.mark.parametrize("form", ["json", "yaml", "key-value"])
@pytest.mark.parametrize("key", SUFFIXED_KEYS + GRAMMAR_ONLY_KEYS)
def test_a_secret_key_with_a_suffix_is_redacted(key, form):
    content = {
        "json": json.dumps({key: "Hunter2Secret99", "host": "db"}),
        "yaml": f"{key}: Hunter2Secret99\nhost: db\n",
        "key-value": f"{key}=Hunter2Secret99\nhost=db\n",
    }[form]
    result = _extract(content)

    assert "Hunter2Secret99" not in _every_field(result)
    assert result.file_meta["secrets_redacted"] == 1


@pytest.mark.parametrize(
    "key",
    [
        "clientSecret",
        "clientSecretValue",
        "dbPassword2",
        "DB_PWD2",
        "db_passphrase",
        "pwd",
        # The #3219 review: a run of `_`/`-` before the separator, and `.`
        # before a digit inside the last component.
        "PASSWORD__",
        "DB_PASSWORD__",
        "password--",
        "password2_",
        "token2-",
        "secretId_",
        "password.2",
    ],
)
def test_a_key_the_grammar_reads_by_its_name_masks_a_multi_word_value_whole(key):
    """The #3209 review: the grammar's value is one run (`correct`); the key
    rule reads the key as the grammar does (``key_suffix``, the one key
    predicate), so the whole value is masked."""
    result = _extract(json.dumps({key: "correct horse battery staple", "host": "db"}))

    assert result.file_extract == f"{key}: [REDACTED]\nhost: db"


@pytest.mark.parametrize(
    "key,value",
    [
        ("password2", "Password1="), ("token_2", "abctoken=123"),
        ("password_old", "Mypassword=1x"), ("api_key2", "k_api_key=1"),
        ("password_old", "xpassword=yes"), ("password_new", "Pa$$password="),
        ("password_old", "apassword:"), ("password_old", "password: hunter2"),
        ("token_2", "token: abc123xyz"), ("password_old", "hunter2password: x9"),
    ],
)  # fmt: skip
def test_a_suffixed_key_whose_value_holds_a_family_key_is_redacted_whole(key, value):
    """The #3209 delta: the outer key's value and the inner key's are one."""
    result = _extract(json.dumps({key: value, "host": "db"}))

    assert result.file_extract == f"{key}: [REDACTED]\nhost: db"


@pytest.mark.parametrize("key", ["PWD", "OLDPWD"])
def test_a_path_under_a_pwd_key_is_kept(key):
    """The #3209 delta: `pwd` is also the working directory."""
    result = _extract(json.dumps({key: "/home/app", "host": "db"}))

    assert result.file_extract == f"{key}: /home/app\nhost: db"


@pytest.mark.parametrize("key", sorted(DESCRIPTIVE_KEYS))
def test_a_key_with_a_descriptive_suffix_is_not_redacted(key):
    result = _extract(json.dumps({key: DESCRIPTIVE_KEYS[key]}))

    assert result.file_extract == f"{key}: {DESCRIPTIVE_KEYS[key]}"


def test_a_url_keeps_all_but_its_password():
    result = _extract(json.dumps({"dsn": "postgres://app:pw@db/app"}))

    assert result.file_extract == "dsn: postgres://app:[REDACTED]@db/app"
    assert result.file_meta["top_level_keys"] == "dsn"
    assert result.file_meta["secrets_redacted"] == 1


@pytest.mark.parametrize(
    ("line", "secret", "key"),
    [
        (
            "redis://app:hunter2pass@cache:6379/0?timeout=5",
            "hunter2pass",
            "redis://app:[REDACTED]@cache:6379/0?timeout",
        ),
        (
            "password: hunter2xyz # retries=3",
            "hunter2xyz",
            "password: [REDACTED] # retries",
        ),
    ],
    ids=["credential_url", "password"],
)
def test_a_secret_in_a_key_is_masked_where_the_key_prints(line, secret, key):
    """The key=value reading makes the text before the first ``=`` the key."""
    result = _extract(f"HOST=db\n{line}\nPORT=5432\n")

    assert secret not in _every_field(result)
    assert f"\n{key}: " in result.file_extract
    assert result.file_meta["top_level_keys"] == f"HOST, {key}, PORT"
    assert result.file_meta["secrets_redacted"] == 1


def test_an_int_leaf_meets_the_rules_as_its_text():
    result = _extract("password: 12345678\nport: 8080\n")

    assert result.file_extract == "password: [REDACTED]\nport: 8080"
    assert result.file_meta["secrets_redacted"] == 1


def test_a_list_leaf_is_read_under_its_key():
    """A list item is read under the key that holds the list."""
    result = _extract("password:\n  - hunter2a\n  - hunter2b\nport: 8080\n")

    assert (
        result.file_extract == "password:\n  - [REDACTED]\n  - [REDACTED]\nport: 8080"
    )
    assert result.file_meta["secrets_redacted"] == 2


def test_a_leaf_every_rule_reads_counts_once():
    """A secret two rules read is one, and so is one in a dropped line."""
    whole = _extract(json.dumps({"password": "abcDEF123456.ghiJKL789"}))
    both = _extract("Authorization: Bearer abcDEF123456.ghiJKL789==\nHOST=db\n")

    assert whole.file_meta["secrets_redacted"] == 1
    assert both.file_meta["secrets_redacted"] == 1


# --- #3174 review: what prints, what counts, what it costs ---

GH = "ghp_" + "0000EXAMPLE" * 3 + "000"
#: Two tokens that touch print as one mark.
TOUCHING = "AKIAIOSFODNN7EXAMPLE" + "xoxb-0000-EXAMPLE-SLACK-TOKEN-AbCdEfGhIj"


@pytest.mark.parametrize(
    ("content", "secret", "keys"),
    [
        (
            '[mirrors."https://deploy:hunter2pass@registry.example.com"]\nweight = 1\n',
            "hunter2pass",
            "mirrors",
        ),
        (
            json.dumps(
                {
                    "https://u:hunter2pass@h/a": True,
                    "https://u:hunter2pass@h/b": None,
                    "https://u:hunter2pass@h/c": [1],
                    "https://u:hunter2pass@h/d": {"e": 1},
                }
            ),
            "hunter2pass",
            ", ".join(f"https://u:[REDACTED]@h/{k}" for k in "abcd"),
        ),
        (
            f'[url "https://user:{GH}@github.com/"]\n\tinsteadOf = https://x/\n',
            "0000EXAMPLE",
            'url "https://user:[REDACTED]@github.com/"',
        ),
    ],
    ids=["toml_table_header", "every_value_type", "section_header"],
)
def test_every_key_is_read_whatever_its_value(content, secret, keys):
    result = _extract(content)

    assert secret not in _every_field(result)
    assert result.file_meta["top_level_keys"] == keys


@pytest.mark.parametrize(
    ("content", "shown"),
    [
        (
            "HOST=db\nredis://a:p1secret@h/0?x=1\nredis://a:p2secret@h/0?x=2\n",
            "HOST: db\nredis://a:[REDACTED]@h/0?x: 1\n"
            "redis://a:[REDACTED]@h/0?x#2: 2",
        ),
        (
            json.dumps({GH: "a", GH[:-1] + "1": "b", "region": "us-east-1"}),
            "[REDACTED]: a\n[REDACTED]#2: b\nregion: us-east-1",
        ),
    ],
    ids=["url_keys", "token_keys"],
)
def test_keys_masked_alike_both_print(content, shown):
    result = _extract(content)

    assert result.file_extract == shown
    assert result.file_meta["total_keys"] == 3
    assert result.file_meta["secrets_redacted"] == 2


def test_every_line_of_a_multi_line_secret_is_masked_and_it_counts_once():
    pem = PEM.splitlines()
    pem[2] = pem[2][:60] + "=" + pem[2][60:]  # a body line the reading takes as a pair
    pairs = [f"K{i}=v" for i in range(8)]
    result = _extract("\n".join(pairs + pem) + "\n")

    assert pem[2][:24] not in _every_field(result)
    block = "\n".join(f"line {n}: [REDACTED]" for n in range(9, 13))
    assert result.file_extract.startswith(
        f"Lines not read as key=value pairs (4):\n{block}\n\nK0: v\n"
    )
    assert result.file_meta["secrets_redacted"] == 1


def test_a_next_line_value_that_holds_an_equals_is_masked():
    pairs = [f"K{i}=v" for i in range(6)]
    result = _extract("\n".join(pairs + ["password:", "  hunter2=xyz"]) + "\n")

    assert "hunter2" not in _every_field(result)
    assert "line 8:   [REDACTED]\n" in result.file_extract


def test_a_scalar_of_any_type_is_read_as_written():
    result = _extract("password: 2024-01-01\nhost: db\n")

    assert result.file_extract == "password: [REDACTED]\nhost: db"


def test_a_secret_under_a_tag_its_stand_in_does_not_fit_is_unparsed():
    """A named limit: ``!!binary`` takes base64, so the file is stored whole, its
    secrets masked, instead of parsed."""
    result = _extract("password: !!binary aHVudGVyMg==\nhost: db\n")

    assert "unparsed" in result.file_meta
    assert "aHVudGVyMg" not in _every_field(result)


# --- aliases, every key type (#3185) ---


def _aliased_yaml(rng: random.Random) -> str:
    """A YAML document whose scalar and list anchors are aliased under other
    keys, lists of aliases nesting so that some pass main's node bound."""
    values = ["plain", GH, "postgres://u:pw@h/db", "token=abc", f'"{"w " * 40}"']
    lines, anchors = [], []
    for i in range(rng.randint(1, 4)):
        lines.append(f"a{i}: &a{i} {rng.choice(values)}")
        anchors.append(f"a{i}")
    for i in range(rng.randint(0, 4)):
        items = ", ".join(f"*{rng.choice(anchors)}" for _ in range(rng.randint(1, 12)))
        lines.append(f"l{i}: &l{i} [{items}]")
        anchors.append(f"l{i}")
    words = ["host", "password", "ca", "signing_key", "url", "x"]
    for i in range(rng.randint(1, 30)):
        lines.append(f"{rng.choice(words)}{i}: *{rng.choice(anchors)}")
    return "\n".join(lines) + "\n"


def test_aliased_documents_parse_or_say_so_and_print_no_secret():
    """300 generated documents whose secrets print again wherever an alias
    stands; some nest past the walk's bound."""
    rng = random.Random(3174)
    routes = set()
    for _ in range(300):
        result = _extract(_aliased_yaml(rng))
        routes.add("unparsed" in result.file_meta)
        shown = _every_field(result)
        assert "0000EXAMPLE" not in shown and "u:pw@" not in shown
        assert "token=abc" not in shown
    assert routes == {True, False}


@pytest.mark.parametrize(
    ("key", "shown"),
    [
        ("404", "404"),
        ("yes", "True"),
        ("~", "None"),
        ("2024-01-01", "2024-01-01"),
        ("1.5", "1.5"),
        ("0", "0"),
    ],
)
def test_a_key_of_any_type_prints_as_its_text(key, shown):
    """#3185: main raised on each. ``0`` holds a nested mapping."""
    value = "\n  a: 1\n  b: {c: 2}" if key == "0" else " not found"
    result = _extract(f"{key}:{value}\nsigning_key: hunter2xyz\n")

    assert result.file_meta["format"] == "yaml"
    assert result.file_extract.startswith(f"{shown}:")
    assert "signing_key: [REDACTED]" in result.file_extract
    assert "hunter2xyz" not in _every_field(result)
    assert result.file_meta["top_level_keys"] == f"{shown}, signing_key"


def test_keys_that_print_alike_both_print():
    result = _extract('yes: 1\n"True": 2\n')

    assert result.file_extract == "True: 1\nTrue#2: 2"


LONG_INT = "0x" + "f" * 6000


@pytest.mark.parametrize(
    ("content", "shown"),
    [
        (f"big: {LONG_INT}\n", f"\nbig: {LONG_INT}\n"),
        (f"big = {LONG_INT}\n", f"\nbig: {LONG_INT}\n"),
        (f"big: !!set\n  ? b\n  ? {LONG_INT}\n  ? a\n", f"\nbig:\n  - {LONG_INT}\n"),
        (f"big: !!omap\n  - k: {LONG_INT}\n", f"\n  [0]:\n    k: {LONG_INT}\n"),
        (
            f"big: !!omap\n  - k: {{a: [{LONG_INT}]}}\n",
            f"\n      a:\n        - {LONG_INT}\n",
        ),
    ],
    ids=["yaml", "toml", "yaml_set", "yaml_omap", "yaml_omap_deeper"],
)
def test_an_int_past_the_digit_limit_prints_as_hex(content, shown):
    """#3185: ``str`` refuses to print one."""
    toml = "=" in content
    if toml:  # a TOML table's keys come first
        result = _extract(f'host = "db"\nsigning_key = "hunter2xyz"\n{content}')
    else:
        result = _extract(f"host: db\n{content}signing_key: hunter2xyz\n")

    assert result.file_meta["format"] == ("toml" if toml else "yaml")
    assert shown in result.file_extract + "\n"
    assert "signing_key: [REDACTED]" in result.file_extract
    assert "hunter2xyz" not in _every_field(result)


def test_the_long_int_reaches_a_parsed_int_leaf():
    """The YAML spelling parses to an int (a decimal one would not parse)."""
    leaf = yaml.safe_load(f"big: {LONG_INT}\n")["big"]

    assert isinstance(leaf, int) and leaf.bit_length() == 24000


def test_a_set_prints_its_items_sorted():
    result = _extract("tags: !!set\n  ? b\n  ? 2\n  ? a\nhost: db\n")

    assert result.file_extract == "tags:\n  - 2\n  - a\n  - b\nhost: db"


@pytest.mark.parametrize(
    ("content", "shown"),
    [
        ("o: !!omap [{password: hunter2xyz}, {port: 1}]\n", "    password: [REDACTED]"),
        ("o: !!pairs [{api_token: tok-abc}]\n", "    api_token: [REDACTED]"),
        ("o: !!omap [{note: token=abc-def-ghi}]\n", "    note: token=[REDACTED]"),
        (f"o: !!omap [{{{GH}: 1}}]\n", "    [REDACTED]: 1"),
        ("s: !!set {AKIAIOSFODNN7EXAMPLE: null}\n", "  - [REDACTED]"),
    ],
    ids=["omap_key_rule", "pairs_key_rule", "omap_grammar", "omap_key", "set_token"],
)
def test_a_pair_is_read_as_an_entry_and_a_set_item_as_a_list_item(content, shown):
    result = _extract(f"{content}host: db\n")

    assert shown in result.file_extract.split("\n")
    assert not {"hunter2xyz", "tok-abc", "abc-def", "0000EXAMPLE", "AKIAIOS"} & set(
        _every_field(result).replace("[", " ").replace(":", " ").split()
    )


def test_a_repeated_key_past_the_digit_limit_is_reported():
    """Review 4: the report quoted the key with ``repr``, which raised."""
    result = _extract(f"? {LONG_INT}\n: 1\n? {LONG_INT}\n: 2\n")

    assert result.file_extract.startswith("[Repeated key 0xfff")
    assert result.file_meta["unparsed"].startswith("the key 0xfff")


def test_keys_masked_alike_take_the_next_free_suffix():
    """Review 1: keys masked alike take #2, #3, ... in order, skipping a
    suffix a literal key took."""
    keys = [GH, "[REDACTED]#3", GH, GH, GH]
    result = _extract(
        json.dumps({k[:-1] + str(i) if k == GH else k: i for i, k in enumerate(keys)})
    )

    assert result.file_extract.split("\n") == [
        "[REDACTED]: 0",
        "[REDACTED]#3: 1",
        "[REDACTED]#2: 2",
        "[REDACTED]#4: 3",
        "[REDACTED]#5: 4",
    ]


ARGUMENT_LISTS = {
    "json": '{"cmd": ["%s", "-uroot", "-pS3cret"], "host": "db"}',
    "yaml_flow": "cmd: [%s, -uroot, -pS3cret]\nhost: db\n",
    "yaml_block": "cmd:\n  - %s\n  - -uroot\n  - -pS3cret\nhost: db\n",
}


@pytest.mark.parametrize("spelling", sorted(ARGUMENT_LISTS))
def test_a_list_without_a_client_is_read_item_by_item(spelling):
    """Negative first: ``-p`` is a port or a flag on other tools."""
    result = _extract(ARGUMENT_LISTS[spelling] % "psql")

    assert "  - -pS3cret" in result.file_extract.split("\n")


@pytest.mark.parametrize("spelling", sorted(ARGUMENT_LISTS))
def test_a_mysql_password_in_an_argument_list_is_redacted(spelling):
    """Review 5: each item was read alone, so the grammar's argument-list rule
    (#3189), which needs the client and ``-p`` in one text, never read it."""
    result = _extract(ARGUMENT_LISTS[spelling] % "mysql")

    assert "S3cret" not in _every_field(result)
    assert "  - -p[REDACTED]" in result.file_extract.split("\n")
    assert "  - -uroot" in result.file_extract.split("\n")


# --- #3355: a second reading the budget refuses (#3392, review round 4) ------


@pytest.mark.parametrize(
    "content",
    [f"{GH}: 1\nb: 2\n", f"{GH}=1\nB=two words\nC=3\n"],
    ids=["yaml", "key_value"],
)
def test_a_secret_used_as_a_key_is_masked_wherever_the_key_prints(content):
    result = _extract(content)

    assert result.file_meta["format"] == ("yaml" if ": " in content else "key-value")
    assert "0000EXAMPLE" not in result.file_extract
    assert "0000EXAMPLE" not in result.file_meta["top_level_keys"]
    assert result.file_meta["top_level_keys"].startswith("[REDACTED], ")


@pytest.mark.parametrize(
    "content",
    [
        "root: &a !!omap [{k: *a}]\n",
        "a0: &a0 !!set {x: null}\n"
        + "".join(
            f"a{i}: &a{i} !!pairs [{', '.join([f'{{k: *a{i - 1}}}'] * 10)}]\n"
            for i in range(1, 7)
        ),
    ],
    ids=["self_reference", "fan_out"],
)
def test_aliases_inside_pairs_and_sets_are_bounded_as_in_a_list(content):
    """Delta 1-2: the node bound counts a pair's and a set's children, so
    these read as unparsed, as inside a list on main, instead of raising."""
    assert "unparsed" in _extract(content).file_meta


GITHUB_TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SECTION_NAMED_AS_A_KEY = (
    f"foo=bar\n[foo]\nx=1\nsigning_key=Zq8vT2mLk4Rw9xYb\ntoken={GITHUB_TOKEN}\n"
)


def _counts(meta: dict) -> tuple:
    return meta["total_keys"], meta["secrets_redacted"]


async def test_a_section_named_as_a_key_is_a_repeat_that_keeps_its_pairs():
    """#3193: a [section] whose name a top-level key already holds raised
    ``TypeError``, its first pair assigned into the key's string, and the
    upload took the error fallback. It is a repeat (#2791), stored on the
    unparsed route with a reason saying what happened; its pairs are counted
    as under a section whose name is its own, and its secret is
    stored masked."""
    ordinary = _extract(SECTION_NAMED_AS_A_KEY.replace("[foo]", "[bar]")).file_meta
    service = ps.PreprocessingService(
        classifier=DataClassifier(), **create_extractors()
    )

    extraction = await service._extract_with_timeout(
        StructuredConfigExtractor(), SECTION_NAMED_AS_A_KEY, "app.ini", principal="u1"
    )

    reason = (
        "the section [foo] is named as the key 'foo', "
        "and a key=value reading keeps only one value per key"
    )
    assert "error" not in extraction.metadata
    assert extraction.metadata["unparsed"] == reason
    meta = json.loads(extraction.metadata["extract_result_json"])["file_meta"]
    assert _counts(meta) == _counts(ordinary) == (5, 2)
    assert GITHUB_TOKEN not in extraction.content
    assert "token=[REDACTED]\n" in extraction.content


@pytest.mark.parametrize("after", ["", "x=1\n"], ids=["empty", "with-pairs"])
def test_a_section_named_as_a_key_leaves_the_keys_masks_in_place(after):
    """#3193 review: the header's pairs never overwrite the key's value."""
    key = "dsn=mysql -uroot -pHunter2Secret99 db\n"

    clashing = _extract(f"{key}[dsn]\n{after}")
    ordinary = _extract(f"{key}[other]\n{after}")

    assert "dsn: mysql -uroot -p[REDACTED] db" in clashing.file_extract
    assert "dsn: mysql -uroot -p[REDACTED] db" in ordinary.file_extract
    assert "Hunte" not in clashing.file_extract
    assert _counts(clashing.file_meta) == _counts(ordinary.file_meta)


def test_a_header_named_as_a_renamed_section_counts_its_own_pairs():
    """#3200 delta: a literal ``[foo#2]`` after ``[foo]`` was renamed merged
    into the renamed section, its pair overwriting the first."""
    content = (
        "foo=bar\n[foo]\nrun=mysql -pHunter2Secret99\n"
        "[foo#2]\nrun=mysql -pOther9Secret77\n"
    )

    clashing = _extract(content)
    ordinary = _extract(content.replace("[foo]", "[bar]"))

    assert _counts(clashing.file_meta) == _counts(ordinary.file_meta) == (5, 2)
    assert clashing.file_extract.count("run: mysql -p[REDACTED]") == 2
    assert "Hunter2" not in clashing.file_extract
    assert "Other9" not in clashing.file_extract


def test_a_renamed_section_a_key_took_back_is_renamed_again():
    """#3200 delta 2: a key under ``[]`` took the renamed section's name, and
    the clashing header, opened again, assigned into the key's string."""
    content = (
        "foo=1\n[foo]\na=mysql -pHunter2Secret99\n[]\nfoo#2=x\n"
        "[foo]\nb=mysql -pHunter2Secret99\n"
    )

    result = _extract(content)

    assert _counts(result.file_meta) == (5, 2)


# --- #3274: a value judged under its sibling name ------------------------------

_POD_ENV = [
    {"name": "DB_PASSWORD", "value": "fake-db-pass-02"},
    {"name": "LOG_LEVEL", "value": "debug"},
    {"name": "PASSWORD_LENGTH", "value": 12},
    {"name": "TOKEN_TTL", "value": 3600},
    {"name": "API_KEY", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
    {"value": "vb-secret-3", "name": "CLIENT_SECRET"},  # a mapping has no order
]


@pytest.mark.parametrize("dump", [yaml.safe_dump, json.dumps], ids=["yaml", "json"])
def test_a_pod_env_value_is_read_under_its_name(dump):
    pod = {"kind": "Pod", "spec": {"containers": [{"name": "a", "env": _POD_ENV}]}}
    result = _extract(dump(pod))

    for secret in ("fake-db-pass-02", "vb-secret-3"):
        assert secret not in _every_field(result)
    lines = [line.strip() for line in result.file_extract.split("\n")]
    for shown in ("name: DB_PASSWORD", "value: [REDACTED]", "value: debug"):
        assert shown in lines
    for shown in ("value: 12", "value: 3600", "name: s", "key: k"):
        assert shown in lines
    assert result.file_meta["secrets_redacted"] == 2


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DB_PASSWORD", "hunter2"),
        ("GITHUB_TOKEN", "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"),
        ("LOG_LEVEL", "debug"),
        ("PASSWORD_LENGTH", 12),
        ("DB_PASSWORD", 98765432),
        ("password", True),
        ("Authorization", "Bearer abc.def.ghi"),
    ],
)
def test_a_value_prints_as_under_its_name_directly(name, value):
    """The ``value`` entry beside a string ``name`` prints as ``{name: value}``
    prints its value, under ``value``, the name unchanged."""
    pair = _extract(json.dumps({"env": [{"name": name, "value": value}]}))
    direct = _extract(json.dumps({"env": [{name: value}]}))

    shown = direct.file_extract.split("\n")[-1].split(": ", 1)[1]
    assert pair.file_extract.split("\n")[-2:] == [
        f"    name: {name}",
        f"    value: {shown}",
    ]
    assert pair.file_meta["secrets_redacted"] == direct.file_meta["secrets_redacted"]


def test_a_value_is_never_counted_for_its_borrowed_name():
    """A secret-shaped ``name`` is redacted and counted once, where it
    prints; the ``value`` read under it counts only when it changes."""
    token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    pair = _extract(json.dumps({"env": [{"name": token, "value": "debug"}]}))
    direct = _extract(json.dumps({"env": [{token: "debug"}]}))

    assert pair.file_extract.split("\n")[-1] == "    value: debug"
    assert pair.file_meta["secrets_redacted"] == 1
    assert direct.file_meta["secrets_redacted"] == 1


# --- a stand-in in each secret's place, before the parse ---

#: What a value is written as, by format: the stand-in must parse as it did.
_VALUES = {
    "json": ['"%s"', "%d", "true", "null", '"a b %s"', '["%s", %d]', '{"x": "%s"}'],
    "yaml": ["%s", '"%s"', "'%s'", "%d", "true", "null", "[%s, x]", "0x1F", "1.5e3"],
    "toml": ['"%s"', "'%s'", "%d", "true", "1.5", '"""%s"""', "'''%s'''", "2024-01-01"],
}
_KEYS = ["password", "db_password", "api_key", "host", "port", "client_secret", "note"]
_LOADERS = {"json": json.loads, "yaml": yaml.safe_load, "toml": tomli.loads}


def _document(form: str, rng: random.Random) -> str:
    pairs = []
    for n in range(rng.randint(2, 8)):
        value = rng.choice(_VALUES[form])
        value = value.replace("%s", rng.choice(["Zx9kQ2w8Lm", "Pr0d-pass_7", "db01"]))
        value = value.replace("%d", str(rng.randint(10, 99_999_999)))
        pairs.append((f"{rng.choice(_KEYS)}_{n}", value))
    if form == "json":
        return "{" + ", ".join(f'"{k}": {v}' for k, v in pairs) + "}"
    return "\n".join(k + (": " if form == "yaml" else " = ") + v for k, v in pairs)


def _leaves(data, at=()) -> dict:
    if isinstance(data, dict):
        return {p: v for k in data for p, v in _leaves(data[k], (*at, k)).items()}
    if isinstance(data, list):
        return {
            p: v for i, x in enumerate(data) for p, v in _leaves(x, (*at, i)).items()
        }
    return {at: data}


@pytest.mark.parametrize("form", sorted(_LOADERS))
def test_the_masked_text_parses_as_the_file_did(form):
    """Where the file parses as a format, its text with the stand-ins parses as
    that format too, with the same keys and the same ordinary values."""
    rng, masked_leaves = random.Random(f"E-{form}"), 0
    for _ in range(400):
        content = _document(form, rng)
        before = _leaves(_LOADERS[form](content))
        stand_ins = _StandIns(content, reading.read(content, network=False).spans)
        after = _leaves(_LOADERS[form](stand_ins.parsed))

        assert list(before) == list(after), content
        for path, value in after.items():
            hidden = "[REDACTED]" in stand_ins.shown(str(value))
            masked_leaves += hidden
            assert hidden or value == before[path], content
    assert masked_leaves > 400  # it is no property of clean files


@pytest.mark.parametrize(
    ("content", "detected", "extract"),
    [
        ('{"password": 12345678, "port": 1}', "json", "password: [REDACTED]\nport: 1"),
        ("password = 12345678\nport = 1\n", "toml", "password: [REDACTED]\nport: 1"),
        (
            'password = """\nhunter2abc\n"""\nport = 1\n',
            "toml",
            "password: [REDACTED]\n\nport: 1",
        ),
        (
            "note = '''x'''\npassword = '''Zx9 kQ2'''\n",
            "toml",
            "note: x\npassword: [REDACTED]",
        ),
    ],
    ids=["json_number", "toml_number", "toml_long_basic", "toml_long_literal"],
)
def test_a_bare_or_long_value_keeps_the_format(content, detected, extract):
    result = _extract(content)

    assert result.file_meta["format"] == detected
    assert result.file_extract == extract


def test_text_that_looks_like_a_stand_in_prints_as_it_is():
    """The stand-ins are spelled as nothing in the file is."""
    content = "note: REDACTED_0_ 731000000009\npassword: hunter2xyz\n"

    assert _extract(content).file_extract == (
        "note: REDACTED_0_ 731000000009\npassword: [REDACTED]"
    )


@pytest.mark.parametrize("limit", ["cap", "deadline", "turn", "busy"])
def test_a_file_the_finder_does_not_finish_is_not_parsed(limit, monkeypatch):
    """Nothing prints: the caller stores the upload as a kept one (#3179)."""
    unread = dataclasses.replace(reading.read("x: 1"), limit=limit)
    monkeypatch.setattr(config_extractor.reading, "read", lambda *a, **k: unread)

    result = _extract("password: hunter2xyz\nhost: db\n")

    assert result.file_meta["unparsed"] == "it is too costly to read for secrets"
    assert "hunter2" not in _every_field(result)
