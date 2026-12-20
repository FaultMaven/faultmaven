"""
Tests for StructuredConfigExtractor.

Covers:
- Secret redaction: the shared secret grammar (``SECRET_PATTERNS``) over every key
  and scalar, plus the extractor's key rule and opaque-value rule (#3174)
- Non-secret values preserved
"""

import json
import random
from pathlib import Path

import pytest
import yaml

from faultmaven.container.providers.infrastructure import create_extractors
from faultmaven.infrastructure.security import secret_patterns
from faultmaven.modules.preprocessing import preprocessing_service as ps
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.extractors import config_extractor
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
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

    def test_token_with_bearer_enum_is_redacted_by_the_grammar(self, extractor):
        """The key rule skips token=bearer as a mode enum, but the shared
        grammar reads it as a token's value, and the grammar is not subject
        to the key rule's bypass (#3174)."""
        config = json.dumps({"token": "bearer"})
        result = extractor.extract(config)
        assert "bearer" not in result.file_extract
        assert result.file_meta["fully_redacted"] is True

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

    def test_fully_redacted_config(self, extractor):
        """A config with only secrets triggers the fully redacted optimization."""
        config = json.dumps({"client_secret": "s3cr3t-v4lu3-h3r3"})
        result = extractor.extract(config)
        assert "[WARNING: Fully Redacted Config" in result.file_extract
        assert "[REDACTED]" not in result.file_extract


# --- #3174: every leaf meets the shared secret grammar ---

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

# origin/main 406689368's extract over the corpus: 33 pairs in six forms
# (``grid_<form>``), every content the config-extractor tests extract, and a
# nested, a list and a block-scalar case. Captured before the change.
ORACLE = json.loads(
    (Path(__file__).parent / "config_redaction_oracle_3174.json").read_text()
)["cases"]

# What main printed in clear and the grammar now redacts. In the grid, by key:
# in every form, and in the ``export KEY=`` form (main's ``^``-anchored key
# patterns failed after the space) six more. Elsewhere, main's text and now.
NEWLY_IN_EVERY_FORM = {
    "token_header": "[REDACTED]",  # a JWT
    "slack_hook": "[REDACTED]",
    "gh": "[REDACTED]",
    "gl": "[REDACTED]",
    "llm": "[REDACTED]",  # an sk-proj- key
    "dsn": "[REDACTED]db.example.com:5432/app",  # a URL: its host and path are kept
    "auth_header": "Bearer [REDACTED]",
}
NEWLY_IN_EXPORT_FORM = dict.fromkeys(
    ["password", "credentials", "access_key", "private_key", "api_key", "secret"],
    "[REDACTED]",
)
NEWLY_ELSEWHERE = {
    "nested": [
        (
            "postgres://app:Sup3rS3cret@db.example.com:5432/app",
            "[REDACTED]db.example.com:5432/app",
        )
    ],
    "list": [
        ("- ghp_0000EXAMPLE0000EXAMPLE0000EXAMPLE000", "- [REDACTED]"),
        ("--password=hunter2hunter2", "--password=[REDACTED]"),
    ],
    "block_scalar": [
        (PEM, "[REDACTED]"),  # its closing newline too: the value is all spans
        ("TOKEN=abc-def-ghi", "TOKEN=[REDACTED]"),
    ],
    "test_config_extractor::TestConfigExtractor::test_token_with_bearer_enum_not_redacted": [
        (
            "token: bearer",
            "[WARNING: Fully Redacted Config - No structural metadata available]\n\n",
        )
    ],
}
# What main redacted and now prints: a URL's host, after its mark (#3303).
HOST_NOW_KEPT = {
    "test_kv_dropped_lines_3031::test_dropped_lines_are_masked_by_the_shared_secret_grammar[url_password]": [
        ("conn: [REDACTED]/app", "conn: [REDACTED]db:5432/app")
    ],
}


def _extract(content: str):
    return StructuredConfigExtractor().extract(content)


def _every_field(result) -> str:
    return (
        result.file_extract + (result.search_map or "") + json.dumps(result.file_meta)
    )


@pytest.mark.parametrize("name", sorted(ORACLE))
def test_main_redactions_hold_and_only_the_listed_values_change(name):
    """Pin 1: the extract is main's, line for line, but for the listed values
    the grammar now redacts; so every value main redacted still is, and
    every value it kept is kept unless listed."""
    case = ORACLE[name]
    expected, gone = "\n".join(case["extract"]), []
    if name.startswith("grid_"):
        newly = dict(NEWLY_IN_EVERY_FORM)
        if name == "grid_export":
            newly.update(NEWLY_IN_EXPORT_FORM)
        lines = []
        for line in case["extract"]:
            indent, printed = line[: len(line) - len(line.lstrip())], line.lstrip()
            key, _, value = printed.partition(": ")
            new = newly.get(key.removeprefix("export ").lower())
            lines.append(f"{indent}{key}: {new}" if new else line)
            gone += [value] if new else []
        assert len(gone) == len(newly)
        expected = "\n".join(lines)
    for old, new in NEWLY_ELSEWHERE.get(name, []):
        assert old in expected
        expected, gone = expected.replace(old, new), gone + [old]
    for old, new in HOST_NOW_KEPT.get(name, []):
        assert old in expected
        expected = expected.replace(old, new)

    result = _extract(case["content"])

    assert result.file_extract == expected
    for value in gone:
        assert value not in json.dumps(result.file_meta)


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
            "dsn: [REDACTED]db.example.com:5432/app",
        ),
        (
            {"mirror": "https://deploy:hunter2pass@registry.example.com/v2"},
            "hunter2pass",
            "mirror: [REDACTED]registry.example.com/v2",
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
            "run: [REDACTED]",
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
            "args: --password=[REDACTED] --verbose",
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
    """Pin 2: main printed each in clear. A kept key beside it keeps the
    extract from reading as fully redacted."""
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


@pytest.mark.parametrize("key", SUFFIXED_KEYS)
def test_the_key_rule_reads_a_suffix_as_written(key):
    """The key rule itself, before any lowercasing: `secretId` is read and
    `secretid` (a glued word) is not, on both of its reads."""
    extractor = StructuredConfigExtractor()
    assert extractor._is_secret_key(key)
    assert extractor._is_secret_key(f"export {key}")
    assert extractor._is_secret_key(key, word=False)
    assert not extractor._is_secret_key("secretid")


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


@pytest.mark.parametrize("key", ["PWD", "OLDPWD", "pwd_2"])
def test_a_path_under_a_pwd_key_is_kept_as_the_grammar_keeps_it(key):
    """The #3209 delta: `pwd` is also the working directory."""
    result = _extract(json.dumps({key: "/home/app", "host": "db"}))

    assert result.file_extract == f"{key}: /home/app\nhost: db"


@pytest.mark.parametrize("key", sorted(DESCRIPTIVE_KEYS))
def test_a_key_with_a_descriptive_suffix_is_not_redacted(key):
    result = _extract(json.dumps({key: DESCRIPTIVE_KEYS[key]}))

    assert result.file_extract == f"{key}: {DESCRIPTIVE_KEYS[key]}"


@pytest.mark.parametrize(
    "listed,entry",
    [
        (name, entry)
        for name in ("CREDENTIALS_DESCRIPTIVE", "KEY_DESCRIPTIVE")
        for entry in getattr(secret_patterns, name).split("|")
    ],
)
def test_every_extractor_list_entry_is_needed_by_a_negative_key(
    listed, entry, monkeypatch
):
    """#3201 (R3): the key rule's own lists stay minimal. Cut an entry, and a
    key of ``DESCRIPTIVE_KEYS`` is redacted."""
    words = getattr(secret_patterns, listed)
    rest = "|".join(e for e in words.split("|") if e != entry) or "(?!)"
    cut = {
        word: rest if words_of == words else words_of
        for word, words_of in StructuredConfigExtractor.SECRET_KEY_PATTERNS.items()
    }
    before = {
        key: _extract(json.dumps({key: v})).file_extract
        for key, v in DESCRIPTIVE_KEYS.items()
    }
    monkeypatch.setattr(
        StructuredConfigExtractor, "_SECRET_KEY_RE", secret_patterns.key_rule(cut)
    )
    needs = [
        key
        for key, value in DESCRIPTIVE_KEYS.items()
        if _extract(json.dumps({key: value})).file_extract != before[key]
    ]
    assert needs, entry


def test_a_partial_span_keeps_the_rest_and_is_not_fully_redacted():
    result = _extract(json.dumps({"dsn": "postgres://app:pw@db/app"}))

    assert result.file_extract == "dsn: [REDACTED]db/app"
    assert result.file_meta["fully_redacted"] is None
    assert result.file_meta["top_level_keys"] == "dsn"
    assert result.file_meta["secrets_redacted"] == 1


@pytest.mark.parametrize(
    ("line", "secret", "key"),
    [
        (
            "Authorization: Bearer abcDEF123456.ghiJKL789==",
            "abcDEF123456",
            "Authorization: Bearer [REDACTED]",
        ),
        (
            "redis://app:hunter2pass@cache:6379/0?timeout=5",
            "hunter2pass",
            "[REDACTED]cache:6379/0?timeout",
        ),
        (
            "password: hunter2xyz # retries=3",
            "hunter2xyz",
            "password: [REDACTED] # retries",
        ),
    ],
    ids=["bearer", "credential_url", "password"],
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
    """A list item is read under the key that holds the list, and a list
    with fewer keys than items is not fully redacted while a key is kept."""
    result = _extract("password:\n  - hunter2a\n  - hunter2b\nport: 8080\n")

    assert (
        result.file_extract == "password:\n  - [REDACTED]\n  - [REDACTED]\nport: 8080"
    )
    assert result.file_meta["fully_redacted"] is None
    assert result.file_meta["secrets_redacted"] == 2


def test_a_leaf_every_rule_reads_counts_once():
    """The key rule, the grammar's keyed rule and its bearer rule all read
    the one leaf; a key and a value span in one leaf count once too."""
    whole = _extract(json.dumps({"password": "Bearer abcDEF123456.ghiJKL789"}))
    both = _extract("Authorization: Bearer abcDEF123456.ghiJKL789==\nHOST=db\n")

    assert whole.file_meta["secrets_redacted"] == 1
    assert whole.file_meta["fully_redacted"] is True
    assert both.file_meta["secrets_redacted"] == 1


# --- #3174 review: what prints, what counts, what it costs ---

GH = "ghp_" + "0000EXAMPLE" * 3 + "000"
TOUCHING = "AKIAIOSFODNN7EXAMPLE" + "xoxb-0000-EXAMPLE-SLACK-TOKEN-AbCdEfGhIj"


@pytest.mark.parametrize(
    ("config", "fully", "hidden"),
    [
        # main hid the SendGrid key: its two list items made its count
        (
            {"keys": ["A" * 24, "B" * 24], "sendgrid": "SG.abcdefghijk.lmnopqrstuv"},
            True,
            "SG.",
        ),
        ({"x": {}, "password": ["p1", "p2"]}, None, "p1"),  # an empty mapping prints
        ({"note": TOUCHING}, True, "xoxb"),  # two touching spans: wholly redacted
        ({"note": TOUCHING, "host": "db"}, None, "xoxb"),
    ],
    ids=["main_hid_it", "empty_container", "touching_spans", "touching_spans_kept"],
)
def test_fully_redacted_where_main_was_or_nothing_else_prints(config, fully, hidden):
    result = _extract(json.dumps(config))

    assert result.file_meta["fully_redacted"] is fully
    assert hidden not in _every_field(result)
    if config.get("host"):
        assert result.file_extract == "note: [REDACTED]\nhost: db"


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
            "[REDACTED]h/a, [REDACTED]h/b, [REDACTED]h/c, [REDACTED]h/d",
        ),
        (
            f'[url "https://user:{GH}@github.com/"]\n\tinsteadOf = https://x/\n',
            "0000EXAMPLE",
            'url "[REDACTED]github.com/"',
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
            "HOST: db\n[REDACTED]h/0?x: 1\n[REDACTED]h/0?x#2: 2",
        ),
        (
            # Tokens used as keys: the key rule reads every spelling of
            # `aws_secret_access_key` (#3201), which then prints in clear.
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


def test_the_content_spans_mask_a_line_read_as_a_pair_and_count_once():
    pem = PEM.splitlines()
    pem[2] = pem[2][:60] + "=" + pem[2][60:]  # a body line the reading takes as a pair
    pairs = [f"K{i}=v" for i in range(8)]
    result = _extract("\n".join(pairs + pem) + "\n")

    assert pem[2][:24] not in _every_field(result)
    assert result.file_extract.endswith("K7: v\n[REDACTED]: [REDACTED]")
    assert result.file_meta["secrets_redacted"] == 1


def test_a_next_line_value_read_as_a_pair_is_masked():
    pairs = [f"K{i}=v" for i in range(6)]
    result = _extract("\n".join(pairs + ["password:", "  hunter2=xyz"]) + "\n")

    assert "hunter2" not in _every_field(result)
    assert result.file_extract.endswith("K5: v\n[REDACTED]: [REDACTED]")


@pytest.mark.parametrize("value", ["!!binary aHVudGVyMg==", "2024-01-01"])
def test_a_scalar_of_any_type_is_read_as_it_prints(value):
    result = _extract(f"password: {value}\nhost: db\n")

    assert result.file_extract == "password: [REDACTED]\nhost: db"


def test_the_grammar_reads_an_aliased_value_once(monkeypatch):
    read = []

    def counted(text, patterns, *more):
        read.append(text)
        return find(text, patterns)

    find = config_extractor.find_redaction_spans
    monkeypatch.setattr(config_extractor, "find_redaction_spans", counted)
    aliases = ", ".join(["*x"] * 200)
    result = _extract(f'base: &x "token: abc-def-ghi"\nlist: [{aliases}]\n')

    assert result.file_meta["format"] == "yaml"
    assert "abc-def-ghi" not in _every_field(result)
    assert read.count("list=token: abc-def-ghi") == 1


# --- #3174 rebuild: route parity, the read budget, every key type (#3185) ---

ROUTES = json.loads(
    (Path(__file__).parent / "config_redaction_oracle_3174.json").read_text()
)["routes"]
CA = "".join(f"  MIIB{i:02d}{'Qk' * 30}\n" for i in range(18))
ALIASED = {
    "scalar_under_nine_keys": f'v: &x "{"word " * 30}"\n'
    + "".join(f"key{i}: *x\n" for i in range(9)),
    "ca_bundle_under_five_keys": f"ca: &ca |\n  -----BEGIN CERTIFICATE-----\n{CA}"
    "  -----END CERTIFICATE-----\n"
    + "".join(f"hook{i}:\n  caBundle: *ca\n" for i in range(5))
    + "postgresql:\n  password: hunter2xyz\n",
}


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


def _route(content: str) -> str:
    meta = _extract(content).file_meta
    return "unparsed" if "unparsed" in meta else meta["format"]


def test_every_route_is_mains_where_main_does_not_raise():
    """Pin: the oracle corpus, the delta's two alias cases and 300 generated
    aliased documents take the route main took (captured by running main)."""
    rng = random.Random(3174)
    generated = [_aliased_yaml(rng) for _ in range(len(ROUTES["generated"]))]
    corpus = [(ORACLE[n]["content"], ROUTES["oracle"][n]) for n in sorted(ORACLE)]
    corpus += [(ALIASED[n], ROUTES["aliased"][n]) for n in sorted(ALIASED)]
    corpus += [(c, r) for c, r in zip(generated, ROUTES["generated"]) if r != "raises"]

    assert len(corpus) >= 370
    assert {"yaml", "unparsed"} <= {route for _, route in corpus}
    assert [route for _, route in corpus] == [_route(c) for c, _ in corpus]


def _counted(monkeypatch) -> list[str]:
    """Each text handed to the grammar, through the extractor's one call."""
    read: list[str] = []
    find = config_extractor.find_redaction_spans

    def counted(text, patterns, *more):
        read.append(text)
        return find(text, patterns)

    monkeypatch.setattr(config_extractor, "find_redaction_spans", counted)
    return read


def _charged(read: list[str]) -> int:
    return sum(len(text) + 64 for text in read)


def test_the_grammar_reads_within_the_budget_and_redacts_what_it_cannot(monkeypatch):
    read = _counted(monkeypatch)
    bulk = "".join(f"  k{i}: token=v{i}\n" for i in range(4000))
    result = _extract(f"bulk:\n{bulk}api_token_ref: plain\nhost: db\n")
    lines = result.file_extract.split("\n")

    assert _charged(read) <= config_extractor.READ_BUDGET_UNITS
    assert result.file_meta["read_budget_reached"] is True
    assert "  k0: token=[REDACTED]" in lines
    assert "  k3999: [REDACTED]" in lines  # past the budget: redacted whole
    assert not any("token=v" in line for line in lines)
    assert "[REDACTED]: [REDACTED]" in lines  # a key it may match, masked
    assert result.file_meta["top_level_keys"] == "bulk, [REDACTED], host"


def test_a_key_value_file_over_the_budget_is_read_pair_by_pair(monkeypatch):
    read = _counted(monkeypatch)
    content = "".join(f"K{i}=token v{i:05d}\n" for i in range(20000))
    result = _extract(content)

    assert len(content) > config_extractor.READ_BUDGET_UNITS
    assert result.file_meta["format"] == "key-value"
    assert "dropped_lines" not in result.file_meta
    assert content not in read  # no whole-content scan
    assert _charged(read) <= config_extractor.READ_BUDGET_UNITS
    assert "token v19999" not in result.file_extract


def test_text_the_grammar_cannot_match_is_not_read_or_redacted(monkeypatch):
    """A CJK config with no trigger, past the budget, prints as it is."""
    read = _counted(monkeypatch)
    content = "".join(f"键{i}: 值{'文本' * 20}{i}\n" for i in range(6000))
    result = _extract(content)

    assert len(content) > config_extractor.READ_BUDGET_UNITS
    assert read == []
    assert "read_budget_reached" not in result.file_meta
    assert f"键5999: 值{'文本' * 20}5999" in result.file_extract


def test_an_input_under_the_budget_sets_no_flag():
    result = _extract(f"token_header: {JWT}\nhost: db\n")

    assert "read_budget_reached" not in result.file_meta
    assert result.file_extract == "token_header: [REDACTED]\nhost: db"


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
        (f"big: {LONG_INT}\n", "\nbig: [REDACTED]\n"),
        (f"big = {LONG_INT}\n", "\nbig: [REDACTED]\n"),
        (f"big: !!set\n  ? b\n  ? {LONG_INT}\n  ? a\n", "\nbig:\n  - [REDACTED]\n"),
        (f"big: !!omap\n  - k: {LONG_INT}\n", "\n  [0]:\n    k: [REDACTED]\n"),
        (
            f"big: !!omap\n  - k: {{a: [{LONG_INT}]}}\n",
            "\n      a:\n        - [REDACTED]\n",
        ),
    ],
    ids=["yaml", "toml", "yaml_set", "yaml_omap", "yaml_omap_deeper"],
)
def test_an_int_past_the_digit_limit_prints_as_hex(content, shown):
    """#3185: main raised printing it. Its text is hex, which the opaque-value
    rule redacts as a leaf, in a set or an ``!!omap`` pair at any depth too."""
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
        ("s: !!set {AKIAIOSFODNN7EXAMPLEKEY0123: null}\n", "  - [REDACTED]"),
    ],
    ids=["omap_key_rule", "pairs_key_rule", "omap_grammar", "omap_key", "set_opaque"],
)
def test_a_pair_is_read_as_an_entry_and_a_set_item_as_a_list_item(content, shown):
    """Review 2: an ``!!omap``/``!!pairs`` pair printed as one text under its
    list's key, so neither rule read its own key; a set item skipped the
    opaque-value rule. main printed each in clear. Nothing inside is counted
    as main's, so the extract is not called fully redacted."""
    result = _extract(f"{content}host: db\n")

    assert shown in result.file_extract.split("\n")
    assert not {"hunter2xyz", "tok-abc", "abc-def", "0000EXAMPLE", "AKIAIOS"} & set(
        _every_field(result).replace("[", " ").replace(":", " ").split()
    )
    assert result.file_meta["fully_redacted"] is None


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
def test_a_list_past_the_budget_is_not_read_as_one(spelling, monkeypatch):
    read = _counted(monkeypatch)
    monkeypatch.setattr(config_extractor, "READ_BUDGET_UNITS", 0)
    result = _extract(ARGUMENT_LISTS[spelling] % "mysql")

    assert not [text for text in read if "-uroot" in text]
    assert result.file_meta["read_budget_reached"] is True
    assert "S3cret" not in _every_field(result)  # each string redacted whole


@pytest.mark.parametrize("spelling", sorted(ARGUMENT_LISTS))
def test_a_mysql_password_in_an_argument_list_is_redacted(spelling):
    """Review 5: each item was read alone, so the grammar's argument-list rule
    (#3189), which needs the client and ``-p`` in one text, never read it."""
    result = _extract(ARGUMENT_LISTS[spelling] % "mysql")

    assert "S3cret" not in _every_field(result)
    assert "  - -p[REDACTED]" in result.file_extract.split("\n")
    assert "  - -uroot" in result.file_extract.split("\n")


# --- #3355: a second reading the budget refuses (#3392, review round 4) ------

#: A MySQL command with two parses: `-pS3cret` lies past an unpaired quote.
TWO_PARSE_PAIR = 'cmd=mysql "x -p3306 -pS3cret db'


def _dsn(i: int) -> str:
    return f"dsn_{i}=postgres://app@db{i}.internal:5432/app{i}"


def _windows(i: int) -> str:
    return f"path_{i}=C:\\\\srv\\\\app{i}\\\\bin password{i}=hunter{i}zz"


def _mysql(i: int) -> str:
    """A MySQL command with one parse: a client's word in every pair."""
    return f"cmd_{i}=mysql -u root -pS3cret{i}zz db{i} --host=db{i}.internal"


def _pairs(lines: list[str], filler, at: int, count: int = 1200) -> str:
    """``count`` filler pairs with ``lines`` inserted at ``at``."""
    body = [filler(i) for i in range(count)]
    body[at:at] = lines
    return "\n".join(body) + "\n"


def _mapping(content: str, monkeypatch, budget: int | None = None):
    """Every pair as it prints, uncut; the meta; how many readings were made;
    what the grammar spent."""
    readings, mappings, grammars = [], [], []
    reading = secret_patterns._reading
    redact = StructuredConfigExtractor._redact_secrets_counted
    grammar = config_extractor._Grammar

    def counted(text, patterns, *plain):
        readings.append(text)
        return reading(text, patterns, *plain)

    def kept(self, *args):
        found = redact(self, *args)
        mappings.append(found[0])
        return found

    def made():
        grammars.append(grammar())
        return grammars[-1]

    with monkeypatch.context() as patched:
        patched.setattr(secret_patterns, "_reading", counted)
        patched.setattr(StructuredConfigExtractor, "_redact_secrets_counted", kept)
        patched.setattr(config_extractor, "_Grammar", made)
        if budget is not None:
            patched.setattr(config_extractor, "READ_BUDGET_UNITS", budget)
        meta = _extract(content).file_meta
    assert meta["format"] == "key-value"
    return mappings[0], meta, len(readings), grammars[0].spent


def _charge(content: str) -> int:
    return secret_patterns.read_units(content) + config_extractor._CALL_UNITS


def _fits_once(content: str) -> bool:
    return _charge(content) <= config_extractor.READ_BUDGET_UNITS < 2 * _charge(content)


#: The extract of a config with every pair redacted whole.
FULLY_REDACTED = "[WARNING: Fully Redacted Config - No structural metadata available]"


def _many_hosts(i: int) -> str:
    return f"MYSQL_HOST_{i}=db{i}.internal"


@pytest.mark.parametrize(
    ("lines", "filler", "at", "count"),
    [
        ([TWO_PARSE_PAIR], _dsn, 0, 1200),
        ([TWO_PARSE_PAIR], _mysql, 600, 1200),
        ([TWO_PARSE_PAIR], _many_hosts, 0, 2600),
        (["A=mysql -p3306 \\", "-pS3cret=x"], _dsn, 0, 1200),
        (["A=mariadb \\", "K=-u db 'y -pS3cret mysql"], _dsn, 0, 1200),
        (["cmd='mysql \"x -pS3'cr3t P4ss'"], _dsn, 0, 1200),
        (['cmd="mysql \'x -pS3"cr3t P4ss"'], _dsn, 1199, 1200),
    ],
    ids=[
        "the_reviews_file",
        "among_one_parse_commands",
        "among_client_words",
        "continued_flag",
        "client_on_the_line_before",
        "single_quoted",
        "double_quoted_last",
    ],
)
def test_a_content_whose_second_reading_is_refused_is_redacted_whole(
    lines, filler, at, count, monkeypatch
):
    """A key=value file that fits one reading and not two, with a line of
    two parses: the content is unread, so no pair of it prints, as no value
    past the budget does. One reading is made and one charge spent."""
    content = _pairs(lines, filler, at, count)
    assert _fits_once(content)
    mapping, meta, readings, spent = _mapping(content, monkeypatch)
    result = _extract(content)

    assert len(mapping) == count + len(lines)
    assert set(mapping.values()) == {"[REDACTED]"}
    assert all(key.startswith("[REDACTED]") for key in mapping)
    assert result.file_extract.strip() == FULLY_REDACTED
    assert meta["read_budget_reached"] is True and meta["fully_redacted"] is True
    assert (readings, spent) == (1, _charge(content))


@pytest.mark.parametrize(
    "lines",
    [[], ["cmd=mysql -u root -pS3cret db"], ["note=restarting mysql now"]],
    ids=["no_client", "one_parse", "client_word"],
)
def test_a_content_read_once_whose_parses_agree_prints_as_with_no_budget(
    lines, monkeypatch
):
    """The same file with no line of two parses is never asked for a second
    reading: it prints as with no budget, unflagged, at one charge."""
    content = _pairs(lines, _dsn, at=600)
    assert _fits_once(content)
    mapping, meta, readings, spent = _mapping(content, monkeypatch)

    assert mapping == _mapping(content, monkeypatch, budget=10**9)[0]
    assert mapping["dsn_7"] == "[REDACTED]db7.internal:5432/app7"
    assert "read_budget_reached" not in meta
    assert (readings, spent) == (1, _charge(content))


def test_a_content_whose_two_readings_fit_is_read_twice(monkeypatch):
    content = _pairs([TWO_PARSE_PAIR], _dsn, at=0, count=400)
    assert 2 * _charge(content) <= config_extractor.READ_BUDGET_UNITS
    mapping, meta, readings, spent = _mapping(content, monkeypatch)

    assert mapping["cmd"] == 'mysql "x -p3306 -p[REDACTED] db'
    assert mapping["dsn_7"] == "[REDACTED]db7.internal:5432/app7"
    assert "read_budget_reached" not in meta
    assert (readings, spent) == (2, 2 * _charge(content))


def test_a_content_past_its_first_charge_is_read_pair_by_pair(monkeypatch):
    """Past one reading the content is not read, as on main: each pair is
    read alone within the budget, a two-parse pair twice."""
    content = _pairs([TWO_PARSE_PAIR], _dsn, at=0, count=2400)
    assert _charge(content) > config_extractor.READ_BUDGET_UNITS
    mapping, meta, readings, _ = _mapping(content, monkeypatch)

    assert mapping["cmd"] == 'mysql "x -p3306 -p[REDACTED] db'
    assert mapping["dsn_7"] == "[REDACTED]db7.internal:5432/app7"
    assert meta["read_budget_reached"] is True and readings > 2


def test_a_value_whose_second_reading_is_refused_is_redacted_whole():
    """Past the budget's second charge a two-parse value is not printed as
    its first reading left it: that reading stops at the unpaired quote."""
    value = (
        'mysql "x -p3306 -pS3cret db; password=hunter2 ' + "lorem ipsum dolor " * 3300
    )
    result = _extract(f"cmd: {value}\nhost: db\n")

    assert result.file_meta["format"] == "yaml"
    assert result.file_meta["read_budget_reached"] is True
    assert "cmd: [REDACTED]" in result.file_extract.split("\n")
    assert "S3cret" not in _every_field(result)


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


NUMBERS = """port: 8080
ratio: -2.5e-07
huge: 1234567890123456789012345
token: 123456
api_port: 9000
password: 12345678
db_password: 123
ids: [1, 22, 1234567890123456789012345]
tokens: [7, 8]
passwords: [12345678]
nested: {a: 1, b: [2, 3], secret: 99999}
"""


@pytest.mark.parametrize(
    "content",
    [f"{NUMBERS}long: {LONG_INT}\nnan: .nan\n", json.dumps(yaml.safe_load(NUMBERS))],
    ids=["yaml", "json"],
)
def test_numbers_under_a_clear_key_skip_the_grammar_as_it_would_read_them(
    content, monkeypatch
):
    """The numeric fast path (#3174 ruling) prints what the full read prints:
    under a plain key, a trigger key (``token``, ``api_port``) and a key the
    key rule names (``password``), in mappings and lists."""
    assert config_extractor._NUMBERS_UNREAD  # the current grammar allows it
    read = []
    full = config_extractor.StructuredConfigExtractor._read
    monkeypatch.setattr(
        config_extractor.StructuredConfigExtractor,
        "_read",
        lambda self, *args: read.append(args[:2]) or full(self, *args),
    )
    fast = _extract(content)
    taken = len(read)
    monkeypatch.setattr(config_extractor, "_NUMBERS_UNREAD", False)
    slow = _extract(content)

    assert (fast.file_extract, fast.file_meta) == (slow.file_extract, slow.file_meta)
    assert taken < len(read) - 8  # the fast path ran
    assert ("token", "123456") in read[:taken]  # a trigger key is read
    assert "huge: [REDACTED]" in fast.file_extract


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


def test_each_set_is_read_for_itself():
    """Delta 3: a set's sorted list is freed after its walk; its id was the
    cache key, so the next set took the first one's spans."""
    result = _extract(
        'a: !!set {" mysql": null, -pA: null}\nb: !!set {" mysql": null, -pBBBBBB: null}\n'
    )

    assert "BBBBB" not in result.file_extract
    assert result.file_extract.count("  - -p[REDACTED]") == 2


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
    as under a section whose name is its own, and the grammar's secret is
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
    """#3193 review: the header's location overwrote the key's, so the
    grammar's mask landed at the wrong offset (``-pHunte[REDACTED]``)."""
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
        "foo=bar\n[foo]\npw=mysql -pHunter2Secret99\n"
        "[foo#2]\npw=mysql -pOther9Secret77\n"
    )

    clashing = _extract(content)
    ordinary = _extract(content.replace("[foo]", "[bar]"))

    assert _counts(clashing.file_meta) == _counts(ordinary.file_meta) == (5, 2)
    assert clashing.file_extract.count("pw: mysql -p[REDACTED]") == 2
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

    assert _counts(result.file_meta) == (5, 1)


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
        ("DB_PASSWORD", 98765432),  # judged before the numbers fast path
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
