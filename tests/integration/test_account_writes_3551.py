"""Saving an account writes only what its writer changed (#3551).

An account is read, changed by another writer, then saved by the first, through
the sessionless repository production composes: on a SQLite file, and on the
PostgreSQL that ``DATABASE_URL`` names (migrated; see
``tests/integration/test_user_list_paging_postgres.py`` for a local one).
"""

from __future__ import annotations

import dataclasses
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.encoders import jsonable_encoder
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.settings import AuthSettings
from faultmaven.exceptions import (
    ACCOUNT_CHANGED,
    ConflictError,
    NotFoundError,
)
from faultmaven.infrastructure.auth.database_user_store import DatabaseUserStore
from faultmaven.infrastructure.persistence import account_anchor, database
from faultmaven.infrastructure.persistence.account_anchor import (
    AnchorKind,
    AnchorState,
)
from faultmaven.infrastructure.persistence.models import (
    Base,
    EnterpriseModel,
    UserModel,
)
from faultmaven.infrastructure.persistence.user_repository import (
    PostgreSQLUserRepository,
    SessionlessUserRepository,
    User,
)
from faultmaven.models.exceptions import InvalidGrantError
from faultmaven.modules.auth.contracts import SSOIdentity
from faultmaven.modules.auth.domain.services.jwt_token_generator import (
    RS256JWTTokenGenerator,
)
from faultmaven.modules.auth.domain.services.oauth_service import OAuthServiceImpl
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    SERVICE_CLIENT_ID,
    ServiceAccountProvisioningError,
    provision_service_account_credential,
)
from faultmaven.modules.auth.domain.services.sso_login_service import SSOLoginService
from faultmaven.modules.auth.domain.services.user_service import UserService
from faultmaven.providers.tenancy import factory
from tests.utils import InMemoryRevocationStore

pytestmark = pytest.mark.integration

U = "aaaaaaaa-0000-0000-0000-000000000001"
E1, E2, E3 = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-0000-0000-000000000000" for n in "123")
NOW = datetime(2026, 12, 1, tzinfo=UTC)
IDENTITY = SSOIdentity("workos", "subject-1", "sam-3551@example.com", True, "Samuel")


def _account(**fields) -> User:
    values = dict(
        user_id=U,
        username="sam-3551",
        email="sam-3551@example.com",
        display_name="Sam Stone",
        enterprise_id=E1,
        hashed_password="OLD",
        is_email_verified=True,
        email_verified_at=NOW,
        roles=["user", "admin"],
        created_at=NOW,
        updated_at=NOW,
    )
    return User(**{**values, **fields})


_POSTGRES = os.environ.get("DATABASE_URL", "").startswith("postgresql")


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=[
                pytest.mark.postgres,
                pytest.mark.skipif(not _POSTGRES, reason="PostgreSQL-only"),
            ],
        ),
    ]
)
async def accounts(request, tmp_path, monkeypatch):
    """The repository over one stored account, with ``sql`` for the other writer
    and ``row`` for what is stored."""
    sqlite = request.param == "sqlite"
    file = f"sqlite+aiosqlite:///{tmp_path / 'accounts.db'}"
    engine = create_async_engine(file if sqlite else os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _session(database_url=None):
        async with sessions() as session:
            yield session

    monkeypatch.setattr(database, "get_db_session", _session)
    repo = SessionlessUserRepository()
    enterprises = EnterpriseModel.__table__

    async def sql(assignments: str) -> None:
        change = text(f"UPDATE users SET {assignments} WHERE user_id = '{U}'")
        async with engine.begin() as conn:
            await conn.execute(change)

    async def retire(enterprise_id: str) -> None:
        change = update(enterprises).where(enterprises.c.enterprise_id == enterprise_id)
        async with engine.begin() as conn:
            await conn.execute(change.values(deleted_at=NOW))

    async def mark(enterprise_id: str) -> None:
        change = update(enterprises).where(enterprises.c.enterprise_id == enterprise_id)
        async with engine.begin() as conn:
            await conn.execute(change.values(deleting_since=NOW))

    async def row() -> dict:
        stored = select(UserModel.__table__).where(UserModel.user_id == U)
        async with engine.connect() as conn:
            return dict((await conn.execute(stored)).mappings().one_or_none() or {})

    async with engine.begin() as conn:
        if sqlite:
            await conn.run_sync(Base.metadata.create_all)
        for e in (E1, E2, E3):
            values = dict(enterprise_id=e, name=e, slug=e)
            await conn.execute(insert(enterprises).values(**values))
    try:
        await repo.create(_account())
        yield SimpleNamespace(repo=repo, sql=sql, row=row, retire=retire, mark=mark)
    finally:
        # The other accounts go with their enterprises (ON DELETE CASCADE).
        async with engine.begin() as conn:
            await conn.execute(delete(UserModel).where(UserModel.user_id == U))
            ours = enterprises.c.enterprise_id.in_([E1, E2, E3])
            await conn.execute(delete(enterprises).where(ours))
        await engine.dispose()


def _login(repo) -> SSOLoginService:
    service = SSOLoginService.__new__(SSOLoginService)
    service._users = repo
    return service


# --- a change made in between stands -----------------------------------------


async def test_a_login_leaves_a_deactivation_standing(accounts):
    user = await accounts.repo.get(U)
    await accounts.sql("is_active = false, deleted_at = '2026-12-02', dev_roles = '[]'")

    await _login(accounts.repo)._sync_profile(user, IDENTITY)

    row = await accounts.row()
    assert not row["is_active"] and row["deleted_at"] and row["dev_roles"] == "[]"
    assert row["display_name"] == "Samuel" and row["last_login_at"]
    # The caller answers from the row, not from the copy it loaded.
    assert user.is_active is False


async def test_a_deactivation_leaves_a_role_removal_and_a_password_standing(accounts):
    service = UserService(accounts.repo, AsyncMock())

    async def hand_back(user_id, actor_user_id, phase):
        if phase == "before":
            await accounts.sql("dev_roles = '[\"viewer\"]', hashed_password = 'NEW'")

    service._release_driven_cases = hand_back
    returned = await service.deactivate_user(U)

    row = await accounts.row()
    assert not row["is_active"] and row["deleted_at"]
    assert (row["dev_roles"], row["hashed_password"]) == ('["viewer"]', "NEW")
    assert returned.roles == ["viewer"]


async def test_a_dev_user_saved_twice_leaves_a_deactivation_standing(accounts):
    store = DatabaseUserStore(accounts.repo)
    user = await store.get_user(U)
    await accounts.sql("is_active = false, deleted_at = '2026-12-02'")

    for name in ("First Name", "Second Name"):
        user.display_name = name
        await store.update_user(user)

    row = await accounts.row()
    assert (row["is_active"], row["display_name"]) == (False, "Second Name")


async def test_a_save_after_a_delete_inserts_nothing(accounts):
    user = await accounts.repo.get(U)
    await accounts.repo.delete(U)

    user.display_name = "Back Again"
    with pytest.raises(NotFoundError):
        await accounts.repo.save(user)

    assert await accounts.row() == {}


# --- a value computed from the old one is refused ----------------------------


@pytest.mark.parametrize("action, role", [("assign", "member"), ("remove", "admin")])
async def test_a_role_change_beside_another_is_a_conflict(
    accounts, monkeypatch, action, role
):
    service = UserService(accounts.repo, AsyncMock())
    read = accounts.repo.get

    async def read_then_the_other_writer(user_id):
        user = await read(user_id)
        await accounts.sql("dev_roles = '[\"viewer\"]'")
        return user

    monkeypatch.setattr(accounts.repo, "get", read_then_the_other_writer)
    with pytest.raises(ConflictError, match="Reload the account and try") as conflict:
        await getattr(service, f"{action}_role")(U, role, E1, "operator-1")

    assert conflict.value.error_code == ACCOUNT_CHANGED
    assert (await accounts.row())["dev_roles"] == '["viewer"]'
    service.auth_service.revoke_user_tokens.assert_not_awaited()


async def test_an_anchor_move_beside_another_is_refused(accounts):
    user = await accounts.repo.get(U)
    await accounts.sql(f"enterprise_id = '{E3}'")

    assert not await _move(accounts.repo, user)

    assert (await accounts.row())["enterprise_id"] == E3


async def _move(repo, user) -> bool:
    with patch.object(
        account_anchor,
        "read_anchor",
        AsyncMock(return_value=AnchorState(AnchorKind.LIVE, E1, None)),
    ):
        return await account_anchor.move_account_anchor(
            repo,
            user,
            to_enterprise_id=E2,
            destination_is_personal=False,
            own_live_personal=True,
        )


# --- what the rule must not refuse -------------------------------------------


async def test_a_login_that_moves_the_anchor_saves_twice(accounts):
    user = await accounts.repo.get(U)
    user.organization_id = "org-runtime"

    assert await _move(accounts.repo, user)
    assert (await accounts.row())["enterprise_id"] == E2
    # The second save starts from the row the first left, not from the read.
    await accounts.sql(f"enterprise_id = '{E3}'")
    await _login(accounts.repo)._sync_profile(user, IDENTITY)

    row = await accounts.row()
    assert (row["enterprise_id"], row["display_name"]) == (E3, "Samuel")
    assert row["last_login_at"]
    assert user.organization_id == "org-runtime"


async def test_two_replicas_granting_the_same_roles_both_succeed(accounts):
    store = DatabaseUserStore(accounts.repo)
    replicas = [await store.get_user(U), await store.get_user(U)]

    for replica in replicas:
        replica.roles = replica.roles + ["platform_admin"]
        await store.update_user(replica)

    assert (await accounts.row())["dev_roles"] == '["user", "admin", "platform_admin"]'


@pytest.mark.parametrize("stored", ["NULL", "'{broken'", "'[ \"user\" ]'"])
async def test_roles_can_be_changed_whatever_text_holds_them(accounts, stored):
    await accounts.sql(f"dev_roles = {stored}")
    store = DatabaseUserStore(accounts.repo)
    user = await store.get_user(U)

    user.display_name = "Renamed"
    await store.update_user(user)
    unchanged = (await accounts.row())["dev_roles"]
    user.roles = ["viewer"]
    await store.update_user(user)

    assert unchanged == (None if stored == "NULL" else stored.strip("'"))
    assert (await accounts.row())["dev_roles"] == '["viewer"]'


async def test_a_role_list_changed_in_place_is_written(accounts):
    """As ``fm-demote-platform-admin`` does it."""
    store = DatabaseUserStore(accounts.repo)
    user = await store.get_user(U)
    user.roles.remove("admin")
    await store.update_user(user)

    account = await accounts.repo.get(U)
    account.roles.append("viewer")
    await accounts.repo.save(account)

    assert (await accounts.row())["dev_roles"] == '["user", "viewer"]'


async def test_deactivating_an_inactive_copy_beside_an_activation(accounts):
    await accounts.sql("is_active = false, deleted_at = '2026-12-02'")
    copy = await accounts.repo.get(U)
    await accounts.sql("is_active = true, deleted_at = NULL")

    copy.is_active, copy.deleted_at = False, NOW
    await accounts.repo.save(copy)

    row = await accounts.row()
    assert not row["is_active"] and row["deleted_at"]


CHANGES = dict(
    username="samuel",
    email="samuel@example.com",
    display_name="Samuel",
    enterprise_id=E2,
    hashed_password="NEW",
    is_active=False,
    is_email_verified=False,
    email_verified_at=None,
    avatar_url="https://example.com/a.png",
    timezone="Europe/Paris",
    locale="fr-FR",
    sso_provider="workos",
    sso_provider_id="subject-1",
    last_login_at=NOW,
    last_password_change_at=NOW,
    deleted_at=NOW,
    roles=["viewer"],
    account_kind="service",
    service_channel="slack",
)


@pytest.mark.parametrize("field", CHANGES)
async def test_an_uncontended_change_is_stored_alone(accounts, field):
    before = await accounts.repo.get(U)
    user = await accounts.repo.get(U)

    setattr(user, field, CHANGES[field])
    await accounts.repo.update(user)

    after = await accounts.repo.get(U)
    assert after == user and after.updated_at > before.updated_at
    moved = {f for f in User.model_fields if getattr(after, f) != getattr(before, f)}
    assert moved == {field, "updated_at"}


async def test_a_runbook_preference_is_stored_and_cleared(accounts):
    """NULL is the deployment's default, so clearing one stores NULL."""
    service = UserService(user_repo=accounts.repo, auth_service=MagicMock())
    for on, built_in in ((False, True), (True, False), (None, None)):
        await service.set_runbook_preferences(
            U, use_runbooks=on, use_builtin_runbooks=built_in
        )
        stored = await accounts.repo.get(U)
        assert (stored.use_runbooks, stored.use_builtin_runbooks) == (on, built_in)
    assert (await accounts.row())["use_runbooks"] is None


@pytest.mark.parametrize("field", ["email", "username"])
async def test_an_address_or_name_another_account_holds_is_refused(accounts, field):
    other = _account(user_id="other", username="kim", email="kim@example.com")
    await accounts.repo.create(other)
    user = await accounts.repo.get(U)

    setattr(user, field, getattr(other, field).upper())
    with pytest.raises(ConflictError, match="already"):
        await accounts.repo.update(user)


# --- a unique key taken between the check and the write (#3557) ---------------

KIM = dict(username="kim", email="kim@example.com", sso_provider_id="subject-kim")
LEE = dict(username="lee", email="lee@example.com", sso_provider_id="subject-lee")


@pytest.mark.parametrize(
    "write, key, message",
    [
        ("create", "email", "Email already registered"),
        ("create", "username", "Username already taken"),
        ("create", "sso_provider_id", "Sign-in identity already registered"),
        ("update", "email", "Email already in use"),
        ("update", "username", "Username already taken"),
    ],
)
async def test_a_key_another_writer_takes_first_is_a_conflict(
    accounts, monkeypatch, write, key, message
):
    """Kim's is stored after the checks. Then the same object saves a free key."""
    user = _account(user_id="new", sso_provider="workos", **LEE)
    if write == "update":
        user = await accounts.repo.get(U)
    user.display_name = "Samuel"
    free = getattr(user, key)
    setattr(user, key, KIM[key])
    save = PostgreSQLUserRepository.save

    async def other_first(self, user):
        monkeypatch.setattr(PostgreSQLUserRepository, "save", save)
        await accounts.repo.save(_account(user_id="kim", sso_provider="workos", **KIM))
        return await save(self, user)

    monkeypatch.setattr(PostgreSQLUserRepository, "save", other_first)
    async with database.get_db_session() as session:
        repo = PostgreSQLUserRepository(session)
        with pytest.raises(ConflictError, match=message) as conflict:
            await getattr(repo, write)(user)
        assert conflict.value.error_code is None  # not ACCOUNT_CHANGED
        assert conflict.value.conflict_reason.startswith("duplicate_")
        stored = await repo.get(user.user_id)
        assert stored is None or stored.display_name == "Sam Stone"

        setattr(user, key, free)
        await getattr(repo, write)(user)
        assert (await repo.get(user.user_id)).display_name == "Samuel"


@pytest.mark.parametrize("name", ["lee", "Lee"])
async def test_a_generated_address_another_account_holds_is_a_conflict(accounts, name):
    """In any letter case, which the unique index would let through."""
    store, held = DatabaseUserStore(accounts.repo), "lee@faultmaven.example"
    bob = await store.create_user("bob", held, enterprise_id=E1)

    with pytest.raises(ConflictError, match=f"generated for '{name}'") as conflict:
        await store.create_user(name, enterprise_id=E1)

    assert conflict.value.conflict_reason == "duplicate_email"
    assert (await store.get_user_by_email(held)).user_id == bob.user_id
    kim = await store.create_user("Kim", enterprise_id=E1)  # a free one
    assert kim.email == "Kim@faultmaven.example"


@pytest.mark.parametrize("bad", [{"display_name": " "}, {"enterprise_id": "missing"}])
async def test_another_integrity_error_leaves_as_itself(accounts, request, bad):
    """Both accounts have no sign-in identity, which is not one they share."""
    if "enterprise_id" in bad and request.node.callspec.params["accounts"] == "sqlite":
        pytest.skip("this SQLite does not enforce foreign keys")
    new = _account(**{**LEE, "user_id": "new", "sso_provider_id": None, **bad})

    with pytest.raises(IntegrityError):
        await accounts.repo.create(new)


# --- a service account serves one enterprise ---------------------------------


@pytest.fixture
async def agents(accounts, monkeypatch):
    """``fm-provision-service-account`` over the stored account, and the agent's
    refresh: ``provision`` answers a refresh token, ``claim`` the enterprise that
    token's next refresh is minted for."""
    # With a password, a real address or an admin role it would be refused.
    agent = "email = 'sam-3551@faultmaven.example', dev_roles = '[\"user\"]'"
    await accounts.sql(f"{agent}, hashed_password = NULL")
    monkeypatch.setattr(
        factory, "requested_tenant_provider", lambda: factory.BUILTIN_MULTI
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = serialization.Encoding.PEM
    generator = RS256JWTTokenGenerator(
        private_key=key.private_bytes(
            pem,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode(),
        public_key=key.public_key()
        .public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode(),
        revocation_store=InMemoryRevocationStore(),
        access_token_expire_minutes=15,
        refresh_token_expire_days=7,
        issuer="faultmaven",
        audience="faultmaven-api",
    )
    oauth = OAuthServiceImpl(
        code_repository=None,
        user_repository=accounts.repo,
        token_generator=generator,
        settings=AuthSettings(auth_mode="oauth", oauth_enabled=True),
    )

    async def provision(enterprise_id, **options) -> str:
        credential = await provision_service_account_credential(
            username="sam-3551",
            user_store=DatabaseUserStore(accounts.repo),
            enterprise_id=enterprise_id,
            client_id=SERVICE_CLIENT_ID,
            **{"token_generator": generator, **options},
        )
        return credential.refresh_token

    async def claim(refresh_token) -> str:
        tokens = await oauth.refresh_access_token(refresh_token, SERVICE_CLIENT_ID)
        claims = jwt.decode(tokens.access_token, options={"verify_signature": False})
        return claims["enterprise_id"]

    return SimpleNamespace(provision=provision, claim=claim)


@pytest.mark.parametrize("retired", [False, True])
async def test_an_account_of_another_enterprise_is_not_moved(accounts, agents, retired):
    first = await agents.provision(E1)
    if retired:
        await accounts.retire(E1)
    before, generator = await accounts.row(), AsyncMock()

    with pytest.raises(ServiceAccountProvisioningError) as refusal:
        await agents.provision(E2, account_kind="individual", token_generator=generator)

    for named in ("sam-3551", E1, E2, "serves one enterprise", "another username"):
        assert named in str(refusal.value)
    assert await accounts.row() == before
    generator.generate_refresh_token.assert_not_awaited()
    if retired:
        with pytest.raises(InvalidGrantError, match="ENTERPRISE_UNAVAILABLE"):
            await agents.claim(first)
    else:
        assert await agents.claim(first) == E1


async def test_an_account_on_the_sentinel_is_moved_with_its_credential(
    accounts, agents, monkeypatch
):
    await accounts.sql(f"enterprise_id = '{STANDALONE_ENTERPRISE_ID}'")
    with monkeypatch.context() as single_tenant:
        single_tenant.setattr(
            factory, "requested_tenant_provider", lambda: factory.BUILTIN_SINGLE
        )
        older = await agents.provision(None, account_kind="individual")

    newer = await agents.provision(E2)

    row = await accounts.row()
    assert row["enterprise_id"] == E2
    assert (row["account_kind"], row["service_channel"]) == ("service", "slack")
    assert [await agents.claim(older), await agents.claim(newer)] == [E2, E2]


@pytest.mark.parametrize("stored", [True, False], ids=["moved", "created"])
async def test_no_credential_for_an_enterprise_being_erased(accounts, agents, stored):
    """#3569. The command prints the refusal's sentence."""
    home = f"enterprise_id = '{STANDALONE_ENTERPRISE_ID}'"
    another = f"{home}, username = 'another', email = 'another@example.com'"
    await accounts.sql(home if stored else another)
    await accounts.mark(E2)
    before, generator = await accounts.row(), AsyncMock()

    with pytest.raises(ConflictError, match="The enterprise is being erased"):
        await agents.provision(E2, token_generator=generator)

    assert await accounts.row() == before
    assert await accounts.repo.count_users(E2) == 0
    generator.generate_refresh_token.assert_not_awaited()


async def test_a_single_tenant_run_sets_the_one_enterprise_there_is(
    accounts, agents, monkeypatch
):
    monkeypatch.setattr(
        factory, "requested_tenant_provider", lambda: factory.BUILTIN_SINGLE
    )
    await agents.provision(None)

    assert (await accounts.row())["enterprise_id"] == STANDALONE_ENTERPRISE_ID


async def test_the_same_enterprise_is_issued_another_credential(accounts, agents):
    first = await agents.provision(E1)
    await accounts.sql("service_channel = NULL")

    second = await agents.provision(E1)

    assert (await accounts.row())["service_channel"] == "slack"
    assert [await agents.claim(first), await agents.claim(second)] == [E1, E1]


async def test_an_account_moved_during_the_correction_is_issued_nothing(
    accounts, agents, monkeypatch
):
    await accounts.sql("service_channel = NULL")
    read = DatabaseUserStore.get_user_by_username

    async def read_then_moved(store, username):
        user = await read(store, username)
        await accounts.sql(f"enterprise_id = '{E2}'")
        return user

    monkeypatch.setattr(DatabaseUserStore, "get_user_by_username", read_then_moved)
    generator = AsyncMock()

    with pytest.raises(ServiceAccountProvisioningError, match="moved to enterprise"):
        await agents.provision(E1, token_generator=generator)

    assert (await accounts.row())["enterprise_id"] == E2
    generator.generate_refresh_token.assert_not_awaited()


# --- what an object read from the database gives away ------------------------


async def test_a_read_account_equals_a_built_one_and_hides_its_password(accounts):
    read = await accounts.repo.get(U)
    assert read == User(**read.model_dump())

    dev_user = await DatabaseUserStore(accounts.repo).get_user(U)
    assert dev_user.stored.hashed_password == "OLD"
    fields = {field.name for field in dataclasses.fields(dev_user)}
    for sent in (dataclasses.asdict(dev_user), jsonable_encoder(dev_user)):
        assert set(sent) == fields and "OLD" not in str(sent)
    assert "stored" not in fields | set(dev_user.to_dict())
    assert "OLD" not in f"{dev_user!r}{dev_user.to_dict()}"
    built = type(dev_user).from_dict(dev_user.to_dict())
    built.created_at = dev_user.created_at
    assert dev_user == built


async def test_a_replaced_copy_is_written_over_the_row_as_it_is_now(accounts):
    store = DatabaseUserStore(accounts.repo)
    copy = dataclasses.replace(await store.get_user(U), display_name="Renamed")
    await accounts.sql("dev_roles = '[\"viewer\"]', hashed_password = 'NEW'")

    assert copy.stored is None
    await store.update_user(copy)

    row = await accounts.row()
    assert (row["display_name"], row["hashed_password"]) == ("Renamed", "NEW")
    assert row["dev_roles"] == '["user", "admin"]'
