"""A key that says only half (``Key.look``: `auth`, `app_key`) is judged by its
value's look; a value without that look is a text like any other, and what it
holds is read."""

import pytest

from faultmaven.infrastructure.security.secrets.engine import find_secrets

pytestmark = [pytest.mark.unit, pytest.mark.security]

LOGIN = "dXNlcjpodW50ZXIyeDk="  # user:hunter2x9
TOKEN = "q8Zr2mNx7Lw4Kt9Bv3Hd6Ys1"


def _found(text: str) -> list[str]:
    return [text[s.start : s.end] for s in find_secrets(text)]


@pytest.mark.parametrize(
    "text",
    [
        "auth: password=hunter2x9",
        'auth: "mysql --password=hunter2x9 -h db"',
        "auth: |\n  export DB_PASSWORD=hunter2x9",
        "auth: >\n  run --password hunter2x9",
        '{"auth": "password=hunter2x9 user=bob"}',
        '{"auth": ["password=hunter2x9"]}',
        '{"auth": ["--password", "hunter2x9"]}',
        '{"auth": "{\\"password\\": \\"hunter2x9\\"}"}',
        'error {"auth": "password=hunter2x9 user=bob"',
        'app_key: "password=hunter2x9 user=bob"',
        "auth:\n  password=hunter2x9",
    ],
)
def test_a_value_without_the_look_is_read_as_text(text):
    assert _found(text) == ["hunter2x9"]


@pytest.mark.parametrize(
    "text, secret",
    [
        (f"auth: {LOGIN}", LOGIN),
        (f'auth = os.getenv("AUTH", "{LOGIN}")', LOGIN),
        (f"auth: !!str {LOGIN}", LOGIN),
        (f"auth:\n  - {LOGIN}", LOGIN),
        (f"auth: |\n  {LOGIN}\n", LOGIN),
        (f"app_key: {TOKEN}", TOKEN),
    ],
)
def test_a_value_with_the_look_is_the_secret(text, secret):
    assert _found(text) == [secret]


@pytest.mark.parametrize("text", ["auth: basic", "auth: true", 'auth: "a b"', "auth="])
def test_a_value_of_neither_kind_is_left_alone(text):
    assert _found(text) == []
