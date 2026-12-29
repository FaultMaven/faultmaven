"""Once an enterprise is marked as being erased, no account enters or leaves it,
whatever its retirement policy says (#3569).

The real sign-in, repositories, ``retire`` and ``re-anchor`` run on SQLite; only
the identity provider is a double.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from faultmaven.cli import personal_tenant as cli
from faultmaven.config.settings import TenantProvider
from faultmaven.exceptions import ConflictError, EnterpriseUnavailableError
from faultmaven.infrastructure.persistence import (
    account_anchor,
    database,
    enterprise_liveness,
)
from faultmaven.infrastructure.persistence.account_anchor import AnchorKind
from faultmaven.infrastructure.persistence.models import EnterpriseModel
from faultmaven.infrastructure.persistence.user_repository import (
    SessionlessUserRepository,
    User,
)
from faultmaven.modules.auth.domain.services.sso_login_service import (
    ERROR_FAILED,
    ERROR_ORG_UNMAPPED,
)
from tests.unit.cli.test_personal_tenant_cli import (  # noqa: F401
    ENT_A,
    ENT_B,
    ENT_CO,
    IDP_ORG_CO,
    SUBJECT_A,
    USER_A,
    _anchor_and_binding,
    _exec,
    _retire,
    _rows,
    _seed_driven_cases,
    db,
    sqlite_role_preflight,
)
from tests.unit.modules.auth.test_jwt_tenancy_claims import _hs256_generator, _user
from tests.unit.modules.auth.test_mint_refuses_retired_enterprise_3222 import (
    REAL_PREDICATE,
    _mint,
)
from tests.unit.modules.auth.test_sso_fresh_tenant_move import (  # noqa: F401
    _placement,
    _sign_in,
    service,
)
from tests.unit.modules.auth.test_sso_personal_tenant import (  # noqa: F401
    as_tenant_provider,
    isolate_settings,
    store,
    switch,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.security,
    pytest.mark.usefixtures("restore_tenant_context"),
]


async def _mark(engine, enterprise_id=ENT_A):
    await _exec(
        engine,
        "UPDATE enterprises SET deleting_since = :t WHERE enterprise_id = :e",
        {"t": "2026-12-29 00:00:00", "e": enterprise_id},
    )


async def _account(users):
    return await users.get_by_sso("workos", SUBJECT_A)


@pytest.fixture(params=["none", "refuse", "fresh-tenant"])
async def policy(request, db):  # noqa: F811
    """Tenant A, never retired or retired with each policy."""
    if request.param != "none":
        assert await _retire(db, next_login=request.param) == 0
    return request.param


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "unmarked"])
async def test_an_account_moves_to_a_company_only_from_an_unmarked_tenant(
    db, service, policy, marked  # noqa: F811
):
    """The company's own identity-provider organization signs the person in."""
    if marked:
        await _mark(db)
    idp = service._provider
    idp.identity = idp.identity.__class__(
        **{**vars(idp.identity), "organization_id": IDP_ORG_CO}
    )

    answer = await _sign_in(service)

    anchor, _ = await _anchor_and_binding(db)
    expected = (ERROR_FAILED, ENT_A) if marked else ("ok", ENT_CO)
    assert (answer, anchor) == expected


async def test_a_marked_tenants_subject_gets_no_fresh_tenant(
    db, service, policy, monkeypatch  # noqa: F811
):
    await _mark(db)
    # Fenced by now whatever its policy: the erasure sets both.
    await _exec(
        db,
        "UPDATE enterprises SET deleted_at = deleting_since WHERE enterprise_id = :e",
        {"e": ENT_A},
    )
    before = await _placement(db)

    assert await _sign_in(service) in (ERROR_ORG_UNMAPPED, ERROR_FAILED)

    assert await _placement(db) == before
    anchor = await account_anchor.read_anchor(ENT_A)
    assert anchor.kind is AnchorKind.ERASING
    assert not anchor.releases_provisioning


async def test_a_mark_set_during_the_sign_in_stops_the_move(db, service):  # noqa: F811
    """After the sign-in's own check, before its transaction."""
    await _retire(db, next_login="fresh-tenant")
    before = await _placement(db)
    service._personal_enterprises.before_write = lambda: _mark(db)

    assert await _sign_in(service) == ERROR_FAILED

    assert await _placement(db) == before


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "unmarked"])
async def test_no_account_moves_into_a_marked_enterprise(db, marked):  # noqa: F811
    """Through both movers; each may make the move when it is not marked."""
    users = SessionlessUserRepository()
    await _retire(db, next_login="fresh-tenant")
    if marked:
        await _mark(db, ENT_CO)
        await _mark(db, ENT_B)

    async with async_sessionmaker(db, expire_on_commit=False)() as session:
        in_transaction = await account_anchor.move_anchor_with_binding(
            session,
            provider="workos",
            provider_user_id=SUBJECT_A,
            to_enterprise_id=ENT_B,
        )
        await session.rollback()
    to_company = await account_anchor.move_account_anchor(
        users,
        await _account(users),
        to_enterprise_id=ENT_CO,
        destination_is_personal=False,
    )

    assert (in_transaction, to_company) == (not marked, not marked)
    stored = (await _account(users)).enterprise_id
    assert stored == (ENT_A if marked else ENT_CO)


async def test_a_destination_the_session_already_holds_is_read_again(db):  # noqa: F811
    """``get_or_create_enterprise`` has loaded it in the mover's own session."""
    await _retire(db, next_login="fresh-tenant")

    async with async_sessionmaker(db, expire_on_commit=False)() as session:
        held = await session.get(EnterpriseModel, ENT_B)
        await _mark(db, ENT_B)
        assert held.deleting_since is None
        moved = await account_anchor.move_anchor_with_binding(
            session,
            provider="workos",
            provider_user_id=SUBJECT_A,
            to_enterprise_id=ENT_B,
        )
        await session.commit()

    assert moved is False
    assert (await _account(SessionlessUserRepository())).enterprise_id == ENT_A


@pytest.mark.parametrize("marked", [ENT_A, ENT_CO], ids=["out-of-it", "into-it"])
async def test_the_repository_moves_no_account_across_a_mark(db, marked):  # noqa: F811
    """Whoever calls it, and whatever that caller checked before."""
    users = SessionlessUserRepository()
    await _mark(db, marked)
    stored = await _rows(db, "SELECT * FROM users ORDER BY user_id")
    user = await _account(users)
    user.enterprise_id, user.display_name = ENT_CO, "Moved With It"

    with pytest.raises(ConflictError, match="being erased") as refused:
        await users.save(user)

    assert refused.value.conflict_reason == "enterprise_being_erased"
    assert await _rows(db, "SELECT * FROM users ORDER BY user_id") == stored


async def test_no_account_is_created_in_a_marked_enterprise(db):  # noqa: F811
    users = SessionlessUserRepository()
    await _mark(db, ENT_CO)
    stored = await _rows(db, "SELECT user_id FROM users ORDER BY user_id")

    def _new(enterprise_id):
        name = f"new-{enterprise_id[:8]}"
        return User(
            user_id=name,
            username=name,
            email=f"{name}@example.com",
            display_name="New",
            enterprise_id=enterprise_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )

    with pytest.raises(ConflictError, match="being erased"):
        await users.create(_new(ENT_CO))
    assert await _rows(db, "SELECT user_id FROM users ORDER BY user_id") == stored
    assert (await users.create(_new(ENT_B))).enterprise_id == ENT_B


async def test_an_account_in_a_marked_enterprise_is_still_saved(db):  # noqa: F811
    users = SessionlessUserRepository()
    await _mark(db)
    user = await _account(users)
    user.display_name = "Another Name"
    statements = []

    def _record(conn, cursor, statement, *_):
        statements.append(statement.split()[0])

    event.listen(db.sync_engine, "before_cursor_execute", _record)
    await users.save(user)
    event.remove(db.sync_engine, "before_cursor_execute", _record)

    assert statements == ["UPDATE"], "a save that moves nobody asks nothing more"
    assert (await _account(users)).display_name == "Another Name"


async def test_a_first_sign_in_to_a_marked_company_creates_nothing(
    db, service  # noqa: F811
):
    """The refusal is a conflict, which the sign-in retries once and gives up."""
    await _mark(db, ENT_CO)
    idp = service._provider
    idp.identity = idp.identity.__class__(
        **{
            **vars(idp.identity),
            "organization_id": IDP_ORG_CO,
            "provider_user_id": "a-new-subject",
            "email": "a-new-subject@acme.example",
        }
    )

    assert await _sign_in(service) != "ok"

    assert await service._users.get_by_sso("workos", "a-new-subject") is None


async def test_re_anchor_refuses_a_marked_tenant_and_writes_nothing(
    db, policy, capsys  # noqa: F811
):
    """Its first step hands cases back, so the refusal has to come before it."""
    await _seed_driven_cases(db)
    await _mark(db)
    drivers = "SELECT case_id, driver_id FROM cases ORDER BY case_id"
    before = await _anchor_and_binding(db), await _rows(db, drivers)

    code = await cli.reanchor(subject=SUBJECT_A, enterprise_id=ENT_CO, apply=True)

    assert code == cli.EXIT_REFUSED
    assert "being erased" in capsys.readouterr().out
    assert (await _anchor_and_binding(db), await _rows(db, drivers)) == before
    assert before[1][0].driver_id == USER_A


async def test_a_token_is_refused_for_an_enterprise_with_no_row(
    db, as_tenant_provider, monkeypatch  # noqa: F811
):
    sessions = async_sessionmaker(db, expire_on_commit=False)

    @asynccontextmanager
    async def _session():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(database, "get_db_session", _session)
    monkeypatch.setattr(enterprise_liveness, "enterprise_id_is_usable", REAL_PREDICATE)
    as_tenant_provider(TenantProvider.MULTI)
    generator, _ = _hs256_generator()
    gone = "99999999-9999-9999-9999-999999999999"

    assert await _mint(generator, "generate_token_pair", _user(enterprise_id=ENT_A))
    with pytest.raises(EnterpriseUnavailableError):
        await _mint(generator, "generate_token_pair", _user(enterprise_id=gone))
    assert await REAL_PREDICATE(None) is True
