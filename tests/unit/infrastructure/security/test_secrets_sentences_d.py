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


TOKENS = ["Zx81kQp2LmN0vB7tRw9y", "4f6a8c0e2b4d6f8a0c2e", "hunter2", "482913"]


@pytest.mark.parametrize("key", ["api key", "session secret", "token", "password"])
@pytest.mark.parametrize(
    "tail",
    [
        " for the tenant acme in region eu",
        " was loaded from the env and is in use",
        " and it is not working on the prod host",
        " - can you tell me if it is valid for the api",
    ],
)
@pytest.mark.parametrize("value", TOKENS)
def test_a_secret_a_sentence_goes_on_after_is_hidden(key, tail, value):
    """The words after a token make it no message (stage D review, F1)."""
    [hidden] = _read(f"INFO new {key}: {value}{tail}")
    assert hidden.startswith(value)


@pytest.mark.parametrize(
    "lead",
    [
        "The initial admin password for your new Argo CD install is",
        "the password for the new staging database admin user account",
        "my api key you asked for yesterday in the chat thread",
        "the token last used",
    ],
)
@pytest.mark.parametrize("value", TOKENS)
def test_a_long_lead_in_hands_a_secret_over(lead, value):
    """(Stage D review, F2.)"""
    assert _read(f"{lead}: {value}") == [value]
    assert _read(f"{lead}: {value} for now")[0].startswith(value)


@pytest.mark.parametrize("value", ["Blueberry", "correcthorse"])
def test_a_long_lead_in_hands_over_what_stands_in_quotes(value):
    lead = "The password for the shared mailbox of the finance team is"
    for text in (
        f'{lead}: "{value}"',
        f"{lead}: '{value}'",
        f"INFO x {lead}: '{value}'",
    ):
        assert _read(text) == [value]
    assert _read(f'{{"password for the new admin of the box": "{value}"}}') == [value]


def test_quotes_make_no_password_of_a_state_a_file_or_a_user():
    lead = "The password for the shared mailbox of the finance team is"
    for value in ("expired", "config.yaml", "04/09/2026"):
        assert _read(f'{lead}: "{value}"') == []
    assert _read('{"a": 1, "password_last_changed_by": "jsmith"}') == []


@pytest.mark.parametrize(
    "value", ["XkqPzTmWvBnR", "Tr!ub@dor&x", "k9$Qz", "48213", "abcDEFghi.jklMNOpqr"]
)
def test_a_message_opens_with_a_word(value):
    for tail in (" for the app in this tenant and the other", " is the one in the env"):
        assert _read(f"client_secret: {value}{tail}")[0].startswith(value)
    lead = "client_secret: the value was not found in the"
    assert _read(f"{lead} vault for this app") == []


@pytest.mark.parametrize(
    "value", ["XkqqpqzT-aBc", "Tr!ub@dor&x", "\u201cBlueberry\u201d"]
)
def test_a_long_lead_in_hands_over_what_is_no_word(value):
    lead = "The root password for the new database server in eu is"
    assert _read(f"{lead}: {value}") == [value]


def test_a_long_lead_in_hands_over_no_product_name():
    lead = "The root password for the new database server in eu is in"
    for value in ("GitHubActions", "PostgreSQL", "the AwsSecretsManager"):
        assert _read(f"{lead}: {value}") == []


def test_a_time_after_a_last_key_is_none():
    assert _read("password last changed: 12:30:45") == []


def test_a_long_sentence_hands_over_no_word_and_no_date():
    for value in ("the wiki, the runbook", "nowhere", "04/09/2026 21:14:07", "3"):
        assert _read(f"a static password is in at least four places: {value}") == []
        assert _read(f"PasswordLastSet : {value}") == []


@pytest.mark.parametrize(
    "text, value",
    [
        ("curl --pass 4821 --key client.pem https://x", "4821"),
        ("password=your_majesty", "your_majesty"),
        ("db_password=$Sacred", "$Sacred"),
        ("password: <Summer rain falls>", "<Summer rain falls>"),
        ("token last: 9d8c7b6a5f4e3d2c1b0a", "9d8c7b6a5f4e3d2c1b0a"),
    ],
)
def test_what_only_resembles_a_placeholder_is_hidden(text, value):
    assert _read(text) == [value]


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
