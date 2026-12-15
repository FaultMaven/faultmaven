"""Tests for admin configuration endpoints (Dashboard Phase 1a).

Tests:
- GET  /api/v1/admin/llm/config     — LLM provider status
- PUT  /api/v1/admin/llm/config     — Update LLM config
- POST /api/v1/admin/llm/config/test — Connection test
- GET  /api/v1/admin/config/status   — Environment status
"""

import os
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request

from faultmaven.api.models import LLMConfigUpdateRequest, LLMConnectionTestRequest
from faultmaven.api.routes.admin_config import (
    check_llm_connection,
    get_env_config_status,
    get_llm_config,
    update_llm_config,
)
from faultmaven.config.settings import LLM_ROLES, Environment, LLMProvider
from faultmaven.infrastructure.llm.providers.registry import ProviderRegistry
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from tests.chroma_clients import closed_at_teardown

SETTINGS_PATCH = "faultmaven.config.settings.get_settings"

# Every provider the role resolver can be asked about. Taken from the enum so
# a provider added to the product cannot leave a hole in the fixture.
PROVIDER_NAMES = tuple(p.value for p in LLMProvider)


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def mock_admin_user():
    """Mock authenticated admin user."""
    return AuthenticatedUser(
        user_id="admin_123",
        enterprise_id="org_123",
        email="admin@example.com",
        roles=["admin"],
        permissions=["admin:all"],
    )


@pytest.fixture
def mock_llm_provider():
    """Mock LLM provider with registry, provider status, and health data."""
    provider = MagicMock()

    # Registry mock
    registry = MagicMock()
    registry.get_provider_status.return_value = {
        "anthropic": {
            "available": True,
            "models": ["claude-3-5-sonnet-20241022"],
            "confidence_score": 0.85,
            "in_fallback_chain": True,
        },
        "fireworks": {
            "available": True,
            "models": ["llama-v3p1-405b-instruct"],
            "confidence_score": 0.9,
            "in_fallback_chain": True,
        },
    }
    registry.get_provider_health_summary.return_value = {
        "anthropic": {
            "health": "healthy",
            "consecutive_failures": 0,
            "avg_latency_ms": 450.2,
            "sticky": True,
            "last_success": 1707402345.67,
            "last_failure": 0.0,
        },
        "fireworks": {
            "health": "degraded",
            "consecutive_failures": 1,
            "avg_latency_ms": 230.5,
            "sticky": False,
            "last_success": 1707402000.0,
            "last_failure": 1707402100.0,
        },
    }
    registry.get_fallback_chain.return_value = ["anthropic", "fireworks"]
    registry.get_available_providers.return_value = ["anthropic", "fireworks"]
    registry.get_all_provider_names.return_value = [
        "fireworks",
        "openai",
        "local",
        "gemini",
        "huggingface",
        "openrouter",
        "anthropic",
        "groq",
        "cohere",
    ]

    # Provider access for connection test
    mock_anthropic = MagicMock()
    mock_anthropic._generate = AsyncMock(
        return_value=MagicMock(model="claude-3-5-sonnet-20241022")
    )
    registry.get_provider.return_value = mock_anthropic
    # The real send, so the check goes through the model dispatch to the
    # provider double's ``_generate`` (#1998).
    registry.send_connection_check = MethodType(
        ProviderRegistry.send_connection_check, registry
    )

    provider.registry = registry
    return provider


def _strict_chat_provider(settings, overrides=None):
    """One strict provider (anthropic, the fixture's), no structured-output
    pin: the routed walk the ladder report prices is that provider's ``T``
    alone (#2983), unchanged by the per-attempt deadline."""
    settings.llm.strict_provider_mode = True
    settings.llm.structured_output_provider = None
    settings.llm.provider_timeout_overrides = overrides or {}


@pytest.fixture
def mock_settings():
    """Mock FaultMavenSettings for config endpoints."""
    settings = MagicMock()
    settings.llm.strict_provider_mode = False
    settings.llm.chat_provider = MagicMock(value="anthropic")
    settings.llm.anthropic_api_key = MagicMock()
    settings.llm.anthropic_api_key.get_secret_value.return_value = "sk-ant-test123"
    settings.llm.openai_api_key = None
    settings.llm.fireworks_api_key = MagicMock()
    settings.llm.fireworks_api_key.get_secret_value.return_value = "fw-test123"
    settings.llm.groq_api_key = None
    settings.llm.gemini_api_key = None
    settings.llm.huggingface_api_key = None
    settings.llm.cohere_api_key = None
    settings.llm.openrouter_api_key = None
    settings.auth.auth_mode = "local"
    # Set explicitly: on a MagicMock this attribute would auto-create as a
    # truthy object, so the consent-skip feature would report *enabled* on a
    # deployment that had pinned nothing — the one answer this endpoint exists
    # to give correctly.
    settings.auth.oauth_first_party_redirect_patterns = []
    # Every other input the feature predicates read, likewise explicit. An
    # unset MagicMock attribute does not merely leave a gap here, it
    # MANUFACTURES an enabled feature: the attribute is truthy, and pydantic
    # coerces it — measured, ``FeatureStatus(enabled=MagicMock()).enabled`` is
    # ``True``. A test asserting ``enabled is True`` against an unset field is
    # therefore asserting against itself, which is how the endpoint reported
    # tracing as on for as long as it did (#1234).
    settings.auth.oauth_enabled = False
    settings.auth.oauth_require_consent = True
    settings.auth.oauth_allowed_clients = []
    settings.auth.oauth_first_party_clients = []
    settings.observability.opik_enabled = False
    settings.observability.opik_api_key = None
    settings.observability.opik_use_local = False
    settings.knowledge.enable_web_search = False
    settings.knowledge.tavily_api_key = None
    # Explicit for the same reason as the OAuth fields above, and the fixture
    # models "configures nothing" rather than the shipped default (which is
    # True): an auto-created MagicMock attribute is truthy, so the KB push
    # would report enabled on a process that composed no knowledge service.
    settings.knowledge.kb_prefetch_enabled = False
    settings.knowledge.index_request_window_seconds = 0
    settings.tools.web_search_api_key = None
    settings.tools.web_search_engine_id = None
    settings.is_cloud = False  # standalone (canonical DEPLOYMENT_MODE, ADR-004)
    # Explicit for the same reason as the fields above, and this one is a
    # NEAR-MISS rather than merely unset: ``settings.protection.fail_open`` is
    # PII-redaction fail-open (``PROTECTION_FAIL_OPEN``, shipped default
    # False), NOT the rate limiter's degrade policy
    # (``PROTECTION_RATE_LIMIT_FAIL_OPEN``) — a confusion
    # ``config/protection._fail_open_default`` warns about in as many words.
    # That confusion is the settings-only stand-in for
    # ``request_protection_fails_open``, so the fixture must carry the real
    # default and not a truthy MagicMock.
    settings.protection.fail_open = False
    settings.server.environment = MagicMock(value="development")
    # Explicit for the same reason as ``kb_prefetch_enabled`` above: the fixture
    # models "configures nothing", and an auto-created MagicMock attribute is
    # truthy, which would make the settings-only stand-in for
    # ``debug_endpoints`` a constant True and its arm unable to discriminate.
    # False is also the shipped default (``Field(default=False)``).
    settings.server.enable_debug_endpoints = False
    # Real numbers, not MagicMocks: the endpoint models the LLM retry ladder
    # against the turn deadline (#1278/#1292) and does arithmetic on both, so
    # MagicMock attributes would fail every test here on a TypeError rather
    # than on what it is about. These are the shipped code
    # defaults, which is a FITTING configuration — 3x30 + 14 = 104s inside 120s.
    settings.llm.request_timeout = 30
    settings.llm.provider_timeout_overrides = {}
    settings.llm.structured_output_provider = None
    settings.agent.agent_request_timeout = 120
    settings.agent.timeout_for_provider.return_value = 120
    # The self-service sign-up bounds (#1320, #1324), reported as VALUES
    # rather than as ``features`` entries. Real values for the same reason as
    # the timeouts above and then some: the response model types two of them as
    # ``int``, so a MagicMock attribute would fail every test in this file on a
    # ValidationError rather than on what it is about. These are the shipped
    # defaults, which is the state an operator who has set nothing is in.
    settings.auth.sso_jit_personal_tenant_enabled = False
    settings.auth.sso_jit_personal_tenant_max_per_hour = 20
    settings.agent.tenant_daily_turn_cap = 30
    # The prompt budget (#3411): an int on the response model, as above.
    settings.model_context.prompt_target_tokens = 32_000
    settings.database.vector_storage_type = "chromadb"
    settings.protection.protection_enabled = False

    # Per-role routing (#1206), explicit for the same reason as every field
    # above: the resolver reads `<role>_provider` and `<role>_model` by name,
    # and an auto-created MagicMock attribute is a truthy object, so an unset
    # fixture would MANUFACTURE a model for every role and then fail the
    # response model's `str` on it. The shape modelled is an anchor plus two
    # roles on gemini, the configuration the endpoint was reporting as one
    # provider.
    pins = {"synthesis": "gemini", "classifier": "gemini"}
    for role in LLM_ROLES[1:]:
        setattr(settings.llm, f"{role}_provider", pins.get(role))
        setattr(settings.llm, f"{role}_model", None)
    settings.llm.chat_model = "claude-3-5-sonnet-20241022"
    return settings


def _request_for(app: FastAPI) -> Request:
    """A Request carrying a REAL app, because ``rate_limit_enabled`` reads it.

    The field is derived from ``app.user_middleware``, so a ``MagicMock`` app
    would answer the question with a mock and assert nothing. Building the app
    for real is the point: the assertion then depends on whether
    ``RateLimitMiddleware`` was actually installed.
    """
    return Request({"type": "http", "method": "GET", "path": "/", "app": app})


@pytest.fixture
def rate_limited_app() -> FastAPI:
    """An app wired by the REAL production path, not by a hand-rolled stand-in.

    ``setup_protection_middleware`` is what ``main.py`` calls, so building the
    fixture with it means the test cannot pass by agreeing with itself: if that
    function ever installs something ``_rate_limiting_installed`` does not
    recognise, this goes red rather than quietly measuring a fixture nobody
    runs. The hardened preset is what every deployment installs unless
    ``PROTECTION_PROFILE=development`` is set explicitly (fm#1023, fm#985
    item 15).
    """
    from faultmaven.api.protection import setup_protection_middleware

    app = FastAPI()
    info = setup_protection_middleware(app, environment=Environment.PRODUCTION)
    # The fixture's own premise, asserted: a preset that stopped installing rate
    # limiting would otherwise make every test below vacuously agree with an
    # unprotected app.
    assert "rate_limiting" in info["middleware_added"]
    return app


@pytest.fixture
def unprotected_app() -> FastAPI:
    """An app with NO protection middleware.

    Not hypothetical: the development carve-out in ``main.py`` boots this way
    when protection setup raises. ``SKIP_SERVICE_CHECKS=True`` used to skip
    ``setup_protection_middleware`` outright as well, until fm#990 removed that
    gate; the carve-out is now the only route to an app in this state.
    """
    return FastAPI()


# ============================================================
# GET /api/v1/admin/llm/config
# ============================================================


class TestGetLLMConfig:
    """Tests for get_llm_config endpoint."""

    @pytest.mark.asyncio
    async def test_returns_provider_status(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Returns provider details with fallback chain."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert result.primary_provider == "anthropic"
        assert result.fallback_chain == ["anthropic", "fireworks"]
        assert result.strict_mode is False
        assert "anthropic" in result.providers
        assert "fireworks" in result.providers
        assert result.timestamp is not None

    @pytest.mark.asyncio
    async def test_config_sources_all_env_default_in_standalone(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Standalone has no DB overrides: every storable key is env-default."""
        from faultmaven.config.llm_config_overrides import STORABLE_KEYS

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert set(result.config_sources) == STORABLE_KEYS
        assert result.retired_stored_keys == []
        assert all(v == "env-default" for v in result.config_sources.values())

    @pytest.mark.asyncio
    async def test_config_sources_marks_admin_overrides_in_cloud(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Cloud: keys present in the DB are admin-override; the rest env-default."""
        mock_settings.is_cloud = True
        overrides = {"chat_model": "gemini-2.5-flash", "chat_provider": "gemini"}

        with (
            patch(SETTINGS_PATCH, return_value=mock_settings),
            patch(
                "faultmaven.infrastructure.persistence.llm_config_repository.get_all_overrides",
                new=AsyncMock(return_value=overrides),
            ),
        ):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert result.config_sources["chat_model"] == "admin-override"
        assert result.config_sources["chat_provider"] == "admin-override"
        assert result.config_sources["anthropic_api_key"] == "env-default"
        assert result.config_sources["openai_api_key"] == "env-default"

    @pytest.mark.asyncio
    async def test_a_failed_override_read_in_cloud_answers_500(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """An unread store is not one with no overrides: the route answers its
        500, never every key `env-default` (#2987)."""
        mock_settings.is_cloud = True

        with (
            patch(SETTINGS_PATCH, return_value=mock_settings),
            patch(
                "faultmaven.infrastructure.persistence.llm_config_repository.get_all_overrides",
                new=AsyncMock(side_effect=ConnectionError("db down")),
            ),
            pytest.raises(HTTPException) as raised,
        ):
            await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert raised.value.status_code == 500
        assert raised.value.detail == "Failed to get LLM configuration"

    @pytest.mark.asyncio
    async def test_provider_details_structure(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Each provider has correct fields populated."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        anthropic = result.providers["anthropic"]
        assert anthropic.name == "anthropic"
        assert anthropic.display_name == "Anthropic"
        assert anthropic.enabled is True
        assert anthropic.connected is True
        assert anthropic.has_api_key is True
        assert anthropic.health == "healthy"
        assert "claude-3-5-sonnet-20241022" in anthropic.models

    @pytest.mark.asyncio
    async def test_api_keys_never_exposed(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """API key values are never in the response — only has_api_key boolean."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        for provider_detail in result.providers.values():
            assert not hasattr(provider_detail, "api_key")
            assert isinstance(provider_detail.has_api_key, bool)

    @pytest.mark.asyncio
    async def test_has_api_key_false_when_not_configured(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Providers without API keys show has_api_key=False."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        # openai key is None in mock_settings
        openai = result.providers.get("openai")
        if openai:
            assert openai.has_api_key is False

    @pytest.mark.asyncio
    async def test_uninitialized_providers_shown(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Providers in schema but not initialized show as not_initialized."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        # groq is in PROVIDER_SCHEMA but not in the mock registry
        groq = result.providers.get("groq")
        if groq:
            assert groq.enabled is False
            assert groq.health == "not_initialized"

    @pytest.mark.asyncio
    async def test_role_routing_published_for_every_role(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """The response names every role, not just the anchor (#1206).

        `primary_provider` described four of eight roles on the shipped
        configuration, and nothing on the page said so.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert [row.role for row in result.role_routing] == list(LLM_ROLES)

    @pytest.mark.asyncio
    async def test_role_routing_separates_pins_from_the_anchor(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """The reported bug, at the endpoint: `primary_provider` says one
        thing and two roles answer somewhere else."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        rows = {row.role: row for row in result.role_routing}
        assert result.primary_provider == "anthropic"
        assert [
            (row.role, row.provider, row.provider_key)
            for row in result.role_routing
            if row.provider != result.primary_provider
        ] == [
            ("classifier", "gemini", "CLASSIFIER_PROVIDER"),
            ("synthesis", "gemini", "SYNTHESIS_PROVIDER"),
        ]
        assert rows["classifier"].model == "gemini-3.5-flash-lite"
        # The roles that DO follow the anchor say so rather than being absent.
        assert [
            row.role
            for row in result.role_routing
            if row.provider_source == "inherited"
        ] == ["knowledge", "da", "structured_output"]

    @pytest.mark.asyncio
    async def test_role_routing_reports_an_uninitialized_pin_as_inert(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """gemini is pinned but was never built by the registry, so those
        calls fall back to the chain. Publishing the pin without saying that
        would restate the issue's own failure in a new field."""
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        rows = {row.role: row for row in result.role_routing}
        assert "gemini" not in mock_llm_provider.registry.get_provider_status()
        assert rows["chat"].provider_initialized is True
        for role in ("synthesis", "classifier"):
            assert rows[role].provider_initialized is False, role

    @pytest.mark.asyncio
    async def test_role_routing_carries_admin_override_provenance_in_cloud(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """A model written from the dashboard is reported as such on every
        role that resolves through it — the anchor's row and the four that
        inherit it."""
        mock_settings.is_cloud = True
        overrides = {"chat_model": "claude-3-5-sonnet-20241022"}

        with (
            patch(SETTINGS_PATCH, return_value=mock_settings),
            patch(
                "faultmaven.infrastructure.persistence.llm_config_repository.get_all_overrides",
                new=AsyncMock(return_value=overrides),
            ),
        ):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        rows = {row.role: row for row in result.role_routing}
        assert rows["chat"].model_source == "admin-override"
        assert rows["da"].model_source == "admin-override"
        # The gemini roles run gemini's role default, which no key names.
        assert rows["classifier"].model_source == "spec-default"

    @pytest.mark.asyncio
    async def test_role_routing_and_role_keys_are_reported_in_standalone(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """The read is offered in both deployments, and every role's pair is
        a storable key (#3436, R9) — standalone edits `.env` and its PUT
        route 403s, which this does not touch."""
        from faultmaven.config.llm_config_overrides import STORABLE_KEYS

        assert mock_settings.is_cloud is False
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert result.config_readonly is True
        assert result.role_routing
        role_keys = {
            f"{role}_{half}" for role in LLM_ROLES[1:] for half in ("provider", "model")
        }
        assert role_keys <= STORABLE_KEYS
        assert set(result.config_sources) == STORABLE_KEYS

    @pytest.mark.asyncio
    async def test_503_when_llm_not_available(self, mock_admin_user):
        """Returns 503 when LLM provider is not initialized."""
        with pytest.raises(HTTPException) as exc_info:
            await get_llm_config(
                current_user=mock_admin_user,
                llm_provider=None,
            )
        assert exc_info.value.status_code == 503


# ============================================================
# PUT /api/v1/admin/llm/config
# ============================================================


class TestUpdateLLMConfig:
    """Tests for update_llm_config endpoint."""

    @pytest.fixture(autouse=True)
    def _cloud_mode(self, mock_settings):
        """PUT tests require cloud mode since standalone is read-only."""
        mock_settings.auth.auth_mode = "oauth"
        mock_settings.is_cloud = True
        with (
            patch(SETTINGS_PATCH, return_value=mock_settings),
            patch(
                "faultmaven.config.llm_config_overrides.stored_chat_provider",
                new_callable=AsyncMock,
                return_value=mock_settings.llm.chat_provider.value,
            ),
        ):
            yield

    @pytest.mark.asyncio
    async def test_local_mode_returns_403(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """Standalone deployment rejects config writes with 403."""
        mock_settings.auth.auth_mode = "local"
        mock_settings.is_cloud = False  # override the class-level cloud fixture
        request = LLMConfigUpdateRequest(primary_provider="fireworks")
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            with pytest.raises(HTTPException) as exc_info:
                await update_llm_config(
                    request=request,
                    current_user=mock_admin_user,
                    llm_provider=mock_llm_provider,
                )
            assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_update_primary_provider(self, mock_admin_user, mock_llm_provider):
        """Updating primary provider persists override and reloads."""
        request = LLMConfigUpdateRequest(primary_provider="fireworks")

        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            result = await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert result.updated_keys == ["chat_provider", "chat_model"]
        assert result.message == "Configuration updated and applied"
        mock_set.assert_called_once()
        # The stored chat model is cleared: the new provider runs its default,
        # never the old provider's CHAT_MODEL (#3436).
        assert mock_set.call_args[0][0] == {
            "chat_provider": "fireworks",
            "chat_model": "",
        }

    @pytest.mark.asyncio
    async def test_a_save_this_replica_refused_says_it_is_not_applied(
        self, mock_admin_user, mock_llm_provider
    ):
        """Stored, then refused by this replica's reload (#3436, R11): 200,
        and the message says what serves."""
        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value="The stored chat_model is invalid",
        ):
            result = await update_llm_config(
                request=LLMConfigUpdateRequest(primary_provider="fireworks"),
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert result.message == (
            "Configuration stored; this replica did not apply it: "
            "The stored chat_model is invalid"
        )

    @pytest.mark.asyncio
    async def test_update_api_key(self, mock_admin_user, mock_llm_provider):
        """Updating an API key persists and masks the key name in response."""
        request = LLMConfigUpdateRequest(
            provider_name="anthropic",
            api_key="sk-ant-new-key-123",
        )

        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            result = await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert "anthropic_api_key_updated" in result.updated_keys
        # Verify the actual key was passed to set_overrides
        call_args = mock_set.call_args
        assert call_args[0][0]["anthropic_api_key"] == "sk-ant-new-key-123"

    @pytest.mark.asyncio
    async def test_incapable_model_rejected_with_422(
        self, mock_admin_user, mock_llm_provider
    ):
        """A model that cannot serve the engine's response schemas is refused at
        the point of change. The startup gate only covers boot; this endpoint
        hot-reloads config afterwards, so without this check an operator could
        swap in a model the engine cannot drive and the deployment would only find
        out several turns into the next live investigation."""
        request = LLMConfigUpdateRequest(
            provider_name="anthropic", model="claude-3-haiku-20240307"
        )
        provider = MagicMock()
        provider.supports_engine_response_schemas = MagicMock(return_value=False)

        mock_llm_provider.registry.get_provider.return_value = provider

        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            with pytest.raises(HTTPException) as exc_info:
                await update_llm_config(
                    request=request,
                    current_user=mock_admin_user,
                    llm_provider=mock_llm_provider,
                )

        assert exc_info.value.status_code == 422
        assert "claude-3-haiku-20240307" in exc_info.value.detail
        # Nothing persisted — the rejection happens before save_and_reload.
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_capable_model_is_accepted(self, mock_admin_user, mock_llm_provider):
        """The converse: a capable model still saves, so the guard cannot have
        become a blanket refusal of model changes."""
        request = LLMConfigUpdateRequest(
            provider_name="anthropic", model="claude-sonnet-4-6"
        )
        provider = MagicMock()
        provider.supports_engine_response_schemas = MagicMock(return_value=True)

        mock_llm_provider.registry.get_provider.return_value = provider

        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            result = await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert "chat_model" in result.updated_keys
        assert mock_set.call_args[0][0]["chat_model"] == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_model_change_allowed_when_capacity_unknown(
        self, mock_admin_user, mock_llm_provider
    ):
        """Fails OPEN, matching the startup gate: a provider that does not report
        capacity must not have its model changes refused on speculation."""
        request = LLMConfigUpdateRequest(
            provider_name="anthropic", model="claude-9-9-new"
        )

        # A provider object that does not report capacity at all.
        mock_llm_provider.registry.get_provider.return_value = object()

        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            result = await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )

        assert "chat_model" in result.updated_keys
        mock_set.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_model_for_another_provider_is_refused(
        self, mock_admin_user, mock_llm_provider
    ):
        """A model belongs to a role: the save sets the chat provider's only,
        and names it CHAT_MODEL (#3436). Nothing is stored."""
        request = LLMConfigUpdateRequest(
            provider_name="gemini", model="gemini-3.5-flash"
        )
        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            with pytest.raises(HTTPException) as exc_info:
                await update_llm_config(
                    request=request,
                    current_user=mock_admin_user,
                    llm_provider=mock_llm_provider,
                )
        assert exc_info.value.status_code == 422
        assert "a model belongs to a role" in exc_info.value.detail
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_provider_switch_takes_a_model_of_the_new_provider(
        self, mock_admin_user, mock_llm_provider
    ):
        """The chat provider the request leaves is what the model is judged
        against: switching to gemini with a gemini model stores both."""
        request = LLMConfigUpdateRequest(
            primary_provider="gemini", provider_name="gemini", model="gemini-3.5-flash"
        )
        mock_llm_provider.registry.get_provider.return_value = object()
        with patch(
            "faultmaven.config.llm_config_overrides.save_and_reload",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_set:
            await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )
        assert mock_set.call_args[0][0] == {
            "chat_provider": "gemini",
            "chat_model": "gemini-3.5-flash",
        }

    @pytest.mark.asyncio
    async def test_unknown_provider_returns_422(
        self, mock_admin_user, mock_llm_provider
    ):
        """Unknown primary_provider returns 422."""
        request = LLMConfigUpdateRequest(primary_provider="nonexistent")

        with pytest.raises(HTTPException) as exc_info:
            await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_empty_update_returns_no_changes(
        self, mock_admin_user, mock_llm_provider
    ):
        """Empty request returns no-op response."""
        request = LLMConfigUpdateRequest()

        result = await update_llm_config(
            request=request,
            current_user=mock_admin_user,
            llm_provider=mock_llm_provider,
        )

        assert result.updated_keys == []
        assert result.message == "No changes requested"

    @pytest.mark.asyncio
    async def test_503_when_llm_not_available(self, mock_admin_user):
        """Returns 503 when LLM provider is not initialized."""
        request = LLMConfigUpdateRequest(primary_provider="anthropic")

        with pytest.raises(HTTPException) as exc_info:
            await update_llm_config(
                request=request,
                current_user=mock_admin_user,
                llm_provider=None,
            )
        assert exc_info.value.status_code == 503


# ============================================================
# POST /api/v1/admin/llm/config/test
# ============================================================


class TestLLMConnectionCheck:
    """Tests for check_llm_connection endpoint."""

    @pytest.mark.asyncio
    async def test_successful_connection(self, mock_admin_user, mock_llm_provider):
        """Successful provider test returns connected=True with latency."""
        request = LLMConnectionTestRequest(provider="anthropic")

        result = await check_llm_connection(
            request=request,
            current_user=mock_admin_user,
            llm_provider=mock_llm_provider,
        )

        assert result.provider == "anthropic"
        assert result.connected is True
        assert result.response_time_ms >= 0
        assert result.error_message is None
        assert result.model_used == "claude-3-5-sonnet-20241022"

    @pytest.mark.asyncio
    async def test_failed_connection(self, mock_admin_user, mock_llm_provider):
        """The failure body carries the exception's CLASS, never its message.

        The body used to carry ``str(e)``. It is a 200 rather than a 5xx, but
        the arm is a broad ``except`` and the text is whatever the provider SDK
        threw — a request URL, a proxy ``host:port``, an upstream body — so
        #1400 swept it with the rest of the API surface.

        Both halves are asserted, because each fails differently and the test
        is worth nothing with only one. **Absence** alone passes on the empty
        string and on a constant — which is what the first cut of this sweep
        shipped, and it is a regression rather than a fix: the Dashboard's LLM
        Config page renders ``error_message`` verbatim
        (``ProviderCard.tsx:293``) with no other diagnostic channel, so a
        constant makes a wrong key, a wrong base URL, a rate limit and a DNS
        failure render identically on the one endpoint that exists to say
        which. **Presence** alone passes on a body that appends the message
        after the class name.

        The exception is named rather than a bare ``Exception`` so the test
        exercises the distinction the carve-out exists for, and so the class
        name cannot be confused with a hardcoded word in the sentence.
        """

        class AuthenticationError(Exception):
            """Stands in for the provider SDK's own error class."""

        mock_provider = MagicMock()
        mock_provider._generate = AsyncMock(
            side_effect=AuthenticationError(
                "invalid x-api-key at https://api.anthropic.com/v1/messages"
            )
        )
        mock_llm_provider.registry.get_provider.return_value = mock_provider

        request = LLMConnectionTestRequest(provider="anthropic")

        result = await check_llm_connection(
            request=request,
            current_user=mock_admin_user,
            llm_provider=mock_llm_provider,
        )

        assert result.provider == "anthropic"
        assert result.connected is False
        # The SDK's message is absent, including the URL it embedded.
        assert "invalid x-api-key" not in (result.error_message or "")
        assert "api.anthropic.com" not in (result.error_message or "")
        # ...and the class, which is what an admin acts on, is present.
        assert result.error_message == "Connection test failed (AuthenticationError)"

    @pytest.mark.asyncio
    async def test_uninitialized_provider(self, mock_admin_user, mock_llm_provider):
        """Testing an uninitialized provider returns connected=False."""
        mock_llm_provider.registry.get_provider.return_value = None
        mock_llm_provider.registry.create_provider_for_test.return_value = None

        request = LLMConnectionTestRequest(provider="groq")

        result = await check_llm_connection(
            request=request,
            current_user=mock_admin_user,
            llm_provider=mock_llm_provider,
        )

        assert result.provider == "groq"
        assert result.connected is False
        assert result.error_message is not None
        assert (
            "groq" in result.error_message.lower()
            or "api key" in result.error_message.lower()
        )

    @pytest.mark.asyncio
    async def test_unknown_provider_returns_422(
        self, mock_admin_user, mock_llm_provider
    ):
        """Unknown provider name returns 422."""
        request = LLMConnectionTestRequest(provider="nonexistent")

        with pytest.raises(HTTPException) as exc_info:
            await check_llm_connection(
                request=request,
                current_user=mock_admin_user,
                llm_provider=mock_llm_provider,
            )
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_503_when_llm_not_available(self, mock_admin_user):
        """Returns 503 when LLM provider is not initialized."""
        request = LLMConnectionTestRequest(provider="anthropic")

        with pytest.raises(HTTPException) as exc_info:
            await check_llm_connection(
                request=request,
                current_user=mock_admin_user,
                llm_provider=None,
            )
        assert exc_info.value.status_code == 503


# ============================================================
# GET /api/v1/admin/config/status
# ============================================================


class _ChromaServerClient:
    """Stands in for ``chromadb.HttpClient``, which cannot be constructed
    without a reachable server. Its settings are chromadb's own ``Settings``,
    carrying the one field ``is_server_backed`` reads."""

    def get_settings(self):
        from chromadb.config import Settings

        return Settings(chroma_server_host="chroma.internal")


@pytest.fixture
async def live_backends(monkeypatch, tmp_path):
    """Builds the live objects ``GET /admin/config/status`` reads, and closes them.

    The endpoint reads the engine ``get_engine`` built and the Redis and ChromaDB
    clients the composition root put on ``app.state`` — never settings — so
    these are what a test must control. ``install`` puts them in place for one
    test; every client opened here is closed at teardown.
    """
    from types import SimpleNamespace

    import chromadb
    from fakeredis import aioredis as fake_aioredis
    from redis.asyncio import Redis
    from sqlalchemy import create_mock_engine
    from sqlalchemy.ext.asyncio import create_async_engine

    from faultmaven.infrastructure.persistence import database

    closers = []

    def sqlite_engine():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        closers.append(engine.dispose)
        return engine

    def postgresql_engine():
        # The standalone test lockfile ships no PostgreSQL driver, and the
        # dialect is all the endpoint reads — a mock engine carries the real one.
        return create_mock_engine(
            "postgresql://app@db.internal/faultmaven", executor=lambda *a, **k: None
        )

    def fake_redis():
        client = fake_aioredis.FakeRedis()
        closers.append(client.aclose)
        return client

    def real_redis():
        client = Redis(host="redis.internal")  # never connects
        closers.append(client.aclose)
        return client

    def local_chroma(name):
        return closed_at_teardown(chromadb.PersistentClient(path=str(tmp_path / name)))

    def install(app, *, engine, redis, kb, evidence):
        monkeypatch.setattr(database, "_engine", engine)
        app.state.redis_client = redis
        app.state.kb_chromadb_client = kb
        app.state.evidence_chromadb_client = evidence

    yield SimpleNamespace(
        sqlite_engine=sqlite_engine,
        postgresql_engine=postgresql_engine,
        fake_redis=fake_redis,
        real_redis=real_redis,
        local_chroma=local_chroma,
        server_chroma=_ChromaServerClient,
        install=install,
    )
    for close in reversed(closers):
        await close()


class TestGetEnvConfigStatus:
    """Tests for get_env_config_status endpoint."""

    @pytest.mark.asyncio
    async def test_returns_env_config(
        self, mock_admin_user, mock_settings, rate_limited_app, live_backends
    ):
        """Returns all environment configuration fields."""
        live_backends.install(
            rate_limited_app,
            engine=live_backends.sqlite_engine(),
            redis=live_backends.fake_redis(),
            kb=live_backends.local_chroma("kb"),
            evidence=live_backends.local_chroma("evidence"),
        )

        # Routing disagrees with settings (anthropic): the field reads routing.
        registry = MagicMock()
        registry.get_fallback_chain.return_value = ["fireworks", "openai"]
        rate_limited_app.state.llm_provider = MagicMock(registry=registry)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.auth_mode == "local"
        assert result.deployment == "standalone"
        assert result.db_backend == "sqlite"
        assert result.session_storage == "fakeredis (inmemory)"
        assert result.vector_storage == "chromadb (persistent, split: kb + evidence)"
        assert result.llm_provider == "fireworks"
        assert result.pii_redaction_enabled is False
        assert result.rate_limit_enabled is True
        assert result.timestamp is not None

    @pytest.mark.asyncio
    async def test_cloud_config(
        self,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        live_backends,
        tmp_path,
        monkeypatch,
    ):
        """Reports the backends a cloud pod actually holds.

        Run beside an ``alembic.ini`` whose ``sqlalchemy.url`` is the SQLite
        placeholder ``alembic/env.py`` overrides at run time — the file this
        endpoint used to read, which made every such pod report "sqlite". The
        storage settings are deliberately left at their standalone values: the
        endpoint reads none of them, so they cannot be what produces the answer.
        (Whether ``REDIS_HOST`` alone yields a real Redis client is the Redis
        factory's contract, not this endpoint's.)
        """
        mock_settings.auth.auth_mode = "oauth"
        mock_settings.is_cloud = True
        mock_settings.server.environment = MagicMock(value="production")
        mock_settings.protection.protection_enabled = True
        (tmp_path / "alembic.ini").write_text(
            "[alembic]\nsqlalchemy.url = sqlite:///data/faultmaven.db\n"
        )
        monkeypatch.chdir(tmp_path)
        live_backends.install(
            rate_limited_app,
            engine=live_backends.postgresql_engine(),
            redis=live_backends.real_redis(),
            kb=live_backends.server_chroma(),
            evidence=live_backends.server_chroma(),
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.auth_mode == "oauth"
        assert result.deployment == "cloud"
        assert result.db_backend == "postgresql"
        assert result.session_storage == "redis"
        assert result.vector_storage == "chromadb (server)"
        assert result.pii_redaction_enabled is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_cloud", "client", "expected"),
        [
            (False, "real_redis", "redis"),
            (False, "fake_redis", "fakeredis (inmemory)"),
            (True, "real_redis", "redis"),
            (True, "fake_redis", "fakeredis (inmemory)"),
        ],
    )
    async def test_session_storage_is_the_client_not_the_deployment_mode(
        self,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        live_backends,
        is_cloud,
        client,
        expected,
    ):
        """Every mode against every client, so an answer inferred from the mode
        cannot pass: a standalone install pointed at a real Redis must read
        "redis", and a stand-in must read as one whatever the mode says."""
        mock_settings.is_cloud = is_cloud
        live_backends.install(
            rate_limited_app,
            engine=live_backends.sqlite_engine(),
            redis=getattr(live_backends, client)(),
            kb=None,
            evidence=None,
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.session_storage == expected

    @pytest.mark.asyncio
    async def test_session_ttl_is_the_built_stores_not_the_setting(
        self,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        live_backends,
        monkeypatch,
    ):
        """The TTL the store gives every session write, read off the store the
        composition root built (#2301): the setting and the store disagreed
        for as long as the store ignored it, and only the store could show it."""
        from faultmaven.config.settings import FaultMavenSettings
        from faultmaven.container.providers.infrastructure import (
            create_session_store,
        )

        redis = live_backends.fake_redis()
        live_backends.install(
            rate_limited_app,
            engine=live_backends.sqlite_engine(),
            redis=redis,
            kb=None,
            evidence=None,
        )
        monkeypatch.setenv("SESSION_TIMEOUT_MINUTES", "7")
        rate_limited_app.state.session_store = create_session_store(
            redis, FaultMavenSettings(_env_file=None)
        )
        # What the endpoint must NOT read: the settings it is handed.
        mock_settings.session.timeout_minutes = 45

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.session_ttl_seconds == 7 * 60

    @pytest.mark.asyncio
    async def test_db_backend_is_the_engine_not_the_configured_url(
        self, mock_admin_user, mock_settings, rate_limited_app, live_backends
    ):
        """``get_engine`` accepts an override, so the configured URL is only a
        claim about which database serves queries; the engine's dialect is the
        fact."""
        mock_settings.database.database_url = "sqlite+aiosqlite:///./faultmaven.db"
        live_backends.install(
            rate_limited_app,
            engine=live_backends.postgresql_engine(),
            redis=live_backends.fake_redis(),
            kb=None,
            evidence=None,
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.db_backend == "postgresql"

    @pytest.mark.asyncio
    async def test_vector_storage_is_the_clients_not_the_configuration(
        self, mock_admin_user, mock_settings, rate_limited_app, live_backends
    ):
        """A configured server that fell back to local trees reads as local.

        ``CHROMADB_URL`` set is what the old read believed; standalone's factory
        substitutes a ``PersistentClient`` when that server is unreachable.
        """
        mock_settings.database.vector_storage_type = "chromadb"
        mock_settings.database.chromadb_url = "http://chroma.internal:8000"
        live_backends.install(
            rate_limited_app,
            engine=live_backends.sqlite_engine(),
            redis=live_backends.fake_redis(),
            kb=live_backends.local_chroma("kb"),
            evidence=live_backends.local_chroma("evidence"),
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.vector_storage == "chromadb (persistent, split: kb + evidence)"

    @pytest.mark.asyncio
    async def test_vector_storage_reports_clients_that_disagree(
        self, mock_admin_user, mock_settings, rate_limited_app, live_backends
    ):
        """The server dropping between the two constructions leaves one of each."""
        live_backends.install(
            rate_limited_app,
            engine=live_backends.sqlite_engine(),
            redis=live_backends.fake_redis(),
            kb=live_backends.server_chroma(),
            evidence=live_backends.local_chroma("evidence"),
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.vector_storage == "chromadb (kb: server, evidence: persistent)"

    @pytest.mark.asyncio
    async def test_backends_before_anything_was_built(
        self, mock_admin_user, mock_settings, live_backends
    ):
        """Nothing built is reported as such, not guessed from settings."""
        app = FastAPI()
        live_backends.install(app, engine=None, redis=None, kb=None, evidence=None)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(app), current_user=mock_admin_user
            )

        assert result.db_backend == "not initialized"
        assert result.session_storage == "not initialized"
        assert result.session_ttl_seconds is None
        assert result.vector_storage == "disabled"

    @pytest.mark.asyncio
    async def test_request_protection_is_reported_hardened_by_default(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """The posture an operator cannot otherwise read (fm#985 item 15).

        "Is my rate limiter opt-out?" has no other observable: a deployment
        honouring ``X-Dev-Bypass`` serves exactly like one that does not, right
        up until somebody sends the header. Before this the answer was "yes" on
        every standalone quickstart, and nothing said so.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        posture = result.features["request_protection_hardened"]
        assert posture.enabled is True
        assert "no header skips" in posture.description.lower()

    @pytest.mark.asyncio
    async def test_request_protection_reports_the_headers_that_are_armed(
        self, mock_admin_user, mock_settings, monkeypatch
    ):
        """False, and it names what to go and remove.

        The header names are not secrets — the whole defect is that anyone can
        send them — and they are the actionable part of the report.
        """
        from faultmaven.api.protection import setup_protection_middleware

        monkeypatch.setenv("PROTECTION_PROFILE", "development")
        app = FastAPI()
        setup_protection_middleware(app, environment=Environment.DEVELOPMENT)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(app), current_user=mock_admin_user
            )

        posture = result.features["request_protection_hardened"]
        assert posture.enabled is False
        assert "X-Dev-Bypass" in posture.description

    @pytest.mark.asyncio
    async def test_request_protection_is_not_reported_hardened_with_no_limiter(
        self, mock_admin_user, mock_settings, unprotected_app
    ):
        """No limiter is the worse state, not the safest one.

        Folding "installed and honouring nothing" together with "nothing
        installed" would paint an unprotected app green on the one field an
        auditor reads for this. Same call ``token_revocation_durable`` makes
        for an absent store.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(unprotected_app), current_user=mock_admin_user
            )

        posture = result.features["request_protection_hardened"]
        assert posture.enabled is False
        assert "no rate limiter" in posture.description.lower()
        assert result.rate_limit_enabled is False

    @pytest.mark.asyncio
    async def test_the_degrade_posture_is_reported_from_the_installed_limiter(
        self, mock_admin_user, mock_settings, monkeypatch
    ):
        """fm#1566 moved this posture; the ruling's standing condition is that
        a moved posture be readable from the running system.

        Both answers are exercised through the real install path, because the
        point of reading it off ``user_middleware`` is that it cannot disagree
        with what runs. The KEY IS UNSET here, deliberately: these are the two
        profiles' defaults, and the two boxes differ only in
        ``is_cloud_deployment``. A report derived from configuration would have
        to combine ``PROTECTION_PROFILE`` (unset) with ``DEPLOYMENT_MODE`` to
        get either answer, which is the combination no operator can do by eye
        and the reason this field is read off the installed middleware.
        """
        from faultmaven.api.protection import setup_protection_middleware

        monkeypatch.delenv("PROTECTION_PROFILE", raising=False)
        monkeypatch.delenv("PROTECTION_RATE_LIMIT_FAIL_OPEN", raising=False)

        self_hosted = FastAPI()
        setup_protection_middleware(self_hosted, environment=Environment.PRODUCTION)

        fleet = FastAPI()
        setup_protection_middleware(
            fleet, environment=Environment.PRODUCTION, is_cloud_deployment=True
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            self_hosted_result = await get_env_config_status(
                request=_request_for(self_hosted), current_user=mock_admin_user
            )
            fleet_result = await get_env_config_status(
                request=_request_for(fleet), current_user=mock_admin_user
            )

        open_posture = self_hosted_result.features["request_protection_fails_open"]
        assert open_posture.enabled is True
        assert "fakeredis" in open_posture.description.lower()

        closed_posture = fleet_result.features["request_protection_fails_open"]
        assert closed_posture.enabled is False, (
            "a cloud fleet was reported as failing open while its installed "
            "limiter defaults fail-closed — the key was reported, not the "
            "limiter"
        )
        assert "503" in closed_posture.description

    @pytest.mark.asyncio
    async def test_the_two_limiter_fields_never_disagree_about_whether_one_exists(
        self, mock_admin_user, mock_settings
    ):
        """One stack, one answer to "is a limiter installed".

        The first draft of ``_installed_fail_open_on_redis_error`` returned
        ``None`` both for "no limiter" and for "a limiter whose settings object
        does not carry the attribute", and the description rendered the first
        wording for both — so a process with a limiter installed was told
        *"No rate limiter is installed on this process"* while
        ``request_protection_hardened``, walking the same stack, reported it
        present. Two adjacent fields on one response contradicting each other,
        on the only surface where this posture is readable at all.

        Existence now comes from one reader for both fields. The middleware
        here is installed with a settings object that answers every other
        question and simply has no degrade policy on it — the exact shape that
        produced the contradiction.
        """
        from faultmaven.api.middleware import RateLimitMiddleware

        class _SettingsWithoutADegradePolicy:
            protection_bypass_headers: list = []

        app = FastAPI()
        app.add_middleware(
            RateLimitMiddleware, settings=_SettingsWithoutADegradePolicy()
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(app), current_user=mock_admin_user
            )

        degrade = result.features["request_protection_fails_open"]
        hardened = result.features["request_protection_hardened"]

        assert "no rate limiter" not in degrade.description.lower(), (
            "the degrade field denied a limiter that is installed; "
            f"description={degrade.description!r}"
        )
        assert "could not be read" in degrade.description
        assert degrade.enabled is False, "unknown must not be reported as fail-open"
        # ... and the sibling agrees a limiter exists, which is the whole point.
        assert "no rate limiter" not in hardened.description.lower()

    @pytest.mark.asyncio
    async def test_the_degrade_posture_is_not_reported_open_with_no_limiter(
        self, mock_admin_user, mock_settings, unprotected_app
    ):
        """No limiter is not "fails open"; it is "there is nothing to degrade".

        ``enabled`` is False in both cases, so the description is what
        separates them — the same call ``request_protection_hardened`` makes.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(unprotected_app), current_user=mock_admin_user
            )

        posture = result.features["request_protection_fails_open"]
        assert posture.enabled is False
        assert "no rate limiter" in posture.description.lower()

    @pytest.mark.asyncio
    async def test_consent_skip_reports_inactive_when_no_redirect_is_pinned(
        self, mock_admin_user, mock_settings, oauth_mounted_app
    ):
        """The state an operator cannot otherwise observe.

        An unpinned deployment renders the consent screen exactly as it always
        did, so "the skip never activated" looks identical to "the skip is
        working" from outside. This endpoint is where that is answerable — not
        a startup log line, which has rolled out of ``kubectl logs`` by the time
        anyone asks.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )

        feature = result.features["first_party_consent_skip"]
        assert feature.enabled is False
        assert "OAUTH_FIRST_PARTY_REDIRECT_PATTERNS" in feature.config_hint

    @pytest.mark.asyncio
    async def test_consent_skip_reports_active_once_a_redirect_is_pinned(
        self, mock_admin_user, mock_settings, oauth_mounted_app
    ):
        """The fully configured deployment — every half the skip needs.

        The redirect is the half that carries the proof, but it is not the
        whole condition: ``_is_first_party`` also requires the client list,
        ``validate_authorization_request`` requires that client to be allowed
        at all, and the whole flow requires the OAuth router to be mounted.
        Setting all of them is what makes this True mean "the skip can fire".
        """
        _pin_first_party(mock_settings)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )

        assert result.features["first_party_consent_skip"].enabled is True

    @pytest.mark.asyncio
    async def test_consent_skip_reports_inactive_when_the_oauth_flow_is_not_mounted(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """No authorize endpoint, so no consent screen and nothing to skip.

        The RUNTIME half of the question, and the reason it is asked of the app
        rather than of ``oauth_enabled``: what matters is whether this process
        serves the flow, and ``rate_limited_app`` is a real app that does not.
        """
        _pin_first_party(mock_settings)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.features["first_party_consent_skip"].enabled is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "missing_half",
        ["oauth_first_party_clients", "oauth_first_party_redirect_patterns"],
        ids=["no-client-listed", "no-redirect-pinned"],
    )
    async def test_consent_skip_reports_inactive_when_a_required_half_is_missing(
        self, mock_admin_user, mock_settings, oauth_mounted_app, missing_half
    ):
        """``_is_first_party`` needs a hit in BOTH lists, so either being empty
        means no client skips consent however carefully the other was set.

        Parametrised because the halves fail independently: a predicate that
        conjoined only one of them would pass the other case and look done.
        """
        _pin_first_party(mock_settings)
        setattr(mock_settings.auth, missing_half, [])

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )

        assert result.features["first_party_consent_skip"].enabled is False

    @pytest.mark.asyncio
    async def test_consent_skip_reports_inactive_when_the_client_is_not_allowed(
        self, mock_admin_user, mock_settings, oauth_mounted_app
    ):
        """A first-party client absent from ``oauth_allowed_clients`` never
        reaches ``_is_first_party`` at all.

        ``validate_authorization_request`` runs FIRST (oauth.py) and refuses an
        unknown client before any consent decision is made, so pinning a
        redirect for a client the deployment does not admit skips nothing.
        ``settings.py`` states the requirement; this is it, enforced.
        """
        _pin_first_party(mock_settings)
        mock_settings.auth.oauth_allowed_clients = ["some-other-client"]

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )

        assert result.features["first_party_consent_skip"].enabled is False

    @pytest.mark.asyncio
    async def test_no_consent_required_reports_the_outcome_as_active(
        self, mock_admin_user, mock_settings, oauth_mounted_app
    ):
        """``OAUTH_REQUIRE_CONSENT=false`` prompts nobody, so the outcome the
        feature describes holds for every client.

        The outermost term in the authorize leg (``if oauth_require_consent and
        not first_party``). Reporting this deployment as *disabled* — which the
        first version of the fix did — is the same substitution as #1234 with
        the sign flipped: describing a mechanism rather than the effect.
        """
        mock_settings.auth.oauth_enabled = True
        mock_settings.auth.oauth_require_consent = False
        mock_settings.auth.oauth_first_party_clients = []
        mock_settings.auth.oauth_first_party_redirect_patterns = []

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )

        assert result.features["first_party_consent_skip"].enabled is True

    @pytest.mark.asyncio
    async def test_retry_ladder_reports_coherent_on_the_shipped_defaults(
        self, monkeypatch, mock_admin_user, mock_settings, rate_limited_app
    ):
        """LLM_REQUEST_TIMEOUT=30 against AGENT_REQUEST_TIMEOUT=120 fits.

        Both ladders (#1294): a hung provider's 2x30 + 2s = 62s, and a slow
        5xx's 3x30 + 14s of backoff = 104s, each inside a 120s turn. The env
        var is cleared because ``resolve_request_timeout`` honours it over the
        settings value, and this box's own ``.env`` sets it to a breaching 90 —
        a test that read the developer's environment would assert nothing about
        the code.
        """
        monkeypatch.delenv("LLM_REQUEST_TIMEOUT", raising=False)
        _strict_chat_provider(mock_settings)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        feature = result.features["llm_retry_ladder_fits_turn_budget"]
        assert feature.enabled is True
        assert "hung or 504-answering LLM provider gets 2 of 2 attempts" in (
            feature.description
        )
        assert "62s" in feature.description
        assert "slow non-504 5xx gets 3 of 3 attempts: 104s" in feature.description
        assert "the tool loop's own attempt comes first" in feature.description

    @pytest.mark.asyncio
    async def test_retry_ladder_reports_incoherent_on_the_cluster_shape(
        self, monkeypatch, mock_admin_user, mock_settings, rate_limited_app
    ):
        """The live-cluster configuration: gemini pinned to 120s / 240s.

        A hung provider's 2x120 + 2 = 242s and a slow 5xx's 3x120 + 14 = 374s,
        both against a 240s turn. Nothing else in the system reports it, which
        is why it sat unnoticed: turns look fine until a provider hangs, and
        then the answer is an opaque 504.
        """
        monkeypatch.delenv("LLM_REQUEST_TIMEOUT", raising=False)
        mock_settings.llm.request_timeout = 30
        _strict_chat_provider(mock_settings, {"anthropic": 120})
        mock_settings.agent.timeout_for_provider.return_value = 240

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        feature = result.features["llm_retry_ladder_fits_turn_budget"]
        assert feature.enabled is False
        # The number that matters to an operator: a hung provider gets ONE of
        # its two attempts, a slow 5xx one of three.
        assert "gets 1 of 2 attempts" in feature.description
        assert "242s" in feature.description
        assert "gets 1 of 3 attempts: 374s" in feature.description
        assert "LLM_REQUEST_TIMEOUT" in feature.config_hint

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "deadline_fits,status_fits", [(True, False), (False, True), (True, True)]
    )
    async def test_retry_ladder_is_coherent_only_when_both_ladders_fit(
        self,
        monkeypatch,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        deadline_fits,
        status_fits,
    ):
        """One verdict over two ladders (#1294): either breaching reads false.

        The shipped ``RetryConfig`` cannot make the deadline ladder breach
        alone (``2T + 2 < 3T + 14``), so the report's composition is replaced
        with plans whose verdicts are set, to reach both arms of the ``and``.
        """
        import dataclasses

        from faultmaven.config import retry_budget

        shipped = retry_budget.model_retry_ladders(
            agent_timeout=120, attempt_seconds=30
        )
        budget = retry_budget.RetryLadderBudget(
            deadline_shaped=dataclasses.replace(
                shipped.deadline_shaped, fits=deadline_fits
            ),
            status_shaped=dataclasses.replace(shipped.status_shaped, fits=status_fits),
        )
        monkeypatch.setattr(
            retry_budget, "describe_retry_ladder_budget", lambda settings: budget
        )

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        feature = result.features["llm_retry_ladder_fits_turn_budget"]
        assert feature.enabled is (deadline_fits and status_fits)

    @pytest.mark.asyncio
    async def test_retry_ladder_breach_on_the_long_ladder_alone_reads_false(
        self, monkeypatch, mock_admin_user, mock_settings, rate_limited_app
    ):
        """T=40 at a 120s turn: a hung provider's 82s ladder fits, a slow 5xx's
        134s one does not, and the entry says so for each."""
        monkeypatch.delenv("LLM_REQUEST_TIMEOUT", raising=False)
        mock_settings.llm.request_timeout = 30
        _strict_chat_provider(mock_settings, {"anthropic": 40})
        mock_settings.agent.timeout_for_provider.return_value = 120

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        feature = result.features["llm_retry_ladder_fits_turn_budget"]
        assert feature.enabled is False
        assert "gets 2 of 2 attempts" in feature.description
        assert "82s" in feature.description
        assert "gets 2 of 3 attempts: 134s" in feature.description

    @pytest.mark.asyncio
    async def test_retry_ladder_honours_the_env_override_the_router_honours(
        self, monkeypatch, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``LLM_REQUEST_TIMEOUT`` beats the settings value at the router, so it
        must beat it here too — a report that read only the settings field would
        certify an env-configured breach as safe."""
        monkeypatch.setenv("LLM_REQUEST_TIMEOUT", "600")

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.features["llm_retry_ladder_fits_turn_budget"].enabled is False

    @pytest.mark.asyncio
    async def test_turn_timing_reports_the_ceiling_clients_are_told(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``turn_timing`` is the ceiling and response bound for the chat
        provider in force (#1905), from the resolver the turn route and
        ``/meta/capabilities`` read, and it follows a provider switch."""
        from faultmaven.core.investigation.turn_budget import (
            AUTO_TITLE_TIMEOUT_SECONDS,
            TURN_COMMIT_RESERVE_SECONDS,
        )

        overrides = {"groq": 300}
        mock_settings.agent.timeout_for_provider = lambda name: overrides.get(name, 120)
        reports = {}
        for provider in ("groq", "openai"):
            mock_settings.llm.chat_provider = MagicMock(value=provider)
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
            reports[provider] = result.turn_timing

        after_ceiling = TURN_COMMIT_RESERVE_SECONDS + AUTO_TITLE_TIMEOUT_SECONDS
        assert reports["groq"].chat_provider == "groq"
        assert reports["groq"].turn_ceiling_seconds == 300.0
        assert reports["groq"].turn_response_bound_seconds == 300.0 + after_ceiling
        assert reports["openai"].turn_ceiling_seconds == 120.0
        assert reports["openai"].turn_response_bound_seconds == 120.0 + after_ceiling

    async def test_prompt_budget_reports_what_the_engines_first_build_applies(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``prompt_budget`` (#3411) resolves through the engine's own
        ``prompt_sizing_identity``. Behind the router, which names nothing, it
        is the route the router is asked for (#3418): a known chat model gets
        its ceiling, an uncurated one none. A provider naming a known model
        gets that model's ceiling."""
        from faultmaven.config.settings import LLMProvider, LLMSettings

        reports = {}
        for name, provider, llm in (
            (
                "router",
                SimpleNamespace(),
                LLMSettings.model_construct(
                    chat_provider=LLMProvider.ANTHROPIC, chat_model="claude-sonnet-4-6"
                ),
            ),
            (
                "router_uncurated",
                SimpleNamespace(),
                LLMSettings.model_construct(
                    chat_provider=LLMProvider.LOCAL, chat_model="house-model-7b"
                ),
            ),
            (
                "named",
                SimpleNamespace(
                    provider_name="openai",
                    config=SimpleNamespace(default_model="gpt-4o"),
                ),
                LLMSettings.model_construct(chat_provider=LLMProvider.ANTHROPIC),
            ),
        ):
            rate_limited_app.state.llm_provider = provider
            mock_settings.llm = llm
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
            reports[name] = result.prompt_budget

        assert reports["router"].configured_target_tokens == 32_000
        assert reports["router"].target_tokens == 32_000
        assert reports["router"].hard_ceiling_tokens == 200_000 - 8_000
        assert reports["router"].window_known is True
        assert reports["router_uncurated"].hard_ceiling_tokens is None
        assert reports["router_uncurated"].window_known is False
        assert reports["named"].hard_ceiling_tokens == 128_000 - 8_000
        assert reports["named"].window_known is True

    def test_the_ladder_report_runs_against_the_real_settings_object(self):
        """The other three tests drive a ``MagicMock``, which answers any
        attribute name — including a misspelled one. This one asks the real
        settings class, so a rename on either timeout map lands here."""
        from faultmaven.config.retry_budget import describe_retry_ladder_budget
        from faultmaven.config.settings import get_settings

        budget = describe_retry_ladder_budget(get_settings())
        assert budget.status_shaped.paid_attempts == 3
        assert budget.deadline_shaped.paid_attempts == 2
        for plan in (budget.deadline_shaped, budget.status_shaped):
            assert plan.attempts >= 1
            assert plan.full_ladder_seconds > 0

    @pytest.mark.asyncio
    async def test_consent_skip_matches_the_predicate_that_actually_gates_it(
        self, mock_admin_user, mock_settings, oauth_mounted_app
    ):
        """Cross-check the report against ``_is_first_party`` itself.

        Both halves present is reported enabled AND the real gate admits the
        shipped client; drop the client list and both flip. Asserting the pair
        together is what makes this a claim about the skip rather than about
        this endpoint's own arithmetic.
        """
        from faultmaven.modules.auth.api.oauth import _is_first_party

        _pin_first_party(mock_settings)
        redirect = "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org"

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            configured = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )
        assert configured.features["first_party_consent_skip"].enabled is True
        assert _is_first_party("faultmaven-copilot", redirect, mock_settings) is True

        mock_settings.auth.oauth_first_party_clients = []
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            stripped = await get_env_config_status(
                request=_request_for(oauth_mounted_app), current_user=mock_admin_user
            )
        assert stripped.features["first_party_consent_skip"].enabled is False
        assert _is_first_party("faultmaven-copilot", redirect, mock_settings) is False

    @pytest.mark.asyncio
    async def test_rate_limit_enabled_is_false_when_middleware_absent(
        self, mock_admin_user, mock_settings, unprotected_app
    ):
        """An unprotected app must not report itself rate limited.

        This is the half of fm#985 item 16 that mattered. The removed
        ``settings.security.rate_limit_enabled`` defaulted to ``True`` and was
        read by no enforcement path, so ``SKIP_SERVICE_CHECKS=True`` — which at
        the time installed no protection middleware at all — still reported
        *enabled*, and the dashboard drew a green "Rate Limiting: enabled" row
        over a deployment anyone could flood. fm#990 has since removed that
        gate, but the development carve-out still produces the same app, so the
        property this asserts is unchanged.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(unprotected_app), current_user=mock_admin_user
            )

        assert result.rate_limit_enabled is False

    # The "a retired env key cannot talk this field out of the truth" case is
    # NOT tested here, deliberately. This module patches ``get_settings`` to a
    # MagicMock, so a monkeypatched RATE_LIMIT_ENABLED never reaches a settings
    # object and the test would assert nothing while appearing to. It is tested
    # where it can bite, against a real ``SecuritySettings``:
    # tests/unit/config/test_settings_mapping.py::TestRateLimitingIsNotASetting.


def _secret(value: str) -> MagicMock:
    """A ``SecretStr``-shaped double: truthy, with ``get_secret_value``."""
    key = MagicMock()
    key.get_secret_value.return_value = value
    return key


def _mount_oauth_router(app: FastAPI) -> FastAPI:
    """Mount the REAL OAuth router, the way ``main.py`` mounts it.

    The consent skip is reported from whether this process serves the
    authorize leg, so the fixture has to actually serve it. Mounting the real
    router rather than a look-alike route is what stops the test agreeing with
    a hand-rolled stand-in: if the router's path ever moves, this goes red
    instead of quietly measuring a path nobody serves.
    """
    from faultmaven.modules.auth.api.oauth import router as oauth_router

    app.include_router(oauth_router, prefix="/api/v1")
    # The fixture's own premise, asserted — through the flattener, because the
    # router arrives by ``include_router`` and FastAPI 0.137.0 stopped copying an
    # included router's routes into ``app.routes``. A flat walk here asserts the
    # premise is FALSE on any FastAPI at or above that, so the fixture errors
    # and takes its whole class with it while the code under test is fine.
    assert _serves_the_authorize_leg(app)
    return app


def _serves_the_authorize_leg(app: FastAPI) -> bool:
    """Does ``app`` serve the OAuth authorize leg? Read through the flattener."""
    from faultmaven.api.route_enumeration import iter_served_routes

    return any(
        served.path.endswith("/auth/oauth/authorize")
        for served in iter_served_routes(app)
    )


@pytest.fixture
def oauth_mounted_app(rate_limited_app) -> FastAPI:
    """A protected app that also serves the OAuth authorize leg."""
    return _mount_oauth_router(rate_limited_app)


def _pin_first_party(settings) -> None:
    """Every SETTING the first-party consent skip needs, and nothing runtime."""
    settings.auth.oauth_enabled = True
    settings.auth.oauth_require_consent = True
    settings.auth.oauth_allowed_clients = ["faultmaven-copilot"]
    settings.auth.oauth_first_party_clients = ["faultmaven-copilot"]
    settings.auth.oauth_first_party_redirect_patterns = [
        r"^https://abcdefghijklmnopabcdefghijklmnop\.chromiumapp\.org/?$"
    ]


def _set_tracing_runtime(monkeypatch, *, sdk: bool, configured: bool, active=True):
    """Drive the two runtime facts ``tracing_is_effective`` reads.

    ``sdk`` and ``configured`` make the trace record; ``active`` is
    served by a stand-in ``opik`` installed into ``sys.modules``. The stand-in
    matters in BOTH directions of the environment: this repo's venv has no
    ``opik`` at all, while CI's Test Cloud job installs the ``[cloud]`` extra
    and does. Patching the module in means these arms assert the same thing in
    both, instead of one of them passing by accident of what is installed.
    """
    import sys
    import types

    from faultmaven.infrastructure.observability import opik_sdk

    record = opik_sdk.TraceBackend(sdk_available=sdk, configured=sdk and configured)
    monkeypatch.setattr(opik_sdk, "_record", record)
    monkeypatch.setattr(opik_sdk, "SPAN_TAGGING_AVAILABLE", sdk)

    fake = types.ModuleType("opik")
    fake.__file__ = "/stand-in/opik/__init__.py"
    fake.is_tracing_active = lambda: active
    monkeypatch.setitem(sys.modules, "opik", fake)


async def _feature(user, settings, app, name):
    with patch(SETTINGS_PATCH, return_value=settings):
        result = await get_env_config_status(
            request=_request_for(app), current_user=user
        )
    return result.features[name]


async def _tracing_enabled(user, settings, app) -> bool:
    return (await _feature(user, settings, app, "llm_tracing")).enabled


async def _web_search_feature(user, settings, app):
    return await _feature(user, settings, app, "web_search")


def _store_over_a_real_schema(tmp_path, *, with_table: bool):
    """A ``SqlTokenRevocationStore`` over SQLite, with or without its table.

    ``with_table=False`` is the deployment this field exists for: standalone,
    upgraded rather than re-provisioned, so the single in-place-edited baseline
    was already stamped and ``token_revocations`` never appeared (#828 delta
    review).
    """
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from faultmaven.infrastructure.persistence.models import Base
    from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
        SqlTokenRevocationStore,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'status.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    created = {"done": False}

    @asynccontextmanager
    async def factory():
        if with_table and not created["done"]:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            created["done"] = True
        session = sessions()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    return SqlTokenRevocationStore(session_factory=factory), engine


class TestTokenRevocationDurableAnswersWhetherRevocationIsInForce:
    """The field claims revocations survive a restart. It has to mean it.

    Two ways it used to be wrong: deciding by class NAME (a subclass of the
    durable store reported non-durable), and deciding by TYPE ALONE (a store
    whose table does not exist reported durable, with "…survive an API
    restart", on exactly the deployment where the question is urgent).
    """

    @pytest.mark.asyncio
    async def test_a_subclass_of_the_durable_store_reports_durable(
        self, mock_admin_user, mock_settings, rate_limited_app, tmp_path
    ):
        from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
            SqlTokenRevocationStore,
        )

        store, engine = _store_over_a_real_schema(tmp_path, with_table=True)

        class DeploymentSpecificStore(SqlTokenRevocationStore):
            pass

        rate_limited_app.state.token_revocation_store = DeploymentSpecificStore(
            session_factory=store._session_factory
        )
        try:
            feature = await _feature(
                mock_admin_user,
                mock_settings,
                rate_limited_app,
                "token_revocation_durable",
            )
        finally:
            await engine.dispose()

        assert feature.enabled is True
        assert "DeploymentSpecificStore" in feature.description

    @pytest.mark.asyncio
    async def test_a_store_whose_table_is_missing_reports_not_durable(
        self, mock_admin_user, mock_settings, rate_limited_app, tmp_path
    ):
        """The upgraded-not-wiped deployment (#828 delta review).

        Type alone said durable here. Revocation is in fact unanswerable —
        every read raises, which before #1478 ``AuthService._is_revoked``
        turned into False and now turns into a 503 refusal — so the one
        observable added to answer "are my revocations in force?" was giving
        the wrong answer in the only state where it matters.
        """
        store, engine = _store_over_a_real_schema(tmp_path, with_table=False)
        rate_limited_app.state.token_revocation_store = store
        try:
            feature = await _feature(
                mock_admin_user,
                mock_settings,
                rate_limited_app,
                "token_revocation_durable",
            )
        finally:
            await engine.dispose()

        assert feature.enabled is False
        assert "cannot read its storage" in feature.description
        assert "token_revocations" in feature.description
        # The exception TYPE, never the driver's message. SQLAlchemy's carries
        # the full statement and its bound parameters, and this endpoint's body
        # is not where a schema and live parameter values belong (#828 delta
        # review). The detail is logged instead.
        assert "OperationalError" in feature.description
        for leaked in ("SELECT", "FROM token_revocations WHERE", "[parameters:"):
            assert (
                leaked not in feature.description
            ), f"the driver message reached the API response body: {leaked!r}"

    @pytest.mark.asyncio
    async def test_a_cache_backed_store_reports_not_durable(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        import fakeredis.aioredis as fakeredis_aio

        from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
            RedisTokenRevocationStore,
        )

        rate_limited_app.state.token_revocation_store = RedisTokenRevocationStore(
            fakeredis_aio.FakeRedis(decode_responses=True), key_prefix="revoked:token:"
        )

        feature = await _feature(
            mock_admin_user, mock_settings, rate_limited_app, "token_revocation_durable"
        )

        assert feature.enabled is False
        assert "held in the cache" in feature.description

    @pytest.mark.asyncio
    async def test_no_store_at_all_says_unenforceable_not_cached(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """With no store there IS no cache holding anything (#767).

        The description used to fall through to "Revocation state is held in
        the cache", contradicting its own hint, because the branch keyed on
        ``durable`` rather than on whether a store existed.
        """
        rate_limited_app.state.token_revocation_store = None

        feature = await _feature(
            mock_admin_user, mock_settings, rate_limited_app, "token_revocation_durable"
        )

        assert feature.enabled is False
        assert "unenforceable" in feature.description
        assert "held in the cache" not in feature.description

    @pytest.mark.asyncio
    async def test_a_store_that_is_falsy_is_still_a_store(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``is not None``, not truthiness.

        A store defining ``__len__`` and currently empty reported "none" from
        the name field while ``isinstance`` reported it durable — two halves of
        one entry disagreeing about whether a store exists.
        """
        import fakeredis.aioredis as fakeredis_aio

        from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
            RedisTokenRevocationStore,
        )

        class EmptyIsFalsy(RedisTokenRevocationStore):
            def __len__(self):
                return 0

        rate_limited_app.state.token_revocation_store = EmptyIsFalsy(
            fakeredis_aio.FakeRedis(decode_responses=True), key_prefix="revoked:token:"
        )

        feature = await _feature(
            mock_admin_user, mock_settings, rate_limited_app, "token_revocation_durable"
        )

        assert "EmptyIsFalsy" in feature.description
        assert "none" not in feature.description


def _pure_settings_answer(feature: str, settings) -> bool:
    """What a SETTINGS-ONLY implementation of ``feature`` would report.

    The shape the population rule forbids — each entry is the most plausible
    version someone would write from configuration alone, including the two
    this endpoint actually shipped (``opik_enabled``; ``enable_web_search and
    <a key>``).

    Used to measure that each scenario's OFF arm can discriminate, rather than
    trusting that it does.
    """
    auth = settings.auth
    if feature == "llm_tracing":
        return bool(settings.observability.opik_enabled)
    if feature == "web_search":
        return bool(settings.knowledge.enable_web_search) and bool(
            settings.knowledge.tavily_api_key or settings.tools.web_search_api_key
        )
    if feature == "first_party_consent_skip":
        return (
            bool(auth.oauth_enabled)
            and bool(auth.oauth_first_party_clients)
            and bool(auth.oauth_first_party_redirect_patterns)
            and set(auth.oauth_first_party_clients).issubset(
                set(auth.oauth_allowed_clients)
            )
        )
    if feature == "kb_prefetch":
        # The obvious version: echo the knob. It is what this entry was first
        # written as, and it reports True on a process that composed no
        # knowledge service and therefore pushes nothing.
        return bool(settings.knowledge.kb_prefetch_enabled)
    if feature == "token_revocation_durable":
        # The obvious version: "standalone means durable". It reports True on a
        # standalone process whose store is the cache, and on one that composed
        # no store at all — which is not non-durable but unenforceable (#767).
        # Spelled as equality rather than `!= "cloud"` so an unconfigured
        # settings object reports False: the deployment mode is always SET to
        # something, so a negated test would be a constant True here.
        return str(getattr(settings, "deployment_mode", "")) == "standalone"
    if feature == "request_protection_hardened":
        # The obvious version, and the one this endpoint's neighbours were
        # written against until fm#985 item 15: "ENVIRONMENT is not
        # development, so the strict preset is installed". It reports True on a
        # process carrying no limiter at all, and it reported True while the
        # standalone quickstart — ENVIRONMENT unset, hence `development` — was
        # the one deployment where it was false.
        environment = getattr(settings.server, "environment", None)
        return str(getattr(environment, "value", environment)) != "development"
    if feature == "request_protection_fails_open":
        # The obvious version, and the one the key's own docstring warns
        # about: read ``settings.protection.fail_open``. That field is
        # PROTECTION_FAIL_OPEN — PII redaction — one letter-group away from
        # PROTECTION_RATE_LIMIT_FAIL_OPEN, on the same settings section, with
        # the opposite default. It reports a posture nobody configured, it
        # cannot see that the ``cloud`` profile ignores the rate-limit key
        # outright, and it reports something at all on a process carrying no
        # limiter.
        return bool(settings.protection.fail_open)
    if feature == "debug_endpoints":
        # The obvious version: echo the flag. It reports True for every
        # deployment with ENABLE_DEBUG_ENDPOINTS set — which is what the
        # operator typed, not whether the surface is present on the pod in front
        # of them — and False on a development process that mounts the router
        # with the flag unset, which is the shipped default.
        return bool(settings.server.enable_debug_endpoints)
    if feature == "llm_usage_metering":
        # The obvious version: "a database is configured, so spend is
        # persisted". It reports True on a process that installed no ledger, or
        # whose usage tables cannot be read. Spelled as a prefix test so an
        # unconfigured settings object (a MagicMock) reports False.
        return str(getattr(settings.database, "database_url", "")).startswith(
            ("sqlite", "postgresql")
        )
    if feature == "tls_root_set":
        # The obvious version: "the operator named a private CA, so clients
        # trust it". It reports True on a process started without a launcher
        # that applies the set, whose clients never read that file.
        return bool(os.environ.get("TLS_EXTRA_CA_FILE"))
    if feature == "llm_config_reload_applied":
        # The obvious version: "a cloud deployment serves what it stores". It
        # reports True on a replica whose reload refused the stored rows.
        return getattr(settings, "is_cloud", None) is True
    if feature == "llm_thinking_off_delivered":
        # The obvious version: "the configured anchor model is in the
        # adapter's measured table". It reports True on a process whose
        # registry built nothing, where nothing was checked.
        from faultmaven.infrastructure.llm.providers.anthropic import (
            AnthropicProvider,
        )

        model = getattr(settings.llm, "chat_model", None)
        return (
            isinstance(model, str)
            and AnthropicProvider._thinking_off_cell(model) is not None
        )
    if feature == "llm_adaptive_effort_measured":
        # The obvious version: "the anchor model has a measured effort". It
        # reports True on a process whose registry built nothing.
        from faultmaven.infrastructure.llm.providers.anthropic import (
            AnthropicProvider,
        )

        model = getattr(settings.llm, "chat_model", None)
        return (
            isinstance(model, str)
            and AnthropicProvider._adaptive_effort(model) is not None
        )
    raise AssertionError(f"no settings-only stand-in defined for {feature}")


# ============================================================
# features[*].enabled reports EFFECT, not configured intent (#1234)
# ============================================================


class TestLLMTracingReportsEffect:
    """``llm_tracing.enabled`` must mean "a span will be recorded" (#1234).

    Enablement is necessary and nowhere near sufficient. ``opik_sdk.configure``
    bails on an absent SDK, on ``OPIK_ENABLED=false``, on having no backend URL
    configured, and on any exception while configuring — and after any of those
    the ``@opik.track`` sites are live and record nothing.

    These arms drive the reported answer through the recorded outcome and the
    SDK's own switch, which is what the endpoint reads, rather than through the
    settings the first version of this fix re-derived from.
    """

    @pytest.mark.asyncio
    async def test_configured_but_sdk_absent_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        """The default standalone install with OPIK_ENABLED=true."""
        _set_tracing_runtime(monkeypatch, sdk=False, configured=False)

        assert (
            await _tracing_enabled(mock_admin_user, mock_settings, rate_limited_app)
            is False
        )

    @pytest.mark.asyncio
    async def test_sdk_present_but_initialisation_never_configured_a_backend(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        """The case the first fix shipped broken, and the reason this reads a
        recorded outcome instead of re-deriving one.

        With the SDK installed — the ``[cloud]`` extra, i.e. every Cloud
        deployment — ``OPIK_ENABLED=true`` and no ``OPIK_USE_LOCAL`` or
        ``OPIK_URL_OVERRIDE`` makes ``opik_sdk.configure`` log "Tracing will be
        disabled" and return. A predicate of ``opik_enabled and
        OPIK_AVAILABLE`` reports True here: #1234 verbatim, inside its own fix.
        """
        _set_tracing_runtime(monkeypatch, sdk=True, configured=False)

        assert (
            await _tracing_enabled(mock_admin_user, mock_settings, rate_limited_app)
            is False
        )

    @pytest.mark.asyncio
    async def test_configured_backend_reports_enabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        """The other direction, which this machine's environment cannot supply.

        ``opik`` is genuinely absent from this repo's venv, so every assertion
        above holds for a reason that has nothing to do with the fix — they
        would hold against a field hardcoded to False. This arm is what shows
        the answer is a conjunction rather than a constant.
        """
        _set_tracing_runtime(monkeypatch, sdk=True, configured=True)

        assert (
            await _tracing_enabled(mock_admin_user, mock_settings, rate_limited_app)
            is True
        )

    @pytest.mark.asyncio
    async def test_operator_kill_switch_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        """``OPIK_TRACK_DISABLE=true`` suppresses spans with a backend still
        configured — a documented way to stop tracing — so initialisation
        succeeds and nothing is recorded. Only the SDK's live switch sees it.
        """
        _set_tracing_runtime(monkeypatch, sdk=True, configured=True, active=False)

        assert (
            await _tracing_enabled(mock_admin_user, mock_settings, rate_limited_app)
            is False
        )

    @pytest.mark.asyncio
    async def test_config_hint_names_every_half_the_operator_can_be_missing(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        """``enabled: false`` after setting OPIK_ENABLED=true is a puzzle
        unless the hint names the other halves — the install AND the backend
        URL, which is the half the first fix did not even check.

        Keyed on tokens main's hint does not contain. "cloud" would not have
        been: main already said "Opik cloud key", so a hint assertion on that
        word passes against the value it is supposed to be replacing.
        """
        _set_tracing_runtime(monkeypatch, sdk=True, configured=False)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        hint = result.features["llm_tracing"].config_hint
        assert "faultmaven[cloud]" in hint
        assert "OPIK_URL_OVERRIDE" in hint


class TestWebSearchReportsEffect:
    """``web_search.enabled`` must track the tool THIS PROCESS composed.

    Reported from ``app.state.web_search_tool``, which the composition root
    publishes, so the answer covers every way the registry declined — the knob
    is off, no provider key resolved, or construction raised. Deriving it from
    settings instead answers "would a tool compose", which is a different
    question and wrong exactly when startup composition failed.
    """

    @pytest.mark.asyncio
    async def test_composed_tool_reports_enabled(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Cross-checked against a REAL ``WebSearchTool`` built the way the
        registry builds it, so the report cannot be right about a capability
        that is not there."""
        from faultmaven.modules.agent.tools.web_search import WebSearchTool

        mock_settings.knowledge.tavily_api_key = _secret("tvly-key")
        tool = WebSearchTool(settings=mock_settings)
        assert tool.is_available() is True
        rate_limited_app.state.web_search_tool = tool

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is True
        assert feature.has_api_key is True

    @pytest.mark.asyncio
    async def test_google_cse_only_deployment_reports_enabled(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Google CSE is a full provider in ``_auto_select_provider``, and the
        Tavily-only check reported *disabled* on a deployment where the model
        could demonstrably search."""
        from faultmaven.modules.agent.tools.web_search import (
            GoogleCSEProvider,
            WebSearchTool,
        )

        mock_settings.knowledge.tavily_api_key = None
        mock_settings.tools.web_search_api_key = _secret("google-key")
        mock_settings.tools.web_search_engine_id = "cse-id"
        mock_settings.tools.web_search_api_endpoint = "https://example.invalid"

        tool = WebSearchTool(settings=mock_settings)
        assert isinstance(tool._provider, GoogleCSEProvider)
        rate_limited_app.state.web_search_tool = tool

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is True
        assert feature.has_api_key is True

    @pytest.mark.asyncio
    async def test_no_tool_composed_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """The positive control. Without it every assertion above could be
        satisfied by a field wired to a constant ``True``."""
        rate_limited_app.state.web_search_tool = None

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is False
        assert feature.has_api_key is False

    @pytest.mark.asyncio
    async def test_keys_configured_but_composition_failed_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Keys present, no tool composed — the case a settings-derived answer
        gets wrong, and the reason this reads the running object.

        ``has_api_key`` stays True, which is the point of having both fields:
        together they say "your credential is fine, the capability is not
        there", which is what an operator needs to know.
        """
        mock_settings.knowledge.tavily_api_key = _secret("tvly-key")
        rate_limited_app.state.web_search_tool = None

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is False
        assert feature.has_api_key is True

    @pytest.mark.asyncio
    async def test_a_plain_string_key_counts_as_configured(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``_auto_select_provider`` falls back to ``str(key)``, so a key that
        is not a ``SecretStr`` composes a working provider.

        ``has_api_key`` demanding ``get_secret_value`` reported the credential
        missing for exactly that deployment — contradicting the ``enabled:
        true`` beside it.
        """
        from faultmaven.modules.agent.tools.web_search import WebSearchTool

        mock_settings.knowledge.tavily_api_key = "tvly-plain-string"
        tool = WebSearchTool(settings=mock_settings)
        assert tool.is_available() is True
        rate_limited_app.state.web_search_tool = tool

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is True
        assert feature.has_api_key is True

    @pytest.mark.asyncio
    async def test_a_google_key_without_an_engine_id_still_reports_the_key(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """``has_api_key`` answers "did you supply a credential", and a missing
        engine id is not a missing credential.

        Conjoining ``WEB_SEARCH_ENGINE_ID`` here reported the key absent on a
        deployment that had supplied one, and was asymmetric besides — Tavily
        was asked for a key and nothing more. Incompleteness belongs to
        ``enabled``, which stays False.
        """
        mock_settings.knowledge.tavily_api_key = None
        mock_settings.tools.web_search_api_key = _secret("google-key")
        mock_settings.tools.web_search_engine_id = None
        rate_limited_app.state.web_search_tool = None

        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert feature.enabled is False
        assert feature.has_api_key is True

    @pytest.mark.asyncio
    async def test_an_unreadable_settings_object_does_not_500_the_whole_report(
        self, mock_admin_user, rate_limited_app
    ):
        """One broken feature must not take the status endpoint down with it.

        Both halves of ``web_search`` are lenient, and symmetrically so. They
        used not to be: ``enabled`` swallowed everything while ``has_api_key``
        raised into the endpoint's handler, so the SAME broken input either
        reported False or 500-ed every other feature's status alongside it —
        on the endpoint an operator reaches for when something is already
        wrong. ``getattr(..., None)`` does not cover this: it swallows
        AttributeError and nothing else.
        """
        from faultmaven.api.routes.admin_config import (
            _web_search_api_key_configured,
            _web_search_is_effective,
        )

        class Exploding:
            def __getattr__(self, name):
                raise RuntimeError("settings exploded")

        class NoState:
            pass

        assert _web_search_is_effective(NoState()) is False
        assert _web_search_api_key_configured(Exploding()) is False

    @pytest.mark.asyncio
    async def test_config_hint_names_the_toggle_and_both_providers(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        feature = await _web_search_feature(
            mock_admin_user, mock_settings, rate_limited_app
        )
        assert "ENABLE_WEB_SEARCH" in feature.config_hint
        assert "TAVILY_API_KEY" in feature.config_hint
        assert "WEB_SEARCH_ENGINE_ID" in feature.config_hint


# ============================================================
# The self-service sign-up bounds (#1320, #1324)
# ============================================================
#
# Each field, where it lives on the settings tree, and a PAIR of distinct
# values to drive it through. A pair rather than one value because what can go
# wrong for a reported setting is not echoing an instruction back — it is being
# a constant, and only the pair falsifies that. The numbers are mutually
# distinct as well, so a field wired to its neighbour's source fails too.
PERSONAL_TENANT_LIMIT_SETTINGS = {
    "sso_jit_personal_tenant_enabled": ("auth", False, True),
    "sso_jit_personal_tenant_max_per_hour": ("auth", 20, 3),
    "tenant_daily_turn_cap": ("agent", 30, 5),
}


async def _limits(user, settings, app):
    with patch(SETTINGS_PATCH, return_value=settings):
        result = await get_env_config_status(
            request=_request_for(app), current_user=user
        )
    return result.personal_tenant_limits


class TestPersonalTenantLimitsAreReported:
    """The three knobs that bound self-service sign-up, reported as values.

    The ``first_party_consent_skip`` argument (#1234) applied to
    configuration. Each of the three is silent by construction: sign-up being
    closed looks like an IdP misconfiguration to the person refused, the
    hourly provisioning ceiling refuses the same way, and a personal tenant at
    its daily turn cap gets a usage-allowance message that names no setting.
    Nothing else reports them — not ``/health``, and not a startup log line,
    which has rolled out of ``kubectl logs`` long before anyone asks.

    They are reported OUTSIDE ``features`` deliberately, and the population
    rule at the end of this file is why: an entry there owes an ``enabled``
    that reports a runtime EFFECT, which "did you set this knob" is not, and
    two of the three are numbers ``FeatureStatus`` has nowhere to put. They
    belong with ``auth_mode`` and ``pii_redaction_enabled``, whose claim is
    the same one.
    """

    @pytest.mark.asyncio
    async def test_the_defaults_an_operator_who_set_nothing_is_running(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Sign-up closed, 20 tenants an hour, 30 turns a day."""
        limits = await _limits(mock_admin_user, mock_settings, rate_limited_app)

        assert limits.sso_jit_personal_tenant_enabled is False
        assert limits.sso_jit_personal_tenant_max_per_hour == 20
        assert limits.tenant_daily_turn_cap == 30

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", sorted(PERSONAL_TENANT_LIMIT_SETTINGS))
    async def test_flipping_the_setting_changes_what_is_reported(
        self, mock_admin_user, mock_settings, rate_limited_app, field
    ):
        """Both verdicts on one member, in one test.

        Split into a "reports A" test and a "reports B" test, either half would
        pass alone against a field hardcoded to that half's value. Asserting
        the pair together is what makes this a claim about the report tracking
        the setting.
        """
        section, first, second = PERSONAL_TENANT_LIMIT_SETTINGS[field]
        assert first != second

        setattr(getattr(mock_settings, section), field, first)
        before = await _limits(mock_admin_user, mock_settings, rate_limited_app)

        setattr(getattr(mock_settings, section), field, second)
        after = await _limits(mock_admin_user, mock_settings, rate_limited_app)

        assert getattr(before, field) == first
        assert getattr(after, field) == second

    @pytest.mark.asyncio
    async def test_no_two_fields_read_the_same_setting(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Three sources, driven apart in ONE call.

        The per-field test above moves one knob at a time, which a report that
        read ``tenant_daily_turn_cap`` for both numbers would still pass — each
        assertion would be made against the value just written. Setting all
        three to distinct non-default values at once is what separates them.
        """
        mock_settings.auth.sso_jit_personal_tenant_enabled = True
        mock_settings.auth.sso_jit_personal_tenant_max_per_hour = 3
        mock_settings.agent.tenant_daily_turn_cap = 5

        limits = await _limits(mock_admin_user, mock_settings, rate_limited_app)

        assert limits.sso_jit_personal_tenant_enabled is True
        assert limits.sso_jit_personal_tenant_max_per_hour == 3
        assert limits.tenant_daily_turn_cap == 5

    @pytest.mark.asyncio
    async def test_the_report_agrees_with_the_readers_that_enforce_the_limits(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Cross-check against the three functions the product actually obeys.

        ``sso_login_service`` decides whether an org-less identity provisions
        and how many may provision per hour; ``tenant_turn_cap`` decides the
        default daily allowance. All three read through ``get_settings()`` at
        the point of use, so under one patched settings object they and this
        endpoint must agree — otherwise the status page is describing a
        configuration the enforcement paths are not using, which is the whole
        failure this reporting exists to prevent.
        """
        from faultmaven.infrastructure.protection.tenant_turn_cap import _default_limit
        from faultmaven.modules.auth.domain.services.sso_login_service import (
            _jit_personal_tenant_enabled,
            _personal_tenant_hourly_ceiling,
        )

        mock_settings.auth.sso_jit_personal_tenant_enabled = True
        mock_settings.auth.sso_jit_personal_tenant_max_per_hour = 3
        mock_settings.agent.tenant_daily_turn_cap = 5

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )
            limits = result.personal_tenant_limits

            assert (
                limits.sso_jit_personal_tenant_enabled is _jit_personal_tenant_enabled()
            )
            assert (
                limits.sso_jit_personal_tenant_max_per_hour
                == _personal_tenant_hourly_ceiling()
            )
            assert limits.tenant_daily_turn_cap == _default_limit()

    @pytest.mark.asyncio
    async def test_the_report_binds_to_the_env_names_an_operator_sets(
        self, monkeypatch, mock_admin_user, mock_settings, rate_limited_app
    ):
        """Against the REAL settings sections, driven by the REAL env names.

        Every test above drives a ``MagicMock``, which answers any attribute
        name — including a misspelled one, and including one that no longer
        exists. Here the two sections the block reads are the shipped classes,
        built from the three environment variables an operator actually types,
        so a rename of a field or of a ``validation_alias`` lands here rather
        than silently reporting a default nobody set — and so does the endpoint
        reading an attribute that is not there, which now raises instead of
        being answered by a mock.

        Constructed DIRECTLY rather than through ``get_settings()``, and that is
        not a shortcut. ``get_settings()`` caches a process-wide singleton, so
        driving it from here means resetting that singleton — and a reset is not
        local: every later ``get_settings()`` in the process rebuilds from the
        environment as it stands THEN. Three integration modules assign
        ``os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"`` outright
        rather than through ``monkeypatch``, and they run before this file in a
        whole-suite run, so that rebuild repoints the application at an empty
        in-memory database and the composition-root tests fail on "no such table:
        enterprises" — an endpoint report test breaking application bootstrap two
        files later. ``AuthSettings`` and ``AgentSettings`` declare no
        ``env_file``, so constructing them reads ``os.environ`` and nothing else,
        and mutates nothing.
        """
        from faultmaven.config.settings import AgentSettings, AuthSettings

        monkeypatch.setenv("SSO_JIT_PERSONAL_TENANT_ENABLED", "true")
        monkeypatch.setenv("SSO_JIT_PERSONAL_TENANT_MAX_PER_HOUR", "7")
        monkeypatch.setenv("TENANT_DAILY_TURN_CAP", "11")
        mock_settings.auth = AuthSettings()
        mock_settings.agent = AgentSettings()

        limits = await _limits(mock_admin_user, mock_settings, rate_limited_app)

        assert limits.sso_jit_personal_tenant_enabled is True
        assert limits.sso_jit_personal_tenant_max_per_hour == 7
        assert limits.tenant_daily_turn_cap == 11

    def test_the_block_cannot_become_optional(self):
        """A required field, asserted, for the reason the endpoint refuses to
        wrap the block in a try/except: a field that is simply absent from a
        response reads as "nothing to report", and an operator cannot tell that
        from "there was nothing to report". Giving it a default — the natural
        way to make a response model tolerant — would reintroduce exactly that.
        """
        from faultmaven.api.models import EnvConfigStatusResponse

        assert EnvConfigStatusResponse.model_fields[
            "personal_tenant_limits"
        ].is_required()


# ============================================================
# The population rule (#1234)
# ============================================================
#
# Each scenario is called twice. With ``reality=False`` it sets every knob an
# operator can reach for its feature and withholds the RUNTIME CAPABILITY; with
# ``reality=True`` it supplies the capability as well.
#
# The withheld thing must be a genuine runtime fact, not another setting. The
# first version of this sweep withheld a setting for two of the four members,
# and there it degenerated into "a conjunction of settings is a conjunction" —
# a pure-settings implementation passed the sweep unharmed. What each member
# withholds now:
#
#   llm_tracing                  the recorded outcome of opik_sdk.configure
#   web_search                   the composed tool on app.state
#   first_party_consent_skip     the mounted OAuth authorize route
#
# ONE registry, and the sweep parametrises off it, so a scenario cannot be
# added and left unexercised.
#
# A scenario whose ``reality=True`` arm opens something the test must close
# (an engine, a scratch directory) returns the coroutine function that closes
# it, and
# ``test_capability_present_reports_enabled`` awaits it after the read, on the
# test's own loop. Every other scenario returns None.


def _scenario_llm_tracing(settings, app, monkeypatch, reality):
    settings.observability.opik_enabled = True
    settings.observability.opik_api_key = _secret("opik-key")
    settings.observability.opik_use_local = True
    _set_tracing_runtime(monkeypatch, sdk=True, configured=reality)


def _scenario_web_search(settings, app, monkeypatch, reality):
    from faultmaven.modules.agent.tools.web_search import WebSearchTool

    settings.knowledge.enable_web_search = True
    settings.knowledge.tavily_api_key = _secret("tvly-key")
    app.state.web_search_tool = WebSearchTool(settings=settings) if reality else None


def _scenario_first_party_consent_skip(settings, app, monkeypatch, reality):
    _pin_first_party(settings)
    if reality:
        _mount_oauth_router(app)


def _scenario_kb_prefetch(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the composed knowledge service.

    ``KB_PREFETCH_ENABLED`` is set in BOTH arms — that is the point. A process
    whose container returned no knowledge service (#899: ``None``, not a
    fabricating stub) pushes no runbooks however the flag reads, and the
    engine's own guard is ``if not self.knowledge_service: return``. So a
    settings-only implementation reports True on a deployment with no knowledge
    base at all, which is the opposite of what is happening.
    """
    settings.knowledge.kb_prefetch_enabled = True
    app.state.knowledge_service = MagicMock() if reality else None


def _scenario_token_revocation_durable(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the store the container composed.

    ``DEPLOYMENT_MODE`` is standalone in BOTH arms — that is the point. What
    decides whether a revocation survives a restart is which class
    ``create_token_revocation_store`` actually built and put on ``app.state``,
    and an operator cannot read that off their config: #828's review found two
    ways the resolution used to move underneath them (a Redis ping failure and
    ``SKIP_SERVICE_CHECKS``). A settings-only implementation reports True on a
    process whose store is the cache — or on one that composed no store at all,
    where revocation is not merely non-durable but unenforceable (#767).
    """
    import shutil
    import tempfile
    from pathlib import Path

    import fakeredis.aioredis as fakeredis_aio

    from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
        RedisTokenRevocationStore,
    )

    settings.deployment_mode = "standalone"
    if reality:
        # A store over a REAL schema. A bare ``SqlTokenRevocationStore()`` binds
        # the process-global ``get_db_session``, so under this file's mocked
        # settings the engine is built from a MagicMock URL and the field's live
        # probe correctly reports the store unreadable — which failed this
        # scenario's own "capability present" arm (#828 delta review). The field
        # now asserts readability, so the fixture has to supply it.
        scratch = Path(tempfile.mkdtemp(prefix="fm-scenario-"))
        store, engine = _store_over_a_real_schema(scratch, with_table=True)
        app.state.token_revocation_store = store

        async def close() -> None:
            # The read opens a pooled aiosqlite connection. Undisposed, it is
            # collected unclosed after this test's loop has closed, and its
            # worker thread then reports to a closed loop.
            await engine.dispose()
            shutil.rmtree(scratch, ignore_errors=True)

        return close
    else:
        app.state.token_revocation_store = RedisTokenRevocationStore(
            fakeredis_aio.FakeRedis(decode_responses=True),
            key_prefix="revoked:token:",
        )


def _scenario_debug_endpoints(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is whether this process SERVES the router.

    ``ENABLE_DEBUG_ENDPOINTS`` is set in BOTH arms — that is the point, and it
    is the whole reason #1493 asked for this field. The flag is a policy; what
    the process serves is the fact. The two come apart in ways an operator
    cannot read off their configuration: the router also mounts with the flag
    unset when ``ENVIRONMENT=development``, and it does not mount on a process
    whose composition never built it.

    A settings-only implementation reports True for every deployment with the
    flag set, which tells an auditor the one thing they already knew — they
    typed it — instead of whether the surface is present on the pod in front of
    them.

    The ON arm adds a real ``/debug`` route to the app under test, because the
    reader walks the route table; the OFF arm leaves the app without one. Both
    arms keep the flag set, so nothing here can be satisfied by reading it.
    """
    settings.server.enable_debug_endpoints = True
    if reality:

        @app.get("/debug/config")
        async def _debug_config_probe():  # pragma: no cover
            return {}


def _scenario_request_protection_hardened(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the limiter this process installed.

    ``ENVIRONMENT=production`` is set in BOTH arms — that is the point, and it
    is the whole of fm#985 item 15. The environment name is what this posture
    used to be *decided* by, and it was never the posture: what can switch rate
    limiting off is the ``ProtectionSettings`` the middleware was installed
    with (header presence alone), and whether a limiter was installed at all.
    The composition root's development carve-out boots with none.

    A settings-only implementation — "ENVIRONMENT is not development, so we are
    hardened" — reports True on a process serving no limiter whatsoever, which
    is not hardened but unprotected.
    """
    from faultmaven.api.middleware import RateLimitMiddleware

    settings.server.environment = MagicMock(value="production")
    if not reality:
        app.user_middleware = [
            entry
            for entry in app.user_middleware
            if entry.cls is not RateLimitMiddleware
        ]


def _scenario_request_protection_fails_open(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the degrade policy the limiter HOLDS.

    fm#1566 moved that policy from ``ENVIRONMENT`` onto the protection profile,
    and the profile is resolved from two inputs an operator cannot combine by
    eye (``PROTECTION_PROFILE`` and ``DEPLOYMENT_MODE``) — after which the
    ``cloud`` profile ignores ``PROTECTION_RATE_LIMIT_FAIL_OPEN`` entirely. So
    no configuration read answers "what will this limiter do when Redis goes
    away"; only the ``ProtectionSettings`` the middleware was installed with
    does.

    ``settings.protection.fail_open`` is set in BOTH arms, because it is the
    near-miss a settings-only implementation would reach for and the point is
    that it stays wrong in the arm where it happens to agree.

    Both arms reinstall through the real path with the key cleared, so the
    result is a function of the profile rather than of the box's own ``.env``.
    """
    from faultmaven.api.middleware import DeduplicationMiddleware, RateLimitMiddleware
    from faultmaven.api.protection import setup_protection_middleware

    settings.protection.fail_open = True
    monkeypatch.delenv("PROTECTION_PROFILE", raising=False)
    monkeypatch.delenv("PROTECTION_RATE_LIMIT_FAIL_OPEN", raising=False)

    app.user_middleware = [
        entry
        for entry in app.user_middleware
        if entry.cls not in (RateLimitMiddleware, DeduplicationMiddleware)
    ]
    # reality=True is the self-hosted deployment (hardened: recovers onto the
    # per-replica FakeRedis stand-in); reality=False is the cloud fleet, which
    # pins fail-closed and refuses.
    setup_protection_middleware(
        app,
        environment=Environment.PRODUCTION,
        is_cloud_deployment=not reality,
    )


def _usage_store_over_a_real_schema(monkeypatch, *, with_tables: bool):
    """Point ``get_db_session`` at a scratch SQLite file, with or without the
    usage tables; return the coroutine that disposes it."""
    import shutil
    import tempfile
    from contextlib import asynccontextmanager
    from pathlib import Path

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from faultmaven.infrastructure.persistence import database
    from faultmaven.infrastructure.persistence.models import Base

    scratch = Path(tempfile.mkdtemp(prefix="fm-usage-scenario-"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{scratch / 'usage.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    created = {"done": not with_tables}

    @asynccontextmanager
    async def factory():
        if not created["done"]:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            created["done"] = True
        async with sessions() as session:
            yield session

    monkeypatch.setattr(database, "get_db_session", factory)

    async def close() -> None:
        await engine.dispose()
        shutil.rmtree(scratch, ignore_errors=True)

    return close


def _scenario_llm_usage_metering(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the ledger the composition root installed.

    A database is configured in BOTH arms, which is what a settings-only
    implementation would read ("a database exists, so spend is persisted"). What
    decides it is whether the database ledger was installed and its tables can
    be read now (#1764).
    """
    from faultmaven.infrastructure.llm import usage_ledger

    settings.database.database_url = "sqlite+aiosqlite:///./data/faultmaven.db"
    if reality:
        monkeypatch.setattr(
            usage_ledger, "_installed_ledger", usage_ledger.SqlUsageLedger()
        )
        return _usage_store_over_a_real_schema(monkeypatch, with_tables=True)
    monkeypatch.setattr(usage_ledger, "_installed_ledger", None)


def _scenario_tls_root_set(settings, app, monkeypatch, reality):
    """The runtime fact withheld here is the set the launcher exported (#2692).

    ``TLS_EXTRA_CA_FILE`` is set in BOTH arms, which is what a
    configuration-only implementation would read. What decides it is whether
    ``apply_root_set`` named the set in this process's environment. Only the
    ON arm writes files, in a directory its release removes.
    """
    import shutil
    import tempfile

    from faultmaven.config.tls_root_set import apply_root_set

    monkeypatch.setenv("FAULTMAVEN_SKIP_DOTENV", "1")
    if not reality:
        monkeypatch.setenv("TLS_EXTRA_CA_FILE", "/nonexistent/fm-tls/extra-ca.pem")
        return None
    scratch = Path(tempfile.mkdtemp(prefix="fm-tls-scenario-"))
    (scratch / "extra-ca.pem").write_bytes(_ca_pem())
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("TLS_EXTRA_CA_FILE", str(scratch / "extra-ca.pem"))
    apply_root_set()

    async def release() -> None:
        shutil.rmtree(scratch, ignore_errors=True)

    return release


def _scenario_llm_thinking_off_delivered(settings, app, monkeypatch, reality):
    """The anchor on claude-sonnet-5-5, which has a measured thinking-off
    control (#3238). The runtime fact withheld: the provider registry the
    composition root built, without which nothing can be checked."""
    from types import SimpleNamespace

    from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
    from faultmaven.infrastructure.llm.providers.base import ProviderConfig

    settings.llm.chat_provider = MagicMock(value="anthropic")
    settings.llm.chat_model = "claude-sonnet-5-5"
    registry = MagicMock()
    registry.get_provider_status.return_value = {"anthropic": {}}
    registry.get_provider.return_value = AnthropicProvider(
        ProviderConfig(name="anthropic", api_key="test-key", models=["m"])
    )
    monkeypatch.setattr(
        app.state,
        "di_container",
        (
            SimpleNamespace(llm_provider=SimpleNamespace(registry=registry))
            if reality
            else None
        ),
        raising=False,
    )


def _scenario_llm_adaptive_effort_measured(settings, app, monkeypatch, reality):
    """The anchor on claude-sonnet-5-5 under adaptive thinking, which has a
    measured effort (#3243). The runtime fact withheld: the provider registry
    the composition root built, without which nothing can be checked."""
    from types import SimpleNamespace

    from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
    from faultmaven.infrastructure.llm.providers.base import ProviderConfig

    settings.llm.chat_provider = MagicMock(value="anthropic")
    settings.llm.chat_model = "claude-sonnet-5-5"
    registry = MagicMock()
    registry.get_provider_status.return_value = {"anthropic": {}}
    registry.get_provider.return_value = AnthropicProvider(
        ProviderConfig(
            name="anthropic",
            api_key="test-key",
            models=["m"],
            thinking_mode="adaptive",
        )
    )
    monkeypatch.setattr(
        app.state,
        "di_container",
        (
            SimpleNamespace(llm_provider=SimpleNamespace(registry=registry))
            if reality
            else None
        ),
        raising=False,
    )


def _scenario_llm_config_reload_applied(settings, app, monkeypatch, reality):
    """Whether this replica's last reload installed the stored configuration
    (#3436, R11). The runtime fact withheld: a reload it refused."""
    from datetime import datetime, timezone

    from faultmaven.config import llm_config_overrides as cfg

    settings.is_cloud = True
    refused = cfg.RefusedReload("The stored x is invalid", datetime.now(timezone.utc))
    monkeypatch.setattr(cfg, "_reload_refusal", None if reality else refused)


FEATURE_SCENARIOS = {
    "debug_endpoints": _scenario_debug_endpoints,
    "kb_prefetch": _scenario_kb_prefetch,
    "web_search": _scenario_web_search,
    "llm_tracing": _scenario_llm_tracing,
    "first_party_consent_skip": _scenario_first_party_consent_skip,
    "token_revocation_durable": _scenario_token_revocation_durable,
    "request_protection_hardened": _scenario_request_protection_hardened,
    "request_protection_fails_open": _scenario_request_protection_fails_open,
    "llm_usage_metering": _scenario_llm_usage_metering,
    "tls_root_set": _scenario_tls_root_set,
    "llm_thinking_off_delivered": _scenario_llm_thinking_off_delivered,
    "llm_adaptive_effort_measured": _scenario_llm_adaptive_effort_measured,
    "llm_config_reload_applied": _scenario_llm_config_reload_applied,
}


def _scenario_llm_retry_ladder_fits(settings, app, monkeypatch, reality):
    """The two states of a claim whose SUBJECT is the configuration.

    Nothing runtime is withheld here, because there is nothing to withhold:
    the field reports whether the LLM request timeout and the turn timeout fit
    each other, and reading those settings IS reading the reality it claims.
    What it owes instead is a pair — the shipped defaults (3x30 + 14s inside
    120s) and the live cluster's per-provider overrides (3x120 + 14s against
    240s) — so the field is shown to track them rather than being a constant.

    The env var is cleared because ``resolve_request_timeout`` honours it over
    the settings field exactly as the router does, and this box's own ``.env``
    sets it to a breaching 90.
    """
    monkeypatch.delenv("LLM_REQUEST_TIMEOUT", raising=False)
    settings.llm.request_timeout = 30
    _strict_chat_provider(settings, {"anthropic": 30 if reality else 120})
    settings.agent.timeout_for_provider.return_value = 120 if reality else 240


def _scenario_llm_models_listed(settings, app, monkeypatch, reality):
    """The configured models against the model spec file's lists (#3435).
    Coherent: the shipped gemini defaults, every one listed. Incoherent: the
    anchor runs a model gemini's closed catalogue does not list."""
    from faultmaven.config.settings import LLM_ROLES, LLMSettings

    for role in LLM_ROLES:
        monkeypatch.delenv(f"{role.upper()}_PROVIDER", raising=False)
        monkeypatch.delenv(f"{role.upper()}_MODEL", raising=False)
    monkeypatch.setenv("CHAT_PROVIDER", "gemini")
    llm = LLMSettings()
    if not reality:
        object.__setattr__(llm, "chat_model", "gemini-0-unlisted")
    settings.llm = llm


# Members whose subject IS the configuration (see
# ``TestEveryFeatureReportsEffectNotIntent``, category 2). They cannot register
# in FEATURE_SCENARIOS: that registry's premise is that a settings-only
# implementation FAILS its OFF arm, and a settings-only implementation is
# precisely what these members correctly are.
CONFIGURATION_DERIVED_SCENARIOS = {
    "llm_retry_ladder_fits_turn_budget": _scenario_llm_retry_ladder_fits,
    "llm_models_listed": _scenario_llm_models_listed,
}


class TestEveryFeatureReportsEffectNotIntent:
    """The population rule, swept over the whole ``features`` dict.

    #1234 was raised against ``llm_tracing``, but the contract it broke
    (``FeatureStatus.enabled`` — "Feature is active and usable") is one
    sentence covering every entry, and two of the four were breaking it. The
    per-feature tests above pin each case; this pins the RULE, so a fifth
    feature added as ``enabled=<some setting>`` fails here rather than shipping
    and being found the way this one was.

    The rule, falsifiable for any feature: **there is a state in which the
    feature's configuration is fully set and it still reports False, because
    the runtime capability behind it is absent.** A field wired to settings
    cannot satisfy it — but only if the withheld thing really is a runtime
    fact, which is the property the scenarios above are built to guarantee and
    which ``test_a_pure_settings_implementation_fails_this_sweep`` measures
    rather than assumes.

    That is one of TWO ways a member can satisfy the contract, and a member
    must satisfy one of them EXPLICITLY rather than by default:

    1. **Runtime-verified** — every member registered here today. The scenario
       withholds a genuine runtime fact and the field goes False.

    2. **Derived from configuration** — a member whose SUBJECT is the
       configuration: it reports a relation *between* settings that an
       operator cannot read off their own config. "Do these two knobs fit each
       other" is such a claim; "did you set this knob" is not. Reading
       settings IS reading reality for it, so there is nothing to withhold and
       no scenario here can express it. Such a member registers separately and
       owes a DIFFERENT proof — one configuration where it reports True and
       one where it reports False — because what can go wrong for it is not
       echoing an instruction back but being a constant.

    The distinction is about what the field CLAIMS, not where its bytes come
    from. A field computed from settings is the anti-pattern only when the
    claim it makes is one the operator already knows because they typed it.

    What no member may do is neither — drop out of the sweep in silence.
    ``test_every_reported_feature_is_classified_here`` forces the choice, and
    is deliberately strict: relaxing it to tolerate unregistered entries would
    turn this population rule into an opt-in list and hand back the property
    the sweep exists to establish.
    """

    @pytest.mark.asyncio
    async def test_every_reported_feature_is_classified_here(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        """The anti-vacuity guard, and the reason the sweep cannot rot.

        Equality in BOTH directions. A feature added to the endpoint without a
        scenario fails here — otherwise the sweep silently would not cover it,
        which is how a population test becomes a test of three things out of
        five. A scenario naming a feature the endpoint no longer emits fails
        too, so the sweep cannot keep passing over a shrunken dict.

        The count floor is the third leg: equality against an empty registry
        would still be equality.
        """
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        reported = set(result.features)
        classified = set(FEATURE_SCENARIOS) | set(CONFIGURATION_DERIVED_SCENARIOS)
        assert reported == classified, (
            "every entry in the features dict must be classified by this "
            "sweep.\n"
            f"  unclassified (endpoint has it, sweep does not): "
            f"{sorted(reported - classified)}\n"
            f"  stale (sweep has it, endpoint does not):        "
            f"{sorted(classified - reported)}\n"
            "A runtime-verified feature registers in FEATURE_SCENARIOS by "
            "adding a scenario that withholds its capability. A feature whose "
            "subject IS the configuration registers in "
            "CONFIGURATION_DERIVED_SCENARIOS and still owes a True-and-False "
            "pair - see this class's docstring."
        )
        assert len(result.features) >= 5
        # The two categories are disjoint by construction: a member that could
        # satisfy both would mean its "reality" was a setting after all, which
        # is the substitution this whole class exists to catch.
        assert not set(FEATURE_SCENARIOS) & set(CONFIGURATION_DERIVED_SCENARIOS)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feature", sorted(CONFIGURATION_DERIVED_SCENARIOS))
    async def test_a_configuration_derived_feature_reports_both_verdicts(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch, feature
    ):
        """Category 2's proof: the pair, on ONE member, in ONE test.

        Splitting it into a True test and a False test would let either half
        pass alone against a constant. What can go wrong for a
        configuration-derived field is not echoing an instruction back — it is
        never changing its mind, and only the pair falsifies that.
        """
        scenario = CONFIGURATION_DERIVED_SCENARIOS[feature]

        scenario(mock_settings, rate_limited_app, monkeypatch, True)
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            coherent = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        scenario(mock_settings, rate_limited_app, monkeypatch, False)
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            incoherent = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert coherent.features[feature].enabled is True
        assert incoherent.features[feature].enabled is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feature", sorted(FEATURE_SCENARIOS))
    async def test_configured_but_capability_absent_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch, feature
    ):
        """The load-bearing arm: configuration set, runtime capability absent."""
        FEATURE_SCENARIOS[feature](mock_settings, rate_limited_app, monkeypatch, False)

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        assert result.features[feature].enabled is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feature", sorted(FEATURE_SCENARIOS))
    async def test_capability_present_reports_enabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch, feature
    ):
        """The other arm, without which "report False" satisfies everything."""
        release = FEATURE_SCENARIOS[feature](
            mock_settings, rate_limited_app, monkeypatch, True
        )
        try:
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
        finally:
            if release is not None:
                await release()

        assert result.features[feature].enabled is True

    @pytest.mark.parametrize("feature", sorted(FEATURE_SCENARIOS))
    def test_the_settings_only_stand_in_is_not_a_constant(self, mock_settings, feature):
        """The meta-test's own premise.

        ``test_a_pure_settings_implementation_fails_this_sweep`` asserts the
        stand-in reports True; a stand-in hardcoded to True would satisfy it
        while proving nothing — the same vacuity the sweep itself was guilty
        of. So each stand-in is shown to report False on settings that
        configure nothing.
        """
        assert _pure_settings_answer(feature, mock_settings) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feature", sorted(FEATURE_SCENARIOS))
    async def test_a_pure_settings_implementation_fails_this_sweep(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch, feature
    ):
        """The sweep's own premise, measured per member instead of asserted.

        A population test is only as strong as the weakest thing its scenarios
        withhold, and that weakness is invisible to whoever wrote them: if a
        member's "reality" is really just another setting, its OFF arm passes
        against a pure-settings field and the sweep quietly stops discriminating
        for that member. The first version of this sweep had exactly that hole
        in two of four members and reported 9 passed.

        So each scenario's OFF arm is re-run against a stand-in that answers
        every feature from configuration alone — the shape the rule forbids. It
        must come out True, i.e. the arm really would have caught it.
        """
        FEATURE_SCENARIOS[feature](mock_settings, rate_limited_app, monkeypatch, False)

        assert _pure_settings_answer(feature, mock_settings) is True, (
            f"{feature}'s OFF arm leaves a settings-only implementation "
            f"reporting False, so that arm cannot discriminate and the sweep "
            f"does not cover this member."
        )


# ============================================================
# features.llm_usage_metering (#1764)
# ============================================================


class TestLlmUsageMeteringNamesWhatFailed:
    """The two OFF states the sweep does not name: a ledger that is not the
    database one, and a database ledger whose tables cannot be read."""

    @pytest.mark.asyncio
    async def test_an_in_memory_ledger_reports_disabled(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        from faultmaven.infrastructure.llm import usage_ledger

        monkeypatch.setattr(
            usage_ledger, "_installed_ledger", usage_ledger.InMemoryUsageLedger()
        )
        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        status = result.features["llm_usage_metering"]
        assert status.enabled is False
        assert "InMemoryUsageLedger" in status.description

    @pytest.mark.asyncio
    async def test_unreadable_tables_report_disabled_without_failing_the_status(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        from faultmaven.infrastructure.llm import usage_ledger

        monkeypatch.setattr(
            usage_ledger, "_installed_ledger", usage_ledger.SqlUsageLedger()
        )
        close = _usage_store_over_a_real_schema(monkeypatch, with_tables=False)
        try:
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
        finally:
            await close()

        status = result.features["llm_usage_metering"]
        assert status.enabled is False
        assert "cannot be read (OperationalError)" in status.description
        assert "no such table" not in status.description


# ============================================================
# selected_model_priced (#1359)
# ============================================================


@pytest.mark.unit
class TestSelectedModelPricedPassthrough:
    """The route surfaces the registry's priced flag verbatim.

    The flag itself is DERIVED in ProviderRegistry.get_provider_status, beside
    the model resolution — see
    tests/infrastructure/test_llm_registry_comprehensive.py::
    TestSelectedModelPriced for the real logic. Asserting the derivation here
    would prove nothing: this suite mocks get_provider_status, so a test of the
    value would only read back what it just wrote. What IS this route's job,
    and is testable here, is passing the flag through unaltered — including
    None, which must not be normalised into False.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, False, None])
    async def test_flag_reaches_the_response_unaltered(
        self, mock_admin_user, mock_llm_provider, mock_settings, flag
    ):
        mock_llm_provider.registry.get_provider_status.return_value = {
            "anthropic": {
                "available": True,
                "models": ["some-model"],
                "selected_model": "some-model",
                "available_models": ["some-model"],
                "selected_model_priced": flag,
                "confidence_score": 0.85,
                "in_fallback_chain": True,
            }
        }

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert result.providers["anthropic"].selected_model_priced is flag

    @pytest.mark.asyncio
    async def test_uninitialized_provider_reports_none(
        self, mock_admin_user, mock_llm_provider, mock_settings
    ):
        """A provider with no runtime status has no model, so nothing to say."""
        mock_llm_provider.registry.get_provider_status.return_value = {}

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_llm_config(
                current_user=mock_admin_user, llm_provider=mock_llm_provider
            )

        assert result.providers
        assert all(
            detail.selected_model_priced is None for detail in result.providers.values()
        )


# ============================================================
# database_timeouts: the bounds in force on a silent database (#2280)
# ============================================================


class TestDatabaseTimeoutsAreTheOnesInForce:
    """Read from the engine ``get_engine`` built and the revocation store on
    ``app.state``, never from settings: the settings mock here holds none of
    the timeout keys, so an answer read from it could not validate."""

    @pytest.fixture
    async def fresh_engine(self, monkeypatch):
        from faultmaven.infrastructure.persistence import database

        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_engine_bounds", None)
        monkeypatch.setattr(database, "_session_factory", None)
        yield database
        if database._engine is not None:
            await database._engine.dispose()

    @pytest.mark.asyncio
    async def test_a_sqlite_engine_with_no_store_reports_no_bound(
        self, mock_admin_user, mock_settings, rate_limited_app, fresh_engine
    ):
        fresh_engine.get_engine("sqlite+aiosqlite:///:memory:")
        rate_limited_app.state.token_revocation_store = None

        with patch(SETTINGS_PATCH, return_value=mock_settings):
            result = await get_env_config_status(
                request=_request_for(rate_limited_app), current_user=mock_admin_user
            )

        timeouts = result.database_timeouts
        assert timeouts.command_timeout_seconds is None
        assert timeouts.connect_timeout_seconds is None
        assert timeouts.statement_timeout_seconds is None
        assert timeouts.client_connection_check_interval_seconds is None
        assert timeouts.revocation_read_timeout_seconds is None

    @pytest.mark.asyncio
    async def test_a_postgresql_engine_and_the_database_store_report_their_bounds(
        self,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        fresh_engine,
        monkeypatch,
        tmp_path,
    ):
        pytest.importorskip("asyncpg")
        from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
            SqlTokenRevocationStore,
        )
        from tests.utils import reset_settings_singleton

        for key, value in {
            "DATABASE_COMMAND_TIMEOUT_SECONDS": "12",
            "DATABASE_CONNECT_TIMEOUT_SECONDS": "4",
            "DATABASE_STATEMENT_TIMEOUT_MARGIN_SECONDS": "1.5",
            "DATABASE_CLIENT_CONNECTION_CHECK_INTERVAL_SECONDS": "2",
        }.items():
            monkeypatch.setenv(key, value)
        reset_settings_singleton()
        try:
            # Built from the real settings, before the endpoint's mock applies;
            # lazy, so it never connects.
            fresh_engine.get_engine("postgresql+asyncpg://fm@127.0.0.1:5432/fm")
        finally:
            for key in (
                "DATABASE_COMMAND_TIMEOUT_SECONDS",
                "DATABASE_CONNECT_TIMEOUT_SECONDS",
                "DATABASE_STATEMENT_TIMEOUT_MARGIN_SECONDS",
                "DATABASE_CLIENT_CONNECTION_CHECK_INTERVAL_SECONDS",
            ):
                monkeypatch.delenv(key)
            reset_settings_singleton()
        store, store_engine = _store_over_a_real_schema(tmp_path, with_table=True)
        rate_limited_app.state.token_revocation_store = SqlTokenRevocationStore(
            session_factory=store._session_factory, read_timeout_seconds=7.0
        )
        try:
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
        finally:
            await store_engine.dispose()

        timeouts = result.database_timeouts
        assert timeouts.command_timeout_seconds == 12.0
        assert timeouts.connect_timeout_seconds == 4.0
        assert timeouts.statement_timeout_seconds == 10.5
        assert timeouts.client_connection_check_interval_seconds == 2.0
        assert timeouts.revocation_read_timeout_seconds == 7.0


# ============================================================
# knowledge_indexing: the KB indexing window and slot (#2055)
# ============================================================


class TestKnowledgeIndexingIsReported:
    """The window from settings; the queue, the running encode's age and the
    host lock from this process's slot: a slot held past an encode's time
    bound, and a slot behind another process's lock shows no age, and this
    is where an operator sees both."""

    @pytest.mark.asyncio
    async def test_the_window_the_queue_and_the_running_encodes_age(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        from faultmaven.infrastructure import index_slot

        clock = MagicMock(return_value=100.0)
        monkeypatch.setattr(index_slot, "_clock", clock)
        admission = index_slot.IndexAdmission()
        monkeypatch.setattr(index_slot, "index_admission", admission)
        mock_settings.knowledge.index_request_window_seconds = 600

        async def _status():
            with patch(SETTINGS_PATCH, return_value=mock_settings):
                result = await get_env_config_status(
                    request=_request_for(rate_limited_app),
                    current_user=mock_admin_user,
                )
            return result.knowledge_indexing

        idle = await _status()
        # Both slots' tickets are the one order's (#2920): an evidence encode
        # running, a KB one queued.
        running = index_slot.evidence_slot.admit_forced(["a"], 1000)
        queued = admission.admit_forced(["b"], 1000, principal="u1")
        running._started()
        clock.return_value = 142.5
        monkeypatch.setattr(index_slot.EncodeSlot, "host_lock_available", False)
        monkeypatch.setattr(index_slot.EncodeSlot, "waiting_for_host_lock", True)
        busy = await _status()
        running.close()
        queued.close()

        assert idle.model_dump() == {
            "window_seconds": 600,
            "queued": 0,
            "encoding_for_seconds": None,
            "host_lock_available": True,
            "waiting_for_host_lock": False,
        }
        assert (busy.queued, busy.encoding_for_seconds) == (2, 42.5)
        assert (busy.host_lock_available, busy.waiting_for_host_lock) == (False, True)


class TestTheTraceBackendIsReported:
    """``trace_backend`` (#2616 part c, #2573): the SDK's policy from the record,
    and the state of a client the process already built, never building one."""

    @staticmethod
    async def _status(user, settings, app):
        with patch(SETTINGS_PATCH, return_value=settings):
            result = await get_env_config_status(
                request=_request_for(app), current_user=user
            )
        return result.trace_backend.model_dump()

    @staticmethod
    def _client(monkeypatch, client):
        from faultmaven.infrastructure.observability import opik_sdk

        record = opik_sdk.TraceBackend(
            sdk_available=True,
            configured=True,
            project="fm-project",
            ping_interval_s=999999,
            sentry_reporting=True,
        )
        monkeypatch.setattr(opik_sdk, "_record", record)
        monkeypatch.setattr(opik_sdk, "OPIK_AVAILABLE", True)
        monkeypatch.setattr(opik_sdk, "SPAN_TAGGING_AVAILABLE", True)
        monkeypatch.setattr(opik_sdk, "_built_client", lambda: client)

    @staticmethod
    def _built(*, connected=False, parked=3, db_manager=True):
        """A client whose replay manager has the SDK 1.11.14 shape."""
        manager = SimpleNamespace(
            _monitor=SimpleNamespace(has_server_connection=connected)
        )
        if db_manager:
            manager._db_manager = SimpleNamespace(failed_messages_count=lambda: parked)
        return SimpleNamespace(
            _streamer=SimpleNamespace(_fallback_replay_manager=manager)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "client, connection, parked",
        [
            (None, "no_client", None),
            ("disconnected", "disconnected", 3),
            ("connected-unopened", "connected", None),
            ("moved", "unknown", None),
            ("no-db-manager", "disconnected", None),
        ],
    )
    async def test_the_record_and_the_built_client(
        self,
        mock_admin_user,
        mock_settings,
        rate_limited_app,
        monkeypatch,
        client,
        connection,
        parked,
    ):
        built = {
            None: None,
            "disconnected": self._built(),
            # -1: the replay database is not open.
            "connected-unopened": self._built(connected=True, parked=-1),
            "moved": SimpleNamespace(_streamer=SimpleNamespace()),
            "no-db-manager": self._built(db_manager=False),
        }[client]
        self._client(monkeypatch, built)

        status = await self._status(mock_admin_user, mock_settings, rate_limited_app)

        assert status == {
            "sentry_reporting": True,
            "capture_content": False,
            "project": "fm-project",
            "ping_interval_s": 999999,
            "server_connection": connection,
            "parked_messages": parked,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("capture", [False, True])
    async def test_content_capture_is_read_from_the_record(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch, capture
    ):
        """#2669's pin 3: false from the record ``configure`` writes, the only
        value it writes today (#2616 K0); true only to show it is the record's."""
        from faultmaven.infrastructure.observability import opik_sdk

        monkeypatch.setattr(
            opik_sdk, "_record", opik_sdk.TraceBackend(capture_content=capture)
        )

        status = await self._status(mock_admin_user, mock_settings, rate_limited_app)

        assert status["capture_content"] is capture


# ============================================================
# features.tls_root_set (#2692)
# ============================================================


def _ca_pem() -> bytes:
    from tests.unit.config.test_tls_root_set_2692 import _ca_pem as build

    return build("status private CA")


@pytest.mark.unit
class TestTheTlsRootSetIsReported:
    """The FeatureStatus shape; the verdict's legs are
    ``tests/unit/config/test_tls_root_set_status_2692.py``."""

    @pytest.mark.asyncio
    async def test_the_set_in_force_names_its_file_and_count(
        self, mock_admin_user, mock_settings, rate_limited_app, monkeypatch
    ):
        from faultmaven.config.tls_root_set import FILE_VARIABLES

        release = _scenario_tls_root_set(
            mock_settings, rate_limited_app, monkeypatch, True
        )
        path = os.environ[FILE_VARIABLES[0]]
        try:
            status = await _feature(
                mock_admin_user, mock_settings, rate_limited_app, "tls_root_set"
            )
        finally:
            await release()

        count = int(status.config_hint.split(": ")[1].split(".")[0])
        assert status.enabled is True
        assert count > 1
        assert status.description == (
            f"TLS clients verify against {path}: {count} certificates, "
            f"TLS_EXTRA_CA_FILE {os.environ['TLS_EXTRA_CA_FILE']}."
        )

    @pytest.mark.asyncio
    async def test_a_process_not_launched_through_the_set_says_why(
        self, mock_admin_user, mock_settings, rate_limited_app
    ):
        status = await _feature(
            mock_admin_user, mock_settings, rate_limited_app, "tls_root_set"
        )

        assert status.enabled is False
        assert status.description == (
            "The TLS root set is not in force: "
            "the TLS root variables do not name one file."
        )
        assert status.config_hint.startswith("Certificates in the set: unknown. ")
        assert "not started through a launcher" in status.config_hint


@pytest.mark.asyncio
async def test_thinking_off_undelivered_names_the_roles_and_the_model(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """#3238: the field says which roles and which model, not only False."""
    _scenario_llm_thinking_off_delivered(
        mock_settings, rate_limited_app, monkeypatch, True
    )
    mock_settings.llm.chat_model = "claude-sonnet-5"

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_thinking_off_delivered"]
    assert feature.enabled is False
    assert "Thinking off may not reach chat" in feature.description
    assert "on anthropic/claude-sonnet-5:" in feature.description


@pytest.mark.asyncio
async def test_thinking_off_delivered_claims_only_the_claude_models(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """The true answer is scoped: only Claude models are judged, and every
    other provider reports delivered by default."""
    _scenario_llm_thinking_off_delivered(
        mock_settings, rate_limited_app, monkeypatch, True
    )

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_thinking_off_delivered"]
    assert feature.enabled is True
    assert feature.description.startswith("Every sending role on a Claude model")
    assert "Other providers are not judged here." in feature.description


@pytest.mark.asyncio
async def test_adaptive_effort_unmeasured_names_the_roles_and_the_model(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """#3243: a model sent adaptive thinking with no effort is named."""
    _scenario_llm_adaptive_effort_measured(
        mock_settings, rate_limited_app, monkeypatch, True
    )
    mock_settings.llm.chat_model = "claude-fable-5-1"

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_adaptive_effort_measured"]
    assert feature.enabled is False
    assert "Adaptive thinking is sent with no effort to chat" in feature.description
    assert "on anthropic/claude-fable-5-1:" in feature.description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,mode",
    [("claude-sonnet-5-5", "adaptive"), ("claude-opus-5-5", "adaptive")]
    + [("claude-fable-5-1", "off")],
)
async def test_adaptive_effort_measured_where_sent_or_not_adaptive(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch, model, mode
):
    _scenario_llm_adaptive_effort_measured(
        mock_settings, rate_limited_app, monkeypatch, True
    )
    mock_settings.llm.chat_model = model
    registry = rate_limited_app.state.di_container.llm_provider.registry
    registry.get_provider.return_value.config.thinking_mode = mode

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_adaptive_effort_measured"]
    assert feature.enabled is True
    assert "Other providers are not judged here." in feature.description


@pytest.mark.asyncio
async def test_adaptive_effort_that_cannot_be_judged_says_so(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """A probe that raises is "cannot be checked", never measured."""
    _scenario_llm_adaptive_effort_measured(
        mock_settings, rate_limited_app, monkeypatch, True
    )
    registry = rate_limited_app.state.di_container.llm_provider.registry
    registry.get_provider.return_value.adaptive_effort_bounded = MagicMock(
        side_effect=RuntimeError("boom")
    )

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_adaptive_effort_measured"]
    assert feature.enabled is False
    assert "Cannot be checked for chat on anthropic/" in feature.description


@pytest.mark.asyncio
async def test_thinking_off_without_a_registry_is_not_reported_delivered(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """No registry built: nothing can be checked, and the field says so rather
    than reporting every model reached."""
    _scenario_llm_thinking_off_delivered(
        mock_settings, rate_limited_app, monkeypatch, False
    )

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_thinking_off_delivered"]
    assert feature.enabled is False
    assert feature.description.startswith("Cannot be checked")


@pytest.mark.asyncio
async def test_thinking_off_a_check_that_fails_is_not_reported_delivered(
    mock_admin_user, mock_settings, rate_limited_app, monkeypatch
):
    """A registry that raises while it is read: "cannot be checked", never
    the success a silent empty answer would read as."""
    _scenario_llm_thinking_off_delivered(
        mock_settings, rate_limited_app, monkeypatch, True
    )
    registry = rate_limited_app.state.di_container.llm_provider.registry
    registry.get_provider_status.side_effect = RuntimeError("re-initializing")

    with patch(SETTINGS_PATCH, return_value=mock_settings):
        result = await get_env_config_status(
            request=_request_for(rate_limited_app), current_user=mock_admin_user
        )

    feature = result.features["llm_thinking_off_delivered"]
    assert feature.enabled is False
    assert feature.description == "Cannot be checked for every role."
