"""A provider switch from the dashboard stores a blank chat model (#3436).

The save writes ``chat_model = ""`` beside the new ``chat_provider``, so the
environment's ``CHAT_MODEL``, a model of the old provider, is not sent to the
new one. This goes through the real repository and the real override read: the
store must keep ``""`` (``value`` is ``Text NOT NULL``) and the reload must read
it as unset. On PostgreSQL when ``DATABASE_URL`` names one (the CI ``-m
postgres`` job; tables from ``alembic upgrade head``), else on a scratch SQLite
file.
"""

import os
from types import SimpleNamespace

import pytest

from faultmaven.config.llm_config_overrides import apply_overrides_to_settings
from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLMSettings
from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.persistence import llm_config_repository as repository
from faultmaven.infrastructure.persistence.models import ConfigOverrideModel

_ON_POSTGRES = os.environ.get("DATABASE_URL", "").startswith("postgresql")

pytestmark = [pytest.mark.integration, pytest.mark.llm] + (
    [pytest.mark.postgres] if _ON_POSTGRES else []
)

_KEYS = ["chat_provider", "chat_model"]


@pytest.fixture
async def store(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    if not _ON_POSTGRES:
        engine = database.get_engine(f"sqlite+aiosqlite:///{tmp_path}/overrides.db")
        async with engine.begin() as connection:
            # The row's ``updated_by`` references ``users``, enforced on SQLite.
            tables = ConfigOverrideModel.metadata.tables
            await connection.run_sync(
                ConfigOverrideModel.metadata.create_all,
                tables=[tables["users"], tables["config_overrides"]],
            )
    await repository.delete_overrides(_KEYS)
    try:
        yield
    finally:
        await repository.delete_overrides(_KEYS)
        await database.close_database()


async def test_a_blank_stored_chat_model_is_the_new_providers_default(
    store, monkeypatch
):
    for name in ("CHAT_PROVIDER", "CHAT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "gemini")
    monkeypatch.setenv("CHAT_MODEL", "gemini-3.7-flash")

    await repository.set_overrides({"chat_provider": "openai", "chat_model": ""})

    stored = await repository.get_all_overrides()
    assert {key: stored[key] for key in _KEYS} == {
        "chat_provider": "openai",
        "chat_model": "",
    }

    settings = SimpleNamespace(llm=LLMSettings())
    await apply_overrides_to_settings(settings)
    chat = resolve_role(settings.llm, "chat")
    assert (chat.provider, chat.model, chat.model_field) == (
        "openai",
        active_model_spec().providers["openai"].default_model,
        "",
    )
