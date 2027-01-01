"""The runbook switches over HTTP: the case's own, and a user's default.

The case route runs through the real router, ``CaseService`` and the in-memory
repository, in the world of ``test_driver_routes_1898.py``; the preferences
through the real ``UserService``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.config.settings import get_settings
from faultmaven.infrastructure.persistence.user_repository import (
    InMemoryUserRepository,
    User,
)
from faultmaven.modules.auth.api.auth import router as auth_router
from faultmaven.modules.auth.domain.services.user_service import UserService
from faultmaven.modules.case.contracts import CaseState
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.case_repository import (
    InMemoryCaseRepository,
)
from tests.unit.modules.case.api.test_driver_routes_1898 import stack  # noqa: F401
from tests.unit.modules.case.test_case_driver_1898 import (
    CASE_ID,
    CREATOR,
    DRIVER,
    ENTERPRISE,
    OUTSIDER,
    TEAMMATE,
    _case,
    _tenant,  # noqa: F401 - autouse fixture: binds the enterprise
)

pytestmark = [pytest.mark.unit]

PATH = f"/api/v1/cases/{CASE_ID}/runbook-use"
NOW = datetime(2026, 4, 1, tzinfo=timezone.utc)
OFF = {"use_runbooks": False, "use_builtin_runbooks": True}
OWN = {"use_runbooks": True, "use_builtin_runbooks": False}


async def _stored(stack):  # noqa: F811
    case = await stack.repository.get(CASE_ID)
    return {
        "use_runbooks": case.use_runbooks,
        "use_builtin_runbooks": case.use_builtin_runbooks,
    }


class TestTheCasesOwn:
    @pytest.mark.parametrize("values", [OFF, OWN])
    async def test_the_driver_sets_them(self, stack, call_api, values):  # noqa: F811
        await _case(stack.repository, driver_id=DRIVER)
        answer = await call_api(stack.as_user(DRIVER), "PUT", PATH, json=values)
        assert (answer.status_code, answer.json()) == (200, values), answer.text
        assert await _stored(stack) == values
        shown = (
            await call_api(stack.as_user(DRIVER), "GET", f"/api/v1/cases/{CASE_ID}")
        ).json()
        assert {name: shown[name] for name in values} == values

    @pytest.mark.parametrize(
        "caller, status, code",
        [
            pytest.param(CREATOR, 403, "CASE_NOT_DRIVER", id="creator-not-driving"),
            pytest.param(TEAMMATE, 403, "CASE_NOT_DRIVER", id="reader"),
            pytest.param(OUTSIDER, 404, "CASE_NOT_FOUND", id="non-reader"),
        ],
    )
    async def test_nobody_else_does(
        self, stack, call_api, caller, status, code  # noqa: F811
    ):
        await _case(stack.repository, driver_id=DRIVER)
        answer = await call_api(stack.as_user(caller), "PUT", PATH, json=OFF)
        assert (answer.status_code, answer.headers.get("x-error-code")) == (
            status,
            code,
        )
        assert (await _stored(stack))["use_runbooks"] is True

    @pytest.mark.parametrize(
        "state, mark, code",
        [
            (CaseState.CLOSED, None, "CASE_TERMINAL"),
            (None, "deleting_since", "CASE_DELETE_IN_PROGRESS"),
            (CaseState.CLOSED, "archived_at", "CASE_ARCHIVED"),
        ],
    )
    async def test_only_an_open_case_takes_them(
        self, stack, call_api, state, mark, code  # noqa: F811
    ):
        await _case(stack.repository, state=state)
        if mark:
            setattr(stack.repository._cases[CASE_ID], mark, NOW)
        answer = await call_api(stack.as_user(CREATOR), "PUT", PATH, json=OFF)
        assert (answer.status_code, answer.headers.get("x-error-code")) == (409, code)
        assert (await _stored(stack))["use_runbooks"] is True

    @pytest.mark.parametrize(
        "body", [{}, {"use_runbooks": False}, {**OFF, "scope": "own"}]
    )
    async def test_both_values_and_nothing_else(
        self, stack, call_api, body  # noqa: F811
    ):
        await _case(stack.repository)
        answer = await call_api(stack.as_user(CREATOR), "PUT", PATH, json=body)
        assert answer.status_code == 422, answer.text

    async def test_a_running_turn_ends_under_what_it_loaded(
        self, stack, call_api  # noqa: F811
    ):
        """Its save neither conflicts with the change nor undoes it."""
        await _case(stack.repository)
        held = await stack.repository.get(CASE_ID)
        await call_api(stack.as_user(CREATOR), "PUT", PATH, json=OFF)
        assert held.runbook_use == "all"
        held.title = "Saved by the turn that was running"
        await stack.repository.save(held)
        assert await _stored(stack) == OFF

    async def test_a_change_of_driver_meanwhile_is_refused(
        self, stack, call_api, monkeypatch  # noqa: F811
    ):
        await _case(stack.repository)
        write = stack.repository.update_runbook_use

        async def after_a_hand_off(case_id, **kwargs):
            case = stack.repository._cases[case_id]
            stack.repository._store_driver(case, DRIVER)
            return await write(case_id, **kwargs)

        monkeypatch.setattr(stack.repository, "update_runbook_use", after_a_hand_off)
        answer = await call_api(stack.as_user(CREATOR), "PUT", PATH, json=OFF)
        assert answer.headers.get("x-error-code") == "CASE_NOT_DRIVER"
        assert (await _stored(stack))["use_runbooks"] is True


@pytest.fixture
async def users():
    repository = InMemoryUserRepository()
    await repository.save(
        User(
            user_id=CREATOR,
            username="creator",
            email="creator@example.com",
            display_name="Creator",
            enterprise_id=ENTERPRISE,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return repository


@pytest.fixture
def preferences(users):
    """``call(method, body)`` on the preferences, as ``CREATOR``."""

    async def call(method, body=None, *, user_id=CREATOR, service=True):
        app = FastAPI()
        app.include_router(auth_router, prefix="/api/v1")
        for exc_type, handler in get_exception_handlers().items():
            app.add_exception_handler(exc_type, handler)
        app.state.user_service = (
            UserService(user_repo=users, auth_service=MagicMock()) if service else None
        )
        app.dependency_overrides[require_authentication] = lambda: SimpleNamespace(
            user_id=user_id
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(
                method, "/api/v1/auth/me/preferences", json=body
            )

    return call


class TestAUsersDefault:
    async def test_it_starts_as_the_deployments(self, preferences, monkeypatch):
        knowledge = get_settings().knowledge
        monkeypatch.setattr(knowledge, "investigation_builtin_runbooks_default", False)
        assert (await preferences("GET")).json() == {
            "use_runbooks": None,
            "use_builtin_runbooks": None,
            "defaults": {"use_runbooks": True, "use_builtin_runbooks": False},
        }

    async def test_a_saved_choice_starts_the_next_case(self, preferences, users):
        saved = await preferences(
            "PUT", {"use_runbooks": False, "use_builtin_runbooks": None}
        )
        assert saved.status_code == 200, saved.text
        assert (await preferences("GET")).json() == saved.json()

        service = CaseService(InMemoryCaseRepository(), account_reader=users)
        service.runbook_defaults = {"use_runbooks": True, "use_builtin_runbooks": False}
        case = await service.create_case(title="A case", owner_id=CREATOR)
        assert (case.use_runbooks, case.use_builtin_runbooks) == (False, False)

        await preferences("PUT", {"use_runbooks": None, "use_builtin_runbooks": True})
        case = await service.create_case(title="Another", owner_id=CREATOR)
        assert (case.use_runbooks, case.use_builtin_runbooks) == (True, True)

    async def test_both_are_sent(self, preferences, users):
        """A missing value is an error, not a silent reset to the default."""
        answer = await preferences("PUT", {"use_runbooks": False})
        assert answer.status_code == 422
        assert (await users.get(CREATOR)).use_runbooks is None

    async def test_no_account_and_no_store_are_told(self, preferences):
        for method, body in (("GET", None), ("PUT", OFF)):
            gone = await preferences(method, body, user_id="nobody")
            assert gone.status_code == 404, gone.text
            assert (await preferences(method, body, service=False)).status_code == 503
