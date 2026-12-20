"""The key rule and the value rule, stage B2 (plan 7 §3 KY and VL): the
behaviours each states, each with its positive control. The rows gate the
stage (``test_secrets_acceptance_gate_b2.py``)."""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secrets.keys import Key, key_info, words
from faultmaven.infrastructure.security.secrets.values import exempt, judge
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "segment,split",
    [
        ("AWSSecretAccessKey", ["aws", "secret", "access", "key"]),
        ("db_password2", ["db", "password", "2"]),
        ("x-auth-token", ["x", "auth", "token"]),
        ("PGPASSWORD", ["pgpassword"]),
    ],
)
def test_a_segment_splits_into_words(segment, split):
    assert words(segment) == split


def test_the_last_dotted_segment_decides():
    assert key_info("spring.datasource.password") == Key("PASSWORD")
    assert key_info("password.policy") is None
    assert key_info("TokenService.java") is None


def test_a_trailing_index_is_no_segment():
    assert key_info("password.2") == Key("PASSWORD")
    assert key_info("passwords.0") == Key("PASSWORD")


def test_a_pair_reaches_back_over_one_dot():
    assert key_info("tls.key") == Key("PRIVATE_KEY")
    assert key_info("aws.secret.access.key") == Key("SECRET")
    assert key_info("remoteRef.key") is None


def test_the_last_secret_word_decides():
    assert key_info("apiKeySecretRef") is None  # secret, then ref
    assert key_info("privateKeyPassphrase") == Key("PASSWORD")


def test_a_descriptor_before_the_secret_word_exempts_nothing():
    assert key_info("id_token") == Key("TOKEN")
    assert key_info("token_id") is None


def test_key_is_a_descriptor_after_a_password_word_only():
    assert key_info("adminPasswordKey") is None
    assert key_info("TOKEN_KEY") == Key("TOKEN")


def test_an_adjacent_word_exempts_only_its_own_secret_word():
    assert key_info("existingSecret") is None
    assert key_info("existingPassword") == Key("PASSWORD")
    assert key_info("NOPASSWD") is None
    assert key_info("dbpasswd") == Key("PASSWORD")


def test_nginx_upstreams_are_lower_case_only():
    assert key_info("proxy_pass") is None
    assert key_info("PROXY_PASS") == Key("PASSWORD")


def test_weak_words_are_read_only_whole():
    assert key_info("db_pass") == Key("PASSWORD")
    assert key_info("bypass") is None
    assert key_info("dbpwd") == Key("PASSWORD")  # pwd is not weak


def test_auth_is_a_password_only_in_a_query():
    assert key_info("auth", query=True) == Key("PASSWORD")
    assert key_info("auth") is None
    assert key_info("REDISCLI_AUTH") == Key("PASSWORD")
    assert key_info("PG_AUTH") is None


def test_only_a_bare_pwd_carries_the_path_guard():
    assert key_info("PWD") == Key("PASSWORD", path_guard=True)
    assert key_info("DB_PWD") == Key("PASSWORD")
    assert judge("PWD", "/home/app") is None
    assert judge("DB_PWD", "/home/app") == "PASSWORD"


def test_tokens_is_not_read():
    assert key_info("max_tokens") is None
    assert key_info("passwords") == Key("PASSWORD")


def test_a_key_past_the_longest_is_no_key():
    assert key_info("x" * 115 + "token") == Key("TOKEN")
    assert key_info("x" * 116 + "token") is None


@pytest.mark.parametrize(
    "value,is_exempt",
    [
        ("${DB_PASSWORD}", True),
        ("${DB_PASSWORD:-hunter2x9}", False),
        ("`${DB_PASS}`", True),
        ("`hunter2x9`", False),
        ("'null'", True),
        ("none", False),
        ("[FILTERED]", True),
        ("[prod]", False),
        ("", True),
    ],
)
def test_the_value_rule_fails_closed(value, is_exempt):
    assert exempt(value) is is_exempt


def test_a_bind_parameter_is_exempt_only_in_sql():
    assert exempt(":pw", sql=True)
    assert not exempt(":pw")


def test_judge_needs_both_rules():
    assert judge("password", "hunter2x9") == "PASSWORD"
    assert judge("username", "hunter2x9") is None
    assert judge("password", "${X}") is None


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "{{" + "x}" * (n // 2),
        lambda n: "${" + "a" * n + ":?",
        lambda n: "$(" + "a(b)" * (n // 4),
        lambda n: "x" * n + "!",
        lambda n: "<" + "a" * n,
    ],
)
def test_the_value_rule_is_linear(build):
    assert_linear_growth(lambda v: exempt(v), build, small=20_000, label="exempt")
