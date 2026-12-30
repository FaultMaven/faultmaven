"""A log line names a person or a group by id, never by name (#3620).

Principles §7, "What a log line may hold", rule 1. Each case drives real code with
:data:`MARKER` in the username, email address, display name, email domain or group
name, and renders every record at DEBUG through the chain's formatter.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis as fakeredis_aio
import pytest
from fastapi import HTTPException

from faultmaven.api.operator_user_scope import OperatorUserScope
from faultmaven.bootstrap.data_init import _create_admin_user, assign_operator_roles
from faultmaven.exceptions import UserLookupFailed
from faultmaven.infrastructure.auth.database_user_store import DatabaseUserStore
from faultmaven.infrastructure.auth.user_store import RedisUserStore
from faultmaven.infrastructure.persistence import (
    enterprise_repository,
    organization_repository,
)
from faultmaven.infrastructure.persistence import user_repository as accounts
from faultmaven.models.interfaces_user import Organization
from faultmaven.modules.auth.api import auth as auth_routes
from faultmaven.modules.auth.domain.models.api_auth import DevLoginRequest
from faultmaven.modules.auth.domain.personal_tenant import domain_enterprise_slug
from faultmaven.modules.auth.domain.services import user_service as user_module
from tests.unit.infrastructure.llm import test_log_lines_name_exceptions_2889 as named
from tests.unit.infrastructure.persistence import test_enterprise_repository as ents
from tests.unit.infrastructure.persistence import test_team_repository as teams
from tests.unit.modules.auth import test_oauth_pkce_tenancy_claims as pkce
from tests.unit.modules.auth import test_revocation_basis_2050 as revocation
from tests.unit.modules.auth import test_signup_writes_nothing_when_refused as signup
from tests.unit.modules.auth.api import test_local_login_stamps_last_login as login
from tests.unit.modules.auth.test_mint_state_read_straddle import GENERATORS
from tests.utils import InMemoryRevocationStore

pytestmark = [pytest.mark.unit, pytest.mark.security]

lines, MARKER = named.lines, named.MARKER
engine, session, repo = teams.engine, teams.session, teams.repo
token_generator, oauth_service = pkce.token_generator, pkce.oauth_service
user_repository, pkce_pair = pkce.user_repository, pkce.pkce_pair

NAME = f"{MARKER}.user"
EMAIL = f"{MARKER}@{MARKER}.com"
USER = SimpleNamespace(
    user_id="u-1", username=NAME, email=EMAIL, roles=["user"], is_active=True
)


def _says(rendered, event, *present) -> dict:
    """:func:`named._named`, with the marker refused in any case: a display name is
    title-cased and an address folded."""
    assert MARKER not in "".join(rendered).lower()
    return named._named(rendered, event, *present)


async def _account(users: RedisUserStore):
    return await users.create_user(NAME, EMAIL, f"Ada {MARKER}", enterprise_id="ent-1")


async def test_sign_in_registration_and_deletion(lines):
    """The local routes over the Redis store, their answers included."""
    users = RedisUserStore(fakeredis_aio.FakeRedis(decode_responses=True))

    async def call(route):
        generator, settings = login._patches()
        body = DevLoginRequest(username=NAME, email=EMAIL, display_name=NAME)
        with generator, settings:
            return await route(
                body, login._fake_request(users), login._FakeSessionService()
            )

    with pytest.raises(HTTPException) as unknown:
        await call(auth_routes.local_login)
    assert unknown.value.detail["username"] == NAME
    made = (await call(auth_routes.local_register)).user.user_id
    with pytest.raises(HTTPException) as taken:
        await call(auth_routes.local_register)
    assert NAME in taken.value.detail
    await call(auth_routes.local_login)
    request = revocation._delete_request(
        SimpleNamespace(revoke_user_tokens=AsyncMock())
    )
    with patch.object(auth_routes, "get_user_store", AsyncMock(return_value=users)):
        gone = await auth_routes.delete_user(
            NAME, request, operator=None, scope=OperatorUserScope(users=None)
        )
    assert NAME in gone["message"]

    rendered = lines()
    refused = _says(rendered, "Login attempt for non-existent user")
    assert refused["event"] == "Login attempt for non-existent user"
    assert "username" not in refused
    _says(rendered, "User registration", made)
    _says(rendered, "Created user", made)
    _says(rendered, "Registration attempt for existing user", made)
    assert _says(rendered, "User login")["user_id"] == made
    _says(rendered, "Deleted user:", made)


@pytest.mark.parametrize("kind", GENERATORS)
async def test_a_token_minted_and_checked(lines, kind):
    generator = GENERATORS[kind](InMemoryRevocationStore())
    now = auth_routes.capture_state_read_at()
    token = await generator.generate_access_token(USER, state_read_at=now)
    assert (await generator.validate_access_token(token))["username"] == NAME
    for event in ("JWT access token generated", "JWT access token validated"):
        assert _says(lines(), event)["user_id"] == USER.user_id


async def test_oauth_issue_and_refresh(
    lines, oauth_service, user_repository, pkce_pair
):
    user_repository.get.return_value.username = NAME
    user_repository.get.return_value.email = EMAIL
    verifier, challenge = pkce_pair
    code = await oauth_service.create_authorization_code(
        "user_123", pkce._authorization_request(challenge)
    )
    client = "faultmaven-copilot"
    tokens = await oauth_service.exchange_code_for_token(
        code, verifier, pkce.REDIRECT, client
    )
    await oauth_service.refresh_access_token(tokens.refresh_token, client)
    for event in ("OAuth tokens issued", "OAuth tokens refreshed"):
        assert _says(lines(), event)["user_id"] == "user_123"


@pytest.mark.parametrize("backend", ["redis", "database"])
async def test_a_failed_lookup_or_creation(lines, backend):
    """Named by what was looked up and the failure's class. The raised message
    still names the account: the ``fm-*`` commands print it."""
    down = AsyncMock(side_effect=ConnectionError(EMAIL))
    if backend == "redis":
        users = RedisUserStore(MagicMock(get=down))
    else:
        users = DatabaseUserStore(MagicMock(get_by_username=down, get_by_email=down))
    with pytest.raises(UserLookupFailed, match=NAME):
        await users.get_user_by_username(NAME)
    with pytest.raises(UserLookupFailed, match=EMAIL):
        await users.get_user_by_email(EMAIL)
    with pytest.raises(Exception):
        await _account(users)
    rendered = lines()
    _says(rendered, "Failed to get user by username", "ConnectionError")
    _says(rendered, "Failed to get user by email", "ConnectionError")
    _says(rendered, "Failed to create user", "ConnectionError")


async def test_a_failed_redis_write_names_the_index_not_its_key(lines):
    redis = fakeredis_aio.FakeRedis(decode_responses=True)
    users = RedisUserStore(redis)
    user = await _account(users)
    with patch.object(redis, "delete", AsyncMock(side_effect=ConnectionError)):
        await users.delete_user(user.user_id)
    with patch.object(redis, "set", AsyncMock(side_effect=ConnectionError)):
        for key in (users.username_key_pattern, users.email_key_pattern):
            with pytest.raises(ConnectionError):
                await users._redis_set(key.format(NAME), user.user_id)
    rendered = lines()
    _says(rendered, "Redis DELETE failed for key auth:user:", user.user_id)
    for op in ("SET", "DELETE"):
        for index in ("username", "email"):
            _says(rendered, f"Redis {op} failed for key auth:{index}: ")


async def test_a_registration_and_a_password_reset(lines):
    with patch.object(user_module, "get_settings", return_value=revocation._settings()):
        users = user_module.UserService(
            user_repo=accounts.InMemoryUserRepository(),
            auth_service=MagicMock(),
            token_generator=GENERATORS["hs256"](InMemoryRevocationStore()),
            redis_client=fakeredis_aio.FakeRedis(decode_responses=True),
        )
    await users.request_password_reset(email=EMAIL)
    user = await users.register_user(EMAIL, "Str0ng-P4ssw0rd!", NAME)
    await users.request_password_reset(email=EMAIL)
    rendered = lines()
    _says(rendered, "Password reset for non-existent email")
    _says(rendered, "User registered successfully", user.user_id)
    _says(rendered, "Password reset token generated for user", user.user_id)


async def test_a_created_group(lines, repo, session):
    enterprise = ents.make_enterprise("ent-a", name=MARKER, slug="a")
    await enterprise_repository.PostgreSQLEnterpriseRepository(
        session
    ).create_enterprise(enterprise)
    fields = {"created_at": enterprise.created_at, "updated_at": enterprise.updated_at}
    organization = Organization(
        organization_id="org-a", enterprise_id="ent-a", name=MARKER, slug="a", **fields
    )
    await organization_repository.PostgreSQLOrganizationRepository(
        session
    ).create_organization(organization)
    await repo.create_team(teams.make_team("team-a", name=MARKER))
    team = teams.make_team("team-b", name=f"{MARKER} b")
    assert await repo.create_team_with_admin(team, "user-a", "admin")
    rendered = lines()
    _says(rendered, "Created enterprise", "ent-a")
    _says(rendered, "Created organization", "org-a")
    _says(rendered, "Created team: ", "team-a")
    _says(rendered, "Created team team-b", "user-a")


@pytest.mark.parametrize("existing", [None, SimpleNamespace(enterprise_id="ent-1")])
@pytest.mark.parametrize("fails", [False, True])
async def test_an_sso_domain(lines, existing, fails):
    made = SimpleNamespace(enterprise_id="ent-1")
    service = signup._service()
    service._enterprises.find_live_by_domain = AsyncMock(return_value=existing)
    service._enterprises.get_or_create_for_domain = AsyncMock(
        return_value=made, side_effect=RuntimeError(EMAIL) if fails else None
    )
    service._bind_and_verify_enterprise = AsyncMock(return_value=(made, None))
    await service._resolve_signup_enterprise(signup._identity(email=EMAIL))
    event = f"sso_domain_enterprise_{'failed' if fails else 'resolved'}"
    fields = _says(lines(), event, "workos")
    assert fields["enterprise_id"] == ("ent-1" if existing or not fails else None)
    if fails:
        assert fields["enterprise_slug"] == domain_enterprise_slug(f"{MARKER}.com")
        assert fields["enterprise_slug"] != domain_enterprise_slug("other.com")


async def test_the_operator_account(lines):
    """A grant can reach any account, so it is named by id, on the one record
    that is left when the audit write fails too."""
    users = MagicMock(
        get_user_by_username=AsyncMock(return_value=None),
        get_user_by_email=AsyncMock(return_value=None),
        create_user=AsyncMock(return_value=USER),
        update_user=AsyncMock(side_effect=lambda user: user),
    )
    await _create_admin_user(users)
    audit = "faultmaven.cli._operator_role_audit.record_operator_role_change"
    with patch(audit, AsyncMock(side_effect=RuntimeError(EMAIL))):
        await assign_operator_roles(users, SimpleNamespace(**vars(USER)), "by-hand")
    rendered = lines()
    _says(rendered, "Default admin account created: admin", "u-1", "auth/login")
    _says(rendered, "missing operator roles", "u-1")
    _says(rendered, "Operator roles granted to", "u-1", "platform_admin")
    _says(rendered, "operator_role_grant_unaudited", "u-1", "platform_admin", "by-hand")
