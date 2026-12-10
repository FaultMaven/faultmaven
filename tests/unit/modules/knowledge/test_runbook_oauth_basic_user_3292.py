"""#3292: in GitHub's token-as-user clone URL
(``https://<token>:x-oauth-basic@github.com``) the password is a public
literal and the user is the token, so a credential URL whose password is
exactly ``x-oauth-basic`` is judged by its user, read as a URL password is
read (Fable's ruling on #3296, comment 7579530409, changes 6 and 7). A
database URL's password is its credential whatever it reads.

Mutation: judge the password again and the placeholder rows error; drop the
``CREDENTIAL_URL`` condition and the database rows warn."""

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
    ],
)
def test_a_database_urls_password_is_its_credential(url):
    assert _level(url) == "E"


def test_only_the_literal_password_moves_the_judgement_to_the_user():
    # Positive control: the same placeholder user before any other password
    # is the password's judgement, a real one.
    assert _level("git clone https://<token>:x-oauth-basic@github.com") == "W"
    assert _level("git clone https://<token>:X-OAUTH-BASIC@github.com") == "E"
    assert _level("git clone https://<token>:hunter2@github.com") == "E"
