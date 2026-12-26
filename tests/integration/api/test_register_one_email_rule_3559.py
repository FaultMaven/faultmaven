"""Registration stores an address the account can hold, or refuses it (#3559)."""

import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.v1.dependencies import get_session_service
from faultmaven.bootstrap.data_init import _create_admin_user
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.settings import AuthMode
from faultmaven.exceptions import ValidationException
from faultmaven.infrastructure.auth.database_user_store import DatabaseUserStore
from faultmaven.infrastructure.persistence.models import UserModel
from faultmaven.infrastructure.persistence.user_repository import (
    PostgreSQLUserRepository,
    User,
    email_refusal,
)
from faultmaven.modules.auth.api import auth as auth_routes
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    ServiceAccountProvisioningError,
    provision_service_account_credential,
)
from tests.utils import InMemoryRevocationStore

pytestmark = pytest.mark.integration


@pytest.fixture
async def api(case_db_session, session_service):
    """The served route over the real store, on SQLite; only the mint is a stub."""

    async def rows():
        return (await case_db_session.execute(select(UserModel.__table__))).all()

    async def register(username, email=None):
        body = {"username": username, "email": email}
        return await http.post("/api/v1/auth/register", json=body)

    auth = SimpleNamespace(auth_mode=AuthMode.LOCAL, jwt_access_token_expire_minutes=15)
    tokens = AsyncMock()
    tokens.generate_token_pair.return_value = ("access", "refresh")
    app = FastAPI(exception_handlers=get_exception_handlers())
    app.include_router(auth_routes.router, prefix="/api/v1")
    store = DatabaseUserStore(PostgreSQLUserRepository(case_db_session))
    app.state.user_store = store
    app.state.token_revocation_store = InMemoryRevocationStore()
    app.dependency_overrides[get_session_service] = lambda: session_service
    with (
        patch.object(auth_routes, "get_settings", lambda: SimpleNamespace(auth=auth)),
        patch.object(auth_routes, "_build_local_jwt_generator", lambda _: tokens),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            yield SimpleNamespace(register=register, rows=rows, store=store, app=app)


RESERVED = "special-use or reserved name"
ADVICE = "Give an email address, or use another username."


@pytest.mark.parametrize(
    ("username", "email", "reason"),
    [
        ("kim", "john.doe@faultmaven.local", RESERVED),
        ("kim", "kim@example..com", "two periods in a row"),
        ("kim", f"{'k' * 250}@example.com", "longer than 255 characters"),
        ("kim@corp.local", None, RESERVED),
        (".kim", None, "cannot start with a period"),
        ("kim.", None, "a period immediately before the @-sign"),
        ("a..b", None, "two periods in a row"),
    ],
)
async def test_an_unusable_address_is_refused(api, username, email, reason):
    answer = await api.register(username, email)

    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert reason in detail and "nvalid" not in detail
    assert detail.endswith(ADVICE) == (email is None)
    assert await api.rows() == []
    assert (await api.register(username, "kim@example.com")).status_code == 201


async def test_an_address_username_is_the_email(api):
    answer = await api.register("Kim@Example.com")

    assert answer.status_code == 201, answer.text
    (row,) = await api.rows()
    assert (row.email, row.is_email_verified) == ("kim@example.com", False)


@pytest.mark.parametrize(
    "body", [("kim@example.com",), ("kim", "Kim <kim@example.com>")]
)
async def test_an_address_held_in_another_letter_case_is_refused(api, body):
    now = dict.fromkeys(("created_at", "updated_at"), datetime.now(UTC))
    ids = dict(user_id="u", username="held", enterprise_id=STANDALONE_ENTERPRISE_ID)
    held = User(email="KIM@example.com", display_name="Held", **ids, **now)
    await api.store.user_repository.create(held)

    answer = await api.register(*body)

    assert (answer.status_code, len(await api.rows())) == (409, 1), answer.text


async def _provision(store, username):
    minted = AsyncMock(**{"generate_refresh_token.return_value": "credential"})
    return await provision_service_account_credential(
        username=username, user_store=store, token_generator=minted
    )


async def test_a_service_account_never_holds_an_address(api):
    with pytest.raises(ValidationException, match="a service account cannot have"):
        await _provision(api.store, "bot@example.com")
    assert await api.rows() == []


@pytest.mark.parametrize(
    ("column", "value"),
    [("email", "k@example.com"), ("hashed_password", "x"), ("sso_provider", "workos")],
)
async def test_a_person_never_becomes_a_service_account(api, column, value):
    await api.store.create_user("kim", enterprise_id=STANDALONE_ENTERPRISE_ID)
    kim = await api.store.user_repository.get_by_username("kim")
    setattr(kim, column, value)
    await api.store.user_repository.save(kim)
    before = await api.rows()

    with pytest.raises(ServiceAccountProvisioningError, match="belongs to a person"):
        await _provision(api.store, "kim")
    assert await api.rows() == before


async def test_an_account_the_command_made_gets_its_kind_back(api):
    made = (await _provision(api.store, "slack-agent")).user
    made.account_kind, made.service_channel = "individual", None
    await api.store.update_user(made)

    assert (await _provision(api.store, "slack-agent")).refresh_token == "credential"
    (row,) = await api.rows()
    assert (row.account_kind, row.service_channel) == ("service", "slack")


def test_create_user_py_stores_the_account_with_its_role(case_db_session, tmp_path):
    file = tmp_path / "cases.db"
    env = {"FAULTMAVEN_SKIP_DOTENV": "1", "DATABASE_URL": f"sqlite+aiosqlite:///{file}"}
    script = Path(__file__).parents[3] / "scripts/auth/create_user.py"
    argv = [sys.executable, script, "--username", "carol", "--role", "platform_admin"]
    done = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True)

    assert done.returncode == 0, done.stdout
    with sqlite3.connect(file) as db:
        (row,) = db.execute("SELECT username, dev_roles FROM users")
    assert row == ("carol", '["user", "admin", "platform_admin"]')


async def test_every_published_example_works(api):
    schemas = api.app.openapi()["components"]["schemas"]
    examples = [s["example"] for s in schemas.values() if "example" in s]
    emails = [e.get("user", e).get("email") for e in examples]
    assert [email_refusal(e) for e in emails if e] == [None] * 4

    example = schemas["DevLoginRequest"]["example"]
    answer = await api.register(example["username"], example["email"])
    assert answer.status_code == 201, answer.text


async def test_the_addresses_made_here_stay_storable(api):
    answer = await api.register("kim")
    assert answer.json()["user"]["email"] == "kim@faultmaven.example"
    assert (await _create_admin_user(api.store)).email == "admin@local.faultmaven"
