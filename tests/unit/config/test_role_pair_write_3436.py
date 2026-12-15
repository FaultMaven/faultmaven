"""`PUT /admin/llm/config` stores each role's pair, strict mode, an API key,
and removes stored keys, in one write judged as startup would judge it
(#3436 part c2, R8, R10).

Through the real route and the real override table (the ``cloud`` fixture of
the #3434 tests: cloud, gemini, strict, azure credentials at hand, the LLM
gates on).
"""

import pytest
from fastapi import HTTPException

from faultmaven.api.models import LLMConfigUpdateRequest
from faultmaven.api.routes import admin_config
from faultmaven.api.routes.admin_config import get_llm_config, update_llm_config
from faultmaven.config import llm_config_overrides as cfg
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLM_ROLES, get_settings
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.persistence import llm_config_repository
from tests.unit.bootstrap.test_llm_settings_are_final_3434 import (  # noqa: F401
    _ADMIN,
    cloud,
)

pytestmark = pytest.mark.unit

_KEY = "sk-stored-key-for-openai-0123456789"  # pragma: allowlist secret


async def _put(**body):
    return await update_llm_config(
        request=LLMConfigUpdateRequest(**body),
        current_user=_ADMIN,
        llm_provider=LLMRouter(),
    )


async def _refused(**body) -> str:
    with pytest.raises(HTTPException) as refused:
        await _put(**body)
    assert refused.value.status_code == 422
    return refused.value.detail


async def _stored() -> dict:
    return await llm_config_repository.get_all_overrides()


# ── role pairs ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", LLM_ROLES[1:])
async def test_every_roles_pair_is_stored_and_applied(cloud, role):  # noqa: F811
    result = await _put(roles={role: {"provider": "azure", "model": "gpt-6-luna-1"}})

    assert result.applied is True
    assert await _stored() == {
        f"{role}_provider": "azure",
        f"{role}_model": "gpt-6-luna-1",
    }
    route = resolve_role(get_settings().llm, role)
    assert (route.provider, route.model) == ("azure", "gpt-6-luna-1")


async def test_a_blank_provider_follows_chat_over_the_environment(
    cloud, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("CLASSIFIER_PROVIDER", "azure")

    await _put(roles={"classifier": {"provider": ""}})

    assert await _stored() == {"classifier_provider": "", "classifier_model": ""}
    assert resolve_role(get_settings().llm, "classifier").provider == "gemini"


async def test_a_model_alone_is_stored_alone(cloud):  # noqa: F811
    await _put(roles={"synthesis": {"model": "gemini-3.5-flash-lite"}})

    assert await _stored() == {"synthesis_model": "gemini-3.5-flash-lite"}


async def test_a_blank_chat_provider_is_refused(cloud):  # noqa: F811
    assert "chat_provider" in await _refused(roles={"chat": {"provider": ""}})
    assert await _stored() == {}


async def test_a_role_provider_without_a_key_is_refused(cloud):  # noqa: F811
    assert "OPENAI_API_KEY" in await _refused(
        roles={"classifier": {"provider": "openai"}}
    )
    assert await _stored() == {}


async def test_a_model_the_schema_gate_refuses_is_refused(cloud):  # noqa: F811
    """The route's inline schema probe is gone: the startup gate inside the
    write's check refuses the same model."""
    detail = await _refused(roles={"chat": {"model": "gemini-2.5-flash"}})

    assert "cannot serve the investigation engine's response schemas" in detail
    assert await _stored() == {}


@pytest.mark.parametrize("strict", [False, True])
async def test_strict_mode_round_trips(cloud, strict):  # noqa: F811
    await _put(strict_mode=strict)

    assert get_settings().llm.strict_provider_mode is strict
    config = await get_llm_config(current_user=_ADMIN, llm_provider=LLMRouter())
    assert config.strict_mode is strict


async def test_applied_is_false_when_this_replica_refuses_its_reload(
    cloud, monkeypatch  # noqa: F811
):
    async def refused_reload():
        return "The stored x is invalid"

    monkeypatch.setattr(cfg, "reload_llm_config", refused_reload)

    result = await _put(roles={"synthesis": {"model": "gemini-3.5-flash-lite"}})

    assert result.applied is False
    assert "The stored x is invalid" in result.message
    assert await _stored() == {"synthesis_model": "gemini-3.5-flash-lite"}


# ── reset ─────────────────────────────────────────────────────────────────


async def test_a_reset_removes_the_row_and_its_roles_model(cloud):  # noqa: F811
    await llm_config_repository.set_overrides(
        {"classifier_provider": "azure", "classifier_model": "gpt-6-luna-1"}
    )

    result = await _put(reset=["classifier_provider"])

    assert result.reset_keys == ["classifier_model", "classifier_provider"]
    assert await _stored() == {}
    assert resolve_role(get_settings().llm, "classifier").provider == "gemini"


async def test_a_retired_key_is_resettable(cloud):  # noqa: F811
    await llm_config_repository.set_overrides({"primary_provider": "openai"})

    result = await _put(reset=["primary_provider"])

    assert result.reset_keys == ["primary_provider"]
    assert await _stored() == {}


async def test_a_key_not_stored_is_refused(cloud):  # noqa: F811
    assert "Not stored: da_model." in await _refused(reset=["da_model"])


async def test_a_set_and_a_reset_land_together_or_not_at_all(cloud):  # noqa: F811
    """The reset leaves the stored openai chat provider without its key, which
    startup refuses: the role pair beside it is not stored either."""
    stored = {"chat_provider": "openai", "openai_api_key": _KEY}
    await llm_config_repository.set_overrides(stored)

    detail = await _refused(
        roles={"synthesis": {"model": "gpt-6-luna"}}, reset=["openai_api_key"]
    )

    assert "OPENAI_API_KEY" in detail
    assert await _stored() == stored


# ── unlisted models (R8) ──────────────────────────────────────────────────


async def test_an_unlisted_model_on_a_closed_catalogue_is_refused(cloud):  # noqa: F811
    detail = await _refused(roles={"chat": {"model": "gemini-0-unlisted"}})

    assert "gemini-0-unlisted on gemini" in detail
    assert await _stored() == {}


async def test_an_unlisted_model_on_an_open_catalogue_is_stored(cloud):  # noqa: F811
    await _put(roles={"classifier": {"provider": "azure", "model": "my-deployment"}})

    assert (await _stored())["classifier_model"] == "my-deployment"


async def test_a_chat_switch_that_strands_a_following_roles_model_is_refused(
    cloud,  # noqa: F811
):
    """da follows chat with a model of its own, gemini's: chat moving to openai
    would send it to openai, whose closed catalogue does not list it."""
    await llm_config_repository.set_overrides(
        {"openai_api_key": _KEY, "da_model": "gemini-3.8-flash"}
    )

    detail = await _refused(roles={"chat": {"provider": "openai"}})

    assert "gemini-3.8-flash on openai (da)" in detail
    assert "chat_provider" not in await _stored()


async def test_a_running_unlisted_model_blocks_no_key_save(
    cloud, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("CHAT_MODEL", "gemini-0-unlisted")

    result = await _put(provider_name="azure", api_key="a-rotated-azure-key")

    assert result.updated_keys == ["azure_api_key_updated"]
    assert (await _stored())["azure_api_key"] == "a-rotated-azure-key"


# ── who may write ─────────────────────────────────────────────────────────


async def test_the_write_requires_a_platform_admin():
    """The route's dependency, and that dependency refusing anyone else."""
    from unittest.mock import MagicMock

    from faultmaven.api.middleware.auth import require_platform_admin

    (route,) = [
        r
        for r in admin_config.router.routes
        if r.path.endswith("/llm/config") and "PUT" in r.methods
    ]
    assert require_platform_admin in {d.call for d in route.dependant.dependencies}
    with pytest.raises(HTTPException) as refused:
        await require_platform_admin(MagicMock(is_platform_admin=lambda: False))
    assert refused.value.status_code == 403


async def test_a_key_for_a_provider_that_takes_none_is_refused(cloud):  # noqa: F811
    """local needs a URL, not a key: no row would ever apply such a key."""
    assert "local takes no API key." in await _refused(
        provider_name="local", api_key="sk-not-a-local-key"
    )
    assert await _stored() == {}
