"""#3292: in GitHub's token-as-user clone URL
(``https://<token>:x-oauth-basic@github.com``) the password is a public
literal and the user is the token, so an HTTP URL (``git+http`` and
``git+https`` too) whose password is exactly ``x-oauth-basic`` is judged by
its user, read as a URL password is read (Fable's ruling on #3296, comment
7579530409, changes 6 and 7; change 6 amended in comment 7585182380). Any other scheme's password, a database's above all, is its credential
whatever it reads, whether the grammar types the URL ``DATABASE_URL``
(``redis``) or ``CREDENTIAL_URL`` (``sqlserver``).

Mutation: judge the password again and the placeholder rows error; drop the
scheme condition and the other-scheme rows warn."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

pytestmark = pytest.mark.unit

GITHUB = "git clone https://{}:x-oauth-basic@github.com/o/r.git"


def _level(text: str) -> str:
    errors, warnings = find_security_hazards(text)
    return "E" if errors else "W" if warnings else "-"


@pytest.mark.parametrize(
    "user",
    ["ghp_" + "X" * 36, "<token>", "$GITHUB_TOKEN", "${TOKEN}", ""],
)
def test_a_placeholder_token_as_the_user_warns(user):
    assert _level(GITHUB.format(user)) == "W"
    assert _level(GITHUB.format(user).replace("https", "HTTPS")) == "W"
    assert _level(f"pip install git+https://{user}:x-oauth-basic@github.com/o/r") == "W"
    assert _level(f"curl http://{user}:x-oauth-basic@ghe.local/api") == "W"
    assert _level(f"pip install git+http://{user}:x-oauth-basic@ghe.local/o/r") == "W"
    # after an escape the grammar's span starts at its letter (`nhttps://`)
    for escape in ("\\n", "\\t", "\\r"):
        line = '{"s": "clone:' + escape + "https://" + user + ':x-oauth-basic@h"}'
        assert _level(line) == "W"
    escaped = '{"url": "https:\\/\\/' + user + ':x-oauth-basic@github.com"}'
    assert _level(escaped) == "W"


@pytest.mark.parametrize(
    "user",
    [
        "0123456789abcdef" * 2 + "01234567",  # a classic token: no shape of its own
        "ghp_aB3dE5gH7jK9mN1pQ3rS5tU7vW9xY1zA2b3C",
        "hunter2",
        "ghp_",  # a bare prefix, as a bare-prefix password
        "Asia$unrise",
        "akiaxxx",
    ],
)
def test_a_real_token_as_the_user_errors(user):
    assert _level(GITHUB.format(user)) == "E"


@pytest.mark.parametrize(
    "url",
    [
        "redis://:x-oauth-basic@cache",
        "postgres://xxx:x-oauth-basic@db",
        "redis://$USER:x-oauth-basic@cache",
        # typed CREDENTIAL_URL by the grammar, not DATABASE_URL
        "sqlserver://<user>:x-oauth-basic@db",
        "mssql://<u>:x-oauth-basic@db",
        "clickhouse://<u>:x-oauth-basic@ch",
        "smtp://<u>:x-oauth-basic@mail",
        "ldap://<u>:x-oauth-basic@dir",
        "ftp://<u>:x-oauth-basic@files",
        '{"dsn": "sqlserver:\\/\\/<user>:x-oauth-basic@db"}',
        '{"dsn": "x\\nsqlserver://<user>:x-oauth-basic@db"}',
        # a letter is the scheme's own unless an escape's: `nhttps`, `\N`
        "nhttps://<token>:x-oauth-basic@h",
        '{"s": "x\\Nhttps://<token>:x-oauth-basic@h"}',
    ],
)
def test_another_schemes_password_is_its_credential(url):
    assert _level(url) == "E"


def test_only_the_literal_password_moves_the_judgement_to_the_user():
    # Positive control: the same placeholder user before any other password
    # is the password's judgement, a real one.
    assert _level("git clone https://<token>:x-oauth-basic@github.com") == "W"
    assert _level("git clone https://<token>:X-OAUTH-BASIC@github.com") == "E"
    assert _level("git clone https://<token>:hunter2@github.com") == "E"
