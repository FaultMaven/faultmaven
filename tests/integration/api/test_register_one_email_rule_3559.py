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
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from sqlalchemy import select

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.v1.dependencies import get_session_service
from faultmaven.bootstrap.data_init import _create_admin_user
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.settings import AuthMode
from faultmaven.infrastructure.auth.database_user_store import DatabaseUserStore
from faultmaven.infrastructure.persistence.models import UserModel
from faultmaven.infrastructure.persistence.user_repository import (
    PostgreSQLUserRepository,
    User,
    email_refusal,
)
from faultmaven.modules.auth.api import auth as auth_routes
from faultmaven.modules.auth.contracts import PLATFORM_ADMIN_ROLE_SET, SSOIdentity
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    ServiceAccountProvisioningError,
    provision_service_account_credential,
)
from faultmaven.modules.auth.domain.services.sso_login_service import SSOLoginService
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


async def test_a_sign_in_stores_the_form_a_registration_looks_up(api):
    ids = dict(user_id="u", username="kim", enterprise_id=STANDALONE_ENTERPRISE_ID)
    now = dict.fromkeys(("created_at", "updated_at"), datetime.now(UTC))
    kim = User(email="kim@example.com", display_name="Kim", **ids, **now)
    sign_in = SSOLoginService.__new__(SSOLoginService)
    sign_in._users = api.store.user_repository
    kim = await sign_in._users.create(kim)
    encoded = "kim@xn--bcher-kva.example"

    await sign_in._sync_profile(kim, SSOIdentity("workos", "s", encoded, True, "Kim"))

    assert (await api.rows())[0].email == "kim@b\u00fccher.example"
    answer = await api.register("other", encoded)
    assert (answer.status_code, len(await api.rows())) == (409, 1), answer.text


async def test_an_address_sent_in_its_other_form_stays_verified(api):
    ids = dict(user_id="u", username="kim", enterprise_id=STANDALONE_ENTERPRISE_ID)
    now = dict.fromkeys(("created_at", "updated_at"), datetime.now(UTC))
    fields = dict(email="kim@b\u00fccher.example", is_email_verified=True, **ids, **now)
    fields |= {"display_name": "Kim", "email_verified_at": now["created_at"]}
    sign_in = SSOLoginService.__new__(SSOLoginService)
    sign_in._users = api.store.user_repository
    kim = await sign_in._users.create(User(**fields))
    sent = SSOIdentity("workos", "s", "kim@xn--bcher-kva.example", False, "Kim")

    await sign_in._sync_profile(kim, sent)

    (row,) = await api.rows()
    assert (row.email, row.is_email_verified) == (fields["email"], True)
    assert row.email_verified_at is not None and row.last_login_at is not None


async def _provision(store, username, kind="service"):
    minted = AsyncMock(**{"generate_refresh_token.return_value": "credential"})
    return await provision_service_account_credential(
        username=username, user_store=store, token_generator=minted, account_kind=kind
    )


@pytest.mark.parametrize("kind", ["service", "individual"])
async def test_the_command_makes_no_account_under_an_address(api, kind):
    with pytest.raises(ServiceAccountProvisioningError, match="contains '@'"):
        await _provision(api.store, "bot@example.com", kind)
    assert await api.rows() == []

    await api.register("bot@example.com")
    made = await _provision(api.store, "bot@example.com", "individual")
    assert made.refresh_token == "credential"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("email", "k@example.com"),
        ("email", "k@sub.local.faultmaven"),
        ("email", "k@notlocal.faultmaven"),
        ("hashed_password", "x"),
        ("sso_provider", "workos"),
        ("roles", ["user", "admin"]),
        ("roles", ["user", "platform_admin"]),
    ],
)
async def test_a_person_never_becomes_a_service_account(api, column, value):
    await api.store.create_user("kim", enterprise_id=STANDALONE_ENTERPRISE_ID)
    kim = await api.store.user_repository.get_by_username("kim")
    setattr(kim, column, value)
    await api.store.user_repository.save(kim)
    before = await api.rows()

    with pytest.raises(ServiceAccountProvisioningError, match="cannot become"):
        await _provision(api.store, "kim")
    assert await api.rows() == before


async def test_the_default_admin_never_becomes_a_service_account(api):
    admin = await _create_admin_user(api.store)
    admin.roles = list(PLATFORM_ADMIN_ROLE_SET)
    await api.store.update_user(admin)
    before = await api.rows()

    with pytest.raises(ServiceAccountProvisioningError, match="administrator role"):
        await _provision(api.store, "admin")
    assert await api.rows() == before


async def test_an_agent_made_with_a_local_address_is_converted(api):
    answer = await api.register("slack-agent", "slack-agent@local.faultmaven")

    moved = (await _provision(api.store, "slack-agent")).user
    (row,) = await api.rows()
    assert (moved.user_id, row.account_kind) == (row.user_id, "service")
    assert row.user_id == answer.json()["user"]["user_id"]


async def test_an_account_the_command_made_gets_its_kind_back(api):
    made = (await _provision(api.store, "slack-agent")).user
    made.account_kind, made.service_channel = "individual", None
    await api.store.update_user(made)

    assert (await _provision(api.store, "slack-agent")).refresh_token == "credential"
    (row,) = await api.rows()
    assert (row.account_kind, row.service_channel) == ("service", "slack")


def _create_user_py(cwd, *argv, **env):
    """The script over the test's database file, and the accounts it left."""
    file = cwd / "cases.db"
    env |= {"FAULTMAVEN_SKIP_DOTENV": "1"}
    env |= {"DATABASE_URL": f"sqlite+aiosqlite:///{file}"}
    script = Path(__file__).parents[3] / "scripts/auth/create_user.py"
    run = dict(cwd=cwd, env=env, input="kim\n\n\n\nyes\n", capture_output=True)
    done = subprocess.run([sys.executable, script, *argv], text=True, **run)
    with sqlite3.connect(file) as db:
        return done, list(db.execute("SELECT username, dev_roles FROM users"))


def test_create_user_py_stores_the_account_with_its_role(case_db_session, tmp_path):
    argv = ("--username", "carol", "--role", "platform_admin")
    done, rows = _create_user_py(tmp_path, *argv)

    assert done.returncode == 0, done.stdout
    assert rows == [("carol", '["user", "admin", "platform_admin"]')]


@pytest.mark.parametrize("argv", [("--username", "kim"), ("--interactive",), ()])
def test_create_user_py_creates_nothing_at_oauth(case_db_session, tmp_path, argv):
    pem, key = serialization.Encoding.PEM, rsa.generate_private_key(65537, 2048)
    pkcs8, plain = serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    (tmp_path / "x.pem").write_bytes(key.private_bytes(pem, pkcs8, plain))
    (tmp_path / "y.pem").write_bytes(key.public_key().public_bytes(pem, spki))
    env = {"JWT_PRIVATE_KEY_PATH": "x.pem", "JWT_PUBLIC_KEY_PATH": "y.pem"}
    env |= {"AUTH_MODE": "oauth", "OAUTH_ENABLED": "true"}
    done, rows = _create_user_py(tmp_path, *argv, **env)

    assert (done.returncode, done.stdout, rows) == (1, "", []), done.stderr
    for named in ("not 'local'", "account-provisioning.md", "fm-provision-service"):
        assert named in done.stderr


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
