"""The sentence rule and the value rule's refusals, stage D: a password said in
a sentence is hidden, and no ordinary word in its place is."""

from __future__ import annotations

import itertools

import pytest

from faultmaven.infrastructure.security.secrets.engine import read
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.security]


def _read(text: str) -> list[str]:
    return [text[s.start : s.end] for s in read(text, network=False).spans]


#: What a sentence says of a password and is none: a method, a product, a version,
#: a date, a host, a path, how it stands, a reference, a mask.
ORDINARY = """HS256|ed25519|SHA-256|OAuth2|TLSv1.2|3600s|8 characters|90 days
25-Dec-2026|Dec-2026|2026-12-25T10:04:05Z|v1.28.4|1.2.3-RC1|DC01.corp.example
Db01.Prod.Example:8443|/etc/app/Secret1|~/.pgpass|https://Vault.example/v1/Kv|bcrypt
Argon2id|PBKDF2WithHmacSHA256|SCRAM-SHA-256|NTLMv2|LDAPv3|Windows11|PostgreSQL16|Log4j2
1Password|required|expired|"expired"|OPS-1234|CVE-2026-1234|JSmith@Corp2.example
getPassword2()|passwordV2|$DB_PASSWORD|${DB_PASSWORD}|{{ .Values.pw }}|<your-password>
****|[REDACTED]|`HS256`|`ed25519`|`$DB_PASSWORD`|`<password>`|`/run/secrets/db`
`db01.prod.internal`|`kv/app`|Step2|Phase2|Room101|EKS1.30""".replace("\n", "|").split(
    "|"
)
WORDS = ("password", "passphrase", "pw", "token", "secret", "Passwort", "mot de passe")
LINKS = (" ", " is ", " was changed to ", " for app is ", " ist ", " est ")
TAILS = ("", ".", ", then retry")


@pytest.mark.parametrize("word", WORDS)
def test_no_ordinary_word_is_a_password(word):
    said = [
        f"The {word}{link}{value}{tail}"
        for link, value, tail in itertools.product(LINKS, ORDINARY, TAILS)
    ]
    assert [t for t in said if _read(t)] == []


@pytest.mark.parametrize(
    "text",
    [
        "The password is {}.",
        "log in as bob, password {}, host db",
        "log in as bob, password {}. If that fails, call me",
        "the password for the staging db is {}, please rotate it",
        "the admin password was changed to {} yesterday",
        'the password is "{}"',
        "the password is “{}”",
        "das Passwort ist {}, bitte ändern",
        "le mot de passe « {} »",
        "la contraseña {}.",
    ],
)
@pytest.mark.parametrize("value", ["Quillfish92", "gr4nite!shelf", "Pallet-Jack-19"])
def test_a_password_said_in_a_sentence_is_hidden(text, value):
    assert _read(text.format(value)) == [value]


def test_a_password_with_no_link_ends_its_clause():
    assert _read("user bob, password Quillfish92") == ["Quillfish92"]
    assert _read("the password Quillfish92 was built for") == []


def test_no_service_issues_a_state_word_though_somebody_may_set_one():
    for value in ("absent", "yes", "write", "1.5.0"):
        assert _read(f"token={value}") == []
        assert _read(f"password={value}") == [value]


@pytest.mark.parametrize(
    "text",
    [
        "password for a b c d ",
        "password was changed to ",
        "password is x9X-",
        "password is Aa1",
        'password: {{ with secret "a" }}{{ .x }} ',
        "password: <a b c d ",
        "contraseña : ",
        "Unseal Key 1: ",
        "x ENC(abcdefghijklmnopqrstuvwxyz ",
        "token: a the b the c ",
        "token=1.5.",
        "password is ABCD-1234-",
    ],
)
def test_a_hostile_sentence_is_read_in_linear_time(text):
    assert_linear_growth(
        lambda t: read(t, network=False), lambda n: text * n, small=400, label=text
    )
