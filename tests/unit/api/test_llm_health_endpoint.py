"""Tests for LLM provider health monitoring endpoint"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from faultmaven.api.middleware.auth import require_platform_admin
from faultmaven.api.routes.admin import get_llm_routing_health
from faultmaven.api.routes.admin import router as admin_router
from faultmaven.api.v1.dependencies import get_llm_provider
from faultmaven.config.settings import reset_settings
from faultmaven.exceptions import LLMException
from faultmaven.infrastructure.llm.providers.base import LLMResponse
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from tests.model_content import vetted


@pytest.fixture
def mock_admin_user():
    """Mock authenticated admin user"""
    return AuthenticatedUser(
        user_id="admin_123",
        enterprise_id="org_123",
        email="admin@example.com",
        roles=["admin"],
        permissions=["admin:all"],
    )


_ANSWER = LLMResponse(
    content="ok",
    confidence=0.9,
    provider="openai",
    model="test-model",
    tokens_used=1,
    response_time_ms=1,
)


@pytest.fixture
def llm_router(monkeypatch):
    """A real ``LLMRouter`` over the real registry, built from settings that
    name two providers. Only their sends are scripted: Fireworks fails, OpenAI
    answers."""
    monkeypatch.setenv("CHAT_PROVIDER", "fireworks")
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("STRICT_PROVIDER_MODE", "false")
    reset_settings()
    reset_registry()

    router = LLMRouter()
    for name, script in (
        ("fireworks", {"side_effect": LLMException("upstream", status_code=503)}),
        ("openai", {"return_value": _ANSWER}),
    ):
        provider = router.registry.get_provider(name)
        monkeypatch.setattr(provider, "_generate", AsyncMock(**script))
    yield router
    reset_settings()
    reset_registry()


async def _get(llm_provider):
    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[require_platform_admin] = lambda: None
    app.dependency_overrides[get_llm_provider] = lambda: llm_provider
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.get("/api/v1/admin/debug/llm-routing")


class TestLLMHealthEndpoint:
    """Test LLM provider health monitoring endpoint"""

    async def test_a_real_router_answers_with_each_providers_health(self, llm_router):
        """After one routed call that Fireworks failed and OpenAI answered,
        the page shows both outcomes and when, the routing and the cached
        answer. A time that never came is null."""
        before = datetime.now(timezone.utc)
        await llm_router.route(vetted("why is node-3 down?"), model="test-model")
        after = datetime.now(timezone.utc)

        response = await _get(llm_router)

        assert response.status_code == 200, response.text
        result = response.json()
        failed = result["providers"]["fireworks"]
        failed_at = datetime.fromisoformat(failed.pop("last_failure"))
        assert failed == {
            "health": "degraded",
            "consecutive_failures": 1,
            "avg_latency_ms": 0.0,
            "sticky": False,
            "last_success": None,
        }
        answered = result["providers"]["openai"]
        answered_at = datetime.fromisoformat(answered.pop("last_success"))
        assert answered.pop("avg_latency_ms") >= 0
        assert answered == {
            "health": "healthy",
            "consecutive_failures": 0,
            "sticky": True,
            "last_failure": None,
        }
        assert before <= failed_at <= answered_at <= after
        assert answered_at.utcoffset() == timedelta(0)
        assert result["routing"]["fallback_chain"][0] == "fireworks"
        assert {"fireworks", "openai"} <= set(result["routing"]["available_providers"])
        assert result["routing"]["sticky_provider"] == "openai"
        assert result["cache"] == {"enabled": True, "size": 1, "max_size": 1000}
        assert result["config"] == {
            "confidence_threshold": llm_router.confidence_threshold,
            "request_timeout": llm_router.request_timeout,
        }

    @pytest.mark.asyncio
    async def test_get_llm_routing_health_no_provider(self, mock_admin_user):
        """Test when LLM provider is not configured"""
        with pytest.raises(HTTPException) as exc_info:
            await get_llm_routing_health(
                current_user=mock_admin_user,
                llm_provider=None,
            )

        assert exc_info.value.status_code == 503
        assert "not configured" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_llm_routing_health_error(self, mock_admin_user):
        """Test error handling when health check fails"""
        provider = MagicMock()
        provider.registry.get_provider_health_summary.side_effect = Exception(
            "Health check failed"
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_llm_routing_health(
                current_user=mock_admin_user,
                llm_provider=provider,
            )

        assert exc_info.value.status_code == 500
        assert "Failed to get LLM routing health" in exc_info.value.detail
