"""
Integration tests for Smart Provider Routing with health tracking.

Tests the complete routing behavior including:
- Sticky routing (prefers last successful provider)
- Health state transitions (HEALTHY → DEGRADED → UNHEALTHY)
- Exponential backoff cooldown
- Recovery after cooldown (UNHEALTHY → UNKNOWN → HEALTHY)
- Low-confidence fallback
- Force primary retry when all providers down
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.config.settings import LLM_ROLES
from faultmaven.infrastructure.llm.providers import registry as registry_module
from faultmaven.infrastructure.llm.providers.base import LLMResponse
from faultmaven.infrastructure.llm.providers.registry import (
    ProviderHealth,
    ProviderRegistry,
    ProviderState,
)
from tests.model_content import vetted
from tests.utils import sockets_refused


@pytest.fixture(autouse=True)
def _no_network():
    """No connection leaves this file's tests, by any path (#1998): on a
    MonkeyPatch of its own, so a test's monkeypatch.undo() cannot lift it."""
    with sockets_refused():
        yield


@pytest.fixture
def mock_settings():
    """Mock settings for testing"""
    settings = MagicMock()
    for role in LLM_ROLES:  # every role unset but chat (#3436)
        setattr(settings.llm, f"{role}_provider", None)
        setattr(settings.llm, f"{role}_model", None)
    settings.llm.chat_provider = "gemini"
    settings.llm.strict_provider_mode = False  # Enable fallbacks
    settings.llm.gemini_api_key.get_secret_value.return_value = "test_key"
    settings.llm.chat_model = "gemini-1.5-pro"
    settings.llm.gemini_base_url = "https://api.test.com"
    settings.llm.fireworks_api_key.get_secret_value.return_value = "test_key"
    settings.llm.fireworks_base_url = "https://api.test.com"
    settings.llm.request_timeout = 30
    return settings


@pytest.fixture
def registry(mock_settings):
    """Create a registry with mocked providers"""
    reg = ProviderRegistry(settings=mock_settings)

    # Mock providers
    gemini_provider = MagicMock()
    gemini_provider.is_available.return_value = True
    gemini_provider.get_supported_models.return_value = ["gemini-1.5-pro"]
    gemini_provider.config = MagicMock(confidence_score=0.8)

    fireworks_provider = MagicMock()
    fireworks_provider.is_available.return_value = True
    fireworks_provider.get_supported_models.return_value = ["test-model"]
    fireworks_provider.config = MagicMock(confidence_score=0.9)

    reg._providers = {
        "gemini": gemini_provider,
        "fireworks": fireworks_provider,
    }
    reg._fallback_chain = ["gemini", "fireworks"]
    reg._provider_states = {
        "gemini": ProviderState(name="gemini"),
        "fireworks": ProviderState(name="fireworks"),
    }
    reg._initialized = True
    reg._routing_initialized = False

    return reg


class TestStickyRouting:
    """Test sticky provider behavior"""

    @pytest.mark.asyncio
    async def test_sticky_provider_stays_sticky_on_success(self, registry):
        """Sticky provider should be preferred on subsequent requests"""
        gemini = registry._providers["gemini"]

        # First request succeeds with gemini
        gemini._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="gemini-1.5-pro",
                provider="gemini",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response1 = await registry.route_request(vetted("test prompt"))

        # Verify gemini was used and is now sticky
        assert response1.provider == "gemini"
        assert registry._sticky_provider == "gemini"
        assert registry._provider_states["gemini"].health == ProviderHealth.HEALTHY

        # Second request should try gemini FIRST (sticky)
        gemini._generate.reset_mock()
        response2 = await registry.route_request(vetted("test prompt 2"))

        # Verify gemini was called (sticky routing)
        assert gemini._generate.called
        assert response2.provider == "gemini"
        assert registry._sticky_provider == "gemini"

    @pytest.mark.asyncio
    async def test_failure_triggers_fallback_and_new_sticky(self, registry):
        """Failed sticky provider should trigger fallback"""
        gemini = registry._providers["gemini"]
        fireworks = registry._providers["fireworks"]

        # Set gemini as sticky
        registry._sticky_provider = "gemini"
        registry._provider_states["gemini"].health = ProviderHealth.HEALTHY

        # Gemini fails
        gemini._generate = AsyncMock(side_effect=Exception("Gemini down"))

        # Fireworks succeeds
        fireworks._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="test-model",
                provider="fireworks",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(vetted("test prompt"))

        # Verify fallback to fireworks
        assert response.provider == "fireworks"
        assert registry._sticky_provider == "fireworks"
        assert registry._provider_states["gemini"].health == ProviderHealth.DEGRADED


class TestHealthTransitions:
    """Test health state transitions"""

    def test_success_resets_to_healthy(self):
        """Successful call should reset health to HEALTHY"""
        state = ProviderState(name="test")
        state.consecutive_failures = 2
        state.health = ProviderHealth.DEGRADED

        state.record_success(latency_ms=100.0)

        assert state.health == ProviderHealth.HEALTHY
        assert state.consecutive_failures == 0
        assert state.avg_latency_ms == 100.0

    def test_one_failure_degrades_health(self):
        """Single failure should set DEGRADED"""
        state = ProviderState(name="test")

        state.record_failure()

        assert state.health == ProviderHealth.DEGRADED
        assert state.consecutive_failures == 1

    def test_three_failures_marks_unhealthy(self):
        """Three failures should set UNHEALTHY"""
        state = ProviderState(name="test")

        state.record_failure()  # 1 -> DEGRADED
        state.record_failure()  # 2 -> DEGRADED
        state.record_failure()  # 3 -> UNHEALTHY

        assert state.health == ProviderHealth.UNHEALTHY
        assert state.consecutive_failures == 3

    def test_exponential_backoff_cooldown(self):
        """Cooldown should increase exponentially"""
        state = ProviderState(name="test")

        state.record_failure()  # 1st failure
        assert state._recovery_cooldown == 60.0

        state.record_failure()  # 2nd failure
        assert state._recovery_cooldown == 120.0

        state.record_failure()  # 3rd failure
        assert state._recovery_cooldown == 240.0

        state.record_failure()  # 4th failure
        assert state._recovery_cooldown == 480.0

        state.record_failure()  # 5th failure
        assert state._recovery_cooldown == 600.0  # max

        state.record_failure()  # 6th failure
        assert state._recovery_cooldown == 600.0  # capped


class TestRecoveryBehavior:
    """Test recovery after provider failures"""

    @pytest.mark.asyncio
    async def test_unhealthy_provider_skipped_until_cooldown(self, registry):
        """UNHEALTHY provider should be skipped until cooldown expires"""
        gemini = registry._providers["gemini"]
        fireworks = registry._providers["fireworks"]

        # Mark gemini as UNHEALTHY with recent failure
        gemini_state = registry._provider_states["gemini"]
        gemini_state.health = ProviderHealth.UNHEALTHY
        gemini_state.consecutive_failures = 3
        gemini_state.last_failure_time = time.monotonic()  # Just failed
        gemini_state._recovery_cooldown = 60.0

        # Fireworks succeeds
        fireworks._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="test-model",
                provider="fireworks",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(vetted("test prompt"))

        # Verify gemini was NOT tried (should_attempt returns False)
        assert not gemini._generate.called
        assert response.provider == "fireworks"

    def test_recovery_after_cooldown_transitions_to_unknown(self):
        """After cooldown, UNHEALTHY should transition to UNKNOWN"""
        state = ProviderState(name="test")
        state.health = ProviderHealth.UNHEALTHY
        state.consecutive_failures = 3
        state.last_failure_time = (
            time.monotonic() - 61.0
        )  # 61 seconds ago (> 60s cooldown)
        state._recovery_cooldown = 60.0

        # should_attempt will transition to UNKNOWN
        can_attempt = state.should_attempt()

        assert can_attempt is True
        assert state.health == ProviderHealth.UNKNOWN

    @pytest.mark.asyncio
    async def test_recovery_path_unknown_to_healthy(self, registry):
        """Recovery path: UNHEALTHY → UNKNOWN → HEALTHY"""
        gemini = registry._providers["gemini"]

        # Start as UNHEALTHY (past cooldown)
        gemini_state = registry._provider_states["gemini"]
        gemini_state.health = ProviderHealth.UNHEALTHY
        gemini_state.consecutive_failures = 3
        gemini_state.last_failure_time = time.monotonic() - 61.0  # Past cooldown
        gemini_state._recovery_cooldown = 60.0

        # Gemini succeeds on retry
        gemini._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="gemini-1.5-pro",
                provider="gemini",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(vetted("test prompt"))

        # Verify recovery to HEALTHY
        assert gemini_state.health == ProviderHealth.HEALTHY
        assert gemini_state.consecutive_failures == 0


class TestLowConfidenceFallback:
    """Test low-confidence response fallback"""

    @pytest.mark.asyncio
    async def test_returns_best_low_confidence_when_all_below_threshold(self, registry):
        """Should return best low-confidence response when all fail threshold"""
        gemini = registry._providers["gemini"]
        fireworks = registry._providers["fireworks"]

        # Both return low confidence (below 0.8 threshold)
        gemini._generate = AsyncMock(
            return_value=LLMResponse(
                content="gemini response",
                confidence=0.6,
                model="gemini-1.5-pro",
                provider="gemini",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        fireworks._generate = AsyncMock(
            return_value=LLMResponse(
                content="fireworks response",
                confidence=0.7,  # Better than gemini
                model="test-model",
                provider="fireworks",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(
            vetted("test prompt"), confidence_threshold=0.8
        )

        # Should return fireworks (best low-confidence)
        assert response.confidence == 0.7
        assert "fireworks" in response.provider
        assert "(low-confidence)" in response.provider


class TestAllProvidersDown:
    """Test behavior when all providers fail"""

    @pytest.mark.asyncio
    async def test_force_primary_retry_when_all_unhealthy(self, registry):
        """Should force retry primary provider when all are UNHEALTHY"""
        gemini = registry._providers["gemini"]
        fireworks = registry._providers["fireworks"]

        # Mark both as UNHEALTHY (within cooldown)
        for state in registry._provider_states.values():
            state.health = ProviderHealth.UNHEALTHY
            state.consecutive_failures = 3
            state.last_failure_time = time.monotonic()  # Just failed
            state._recovery_cooldown = 60.0

        # Gemini succeeds on forced retry
        gemini._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="gemini-1.5-pro",
                provider="gemini",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(vetted("test prompt"))

        # Verify gemini was tried despite being UNHEALTHY (forced retry)
        assert gemini._generate.called
        assert response.provider == "gemini"

    @pytest.mark.asyncio
    async def test_raises_exception_when_all_fail_completely(self, registry):
        """Should raise exception when all providers fail with no low-confidence"""
        gemini = registry._providers["gemini"]
        fireworks = registry._providers["fireworks"]

        # Both fail completely
        gemini._generate = AsyncMock(side_effect=Exception("Gemini error"))
        fireworks._generate = AsyncMock(side_effect=Exception("Fireworks error"))

        with pytest.raises(Exception, match="Fireworks error"):
            await registry.route_request(vetted("test prompt"))

    @pytest.mark.asyncio
    async def test_empty_fallback_chain_raises_a_described_error(self, registry):
        """fm#1287 — the "force primary retry" last resort must not index an
        EMPTY chain.

        With no provider initialised (every API key missing, or every configured
        name unknown) ``_fallback_chain`` is empty and ``routing_order =
        [self._fallback_chain[0]]`` raised a bare ``IndexError`` whose ``str()``
        is "list index out of range". That reached the engine as an
        unclassifiable failure and the user was shown "LLM error (IndexError)" —
        a Python traceback artefact standing in for the one diagnosis an
        operator actually needs.
        """
        from faultmaven.models.exceptions import LLMProviderError

        registry._fallback_chain = []
        registry._providers = {}
        registry._provider_states = {}

        with pytest.raises(LLMProviderError) as exc_info:
            await registry.route_request(vetted("test prompt"))

        message = str(exc_info.value)
        assert "No LLM provider is routable" in message
        assert "CHAT_PROVIDER" in message
        # The initialised set must be IN THE MESSAGE, not only in ``context``:
        # ``FaultMavenError.__str__`` renders the message alone, so anything
        # left in ``context`` never reaches a log line or the user.
        assert "Initialized providers" in message

    @pytest.mark.asyncio
    async def test_non_empty_chain_still_forces_the_primary(self, registry):
        """POSITIVE CONTROL for the guard above: it must fire ONLY on an empty
        chain. A chain that still has a primary keeps the existing last-resort
        behaviour — otherwise the guard would have replaced a working recovery
        path with a hard failure and the test above would pass for the wrong
        reason."""
        for state in registry._provider_states.values():
            state.health = ProviderHealth.UNHEALTHY
            state.consecutive_failures = 3
            state.last_failure_time = time.monotonic()
            state._recovery_cooldown = 60.0

        registry._providers["gemini"]._generate = AsyncMock(
            return_value=LLMResponse(
                content="response",
                confidence=0.9,
                model="gemini-1.5-pro",
                provider="gemini",
                tokens_used=100,
                response_time_ms=250.0,
            )
        )

        response = await registry.route_request(vetted("test prompt"))
        assert response.provider == "gemini"


class TestRoutingOrder:
    """Test provider routing order logic"""

    def test_sticky_provider_comes_first(self, registry):
        """Sticky provider should be first in routing order"""
        registry._sticky_provider = "fireworks"
        registry._provider_states["fireworks"].health = ProviderHealth.HEALTHY

        order = registry._get_routing_order()

        assert order[0] == "fireworks"
        assert "gemini" in order

    def test_healthy_before_degraded(self, registry):
        """HEALTHY providers should come before DEGRADED"""
        registry._sticky_provider = None
        registry._provider_states["gemini"].health = ProviderHealth.DEGRADED
        registry._provider_states["fireworks"].health = ProviderHealth.HEALTHY

        order = registry._get_routing_order()

        # Fireworks (HEALTHY) should come before gemini (DEGRADED)
        assert order.index("fireworks") < order.index("gemini")

    def test_unhealthy_provider_excluded(self, registry):
        """UNHEALTHY provider should not be in routing order"""
        registry._sticky_provider = None
        gemini_state = registry._provider_states["gemini"]
        gemini_state.health = ProviderHealth.UNHEALTHY
        gemini_state.last_failure_time = time.monotonic()  # Just failed
        gemini_state._recovery_cooldown = 60.0

        order = registry._get_routing_order()

        # Gemini should not be in order (within cooldown)
        assert "gemini" not in order
        assert "fireworks" in order


class TestLatencyTracking:
    """Test latency measurement and averaging"""

    def test_latency_tracked_on_success(self):
        """Latency should be tracked on successful calls"""
        state = ProviderState(name="test")

        state.record_success(latency_ms=100.0)
        state.record_success(latency_ms=200.0)
        state.record_success(latency_ms=150.0)

        # Average of 100, 200, 150 = 150
        assert state.avg_latency_ms == 150.0

    def test_latency_window_size_limited(self):
        """Latency window should be limited to 10 entries"""
        state = ProviderState(name="test")

        # Add 15 latency measurements
        for i in range(15):
            state.record_success(latency_ms=float(i * 10))

        # Should only keep last 10
        assert len(state._latency_window) == 10
        # Average should be of last 10: 50, 60, 70, 80, 90, 100, 110, 120, 130, 140
        expected_avg = sum(range(50, 150, 10)) / 10
        assert state.avg_latency_ms == expected_avg


class _Clocks:
    """The registry module's two clocks, each moved only by the test."""

    def __init__(self, monkeypatch):
        self.monotonic = 1000.0
        self.wall = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(
            registry_module, "time", MagicMock(monotonic=lambda: self.monotonic)
        )
        monkeypatch.setattr(
            registry_module,
            "datetime",
            MagicMock(now=lambda tz: self.wall.astimezone(tz)),
        )


class TestEventTimes:
    """The summary's ``last_success`` and ``last_failure`` are the times the
    events happened, recorded then."""

    @pytest.mark.parametrize(
        "wall_moved",
        [
            pytest.param(timedelta(hours=8), id="host-suspended"),
            pytest.param(timedelta(hours=-1), id="wall-clock-set-back"),
        ],
    )
    def test_clocks_that_move_apart_do_not_move_the_times(
        self, registry, monkeypatch, wall_moved
    ):
        """The monotonic clock stands still while the host is suspended, and
        the wall clock can be set: neither moves a recorded event."""
        clocks = _Clocks(monkeypatch)
        registry._provider_states["gemini"].record_failure()
        clocks.wall += timedelta(seconds=5)
        clocks.monotonic += 5
        registry._provider_states["fireworks"].record_success(100.0)

        clocks.wall += wall_moved
        summary = registry.get_provider_health_summary()

        assert summary["gemini"]["last_failure"] == "2026-01-01T12:00:00+00:00"
        assert summary["gemini"]["last_success"] is None
        assert summary["fireworks"]["last_success"] == "2026-01-01T12:00:05+00:00"
        assert summary["fireworks"]["last_failure"] is None

    def test_two_reads_give_the_same_times(self, registry, monkeypatch):
        """Between the reads the clocks advance by slightly different amounts,
        as two clocks read one after the other do."""
        clocks = _Clocks(monkeypatch)
        for state in registry._provider_states.values():
            state.record_failure()
            state.record_success(100.0)

        first = registry.get_provider_health_summary()
        clocks.wall += timedelta(seconds=1, microseconds=3)
        clocks.monotonic += 1

        assert registry.get_provider_health_summary() == first
