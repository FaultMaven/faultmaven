"""Tests for Provider Selection (PR #3 - Provider Selector Normalization).

Tests that provider factories correctly select implementations based on
doc-aligned environment variables:
- TENANT_PROVIDER: single | multi
- STORAGE_BACKEND: filesystem | s3
"""

import inspect
import os
from unittest.mock import MagicMock

import pytest

# =============================================================================
# Test Fixtures
# =============================================================================


@pytest.fixture
def clean_env():
    """Fixture to ensure clean environment for each test."""
    env_vars = [
        "TENANT_PROVIDER",
        "STORAGE_BACKEND",
    ]
    original = {k: os.environ.get(k) for k in env_vars}

    # Clear all relevant env vars
    for var in env_vars:
        if var in os.environ:
            del os.environ[var]

    yield

    # Restore original values
    for var, value in original.items():
        if value is not None:
            os.environ[var] = value
        elif var in os.environ:
            del os.environ[var]


@pytest.fixture
def reset_settings_cache():
    """Reset the settings singleton cache between tests."""
    from faultmaven.config.settings import reset_settings

    reset_settings()
    yield
    reset_settings()


# =============================================================================
# Tenant Provider Selection Tests
# =============================================================================


class TestTenantProviderSelection:
    """Tests for TENANT_PROVIDER selector."""

    def test_default_is_single_tenant(self, clean_env, reset_settings_cache):
        """Test that default tenant provider is 'single'."""
        from faultmaven.config.settings import TenantProvider, get_settings

        settings = get_settings()
        assert settings.providers.tenant_provider == TenantProvider.SINGLE

    def test_tenant_provider_single(self, clean_env, reset_settings_cache):
        """Test TENANT_PROVIDER=single selects single tenant."""
        os.environ["TENANT_PROVIDER"] = "single"

        from faultmaven.config.settings import TenantProvider, get_settings

        settings = get_settings()
        assert settings.providers.tenant_provider == TenantProvider.SINGLE

    def test_tenant_provider_multi(self, clean_env, reset_settings_cache):
        """Test TENANT_PROVIDER=multi selects multi tenant."""
        os.environ["TENANT_PROVIDER"] = "multi"

        from faultmaven.config.settings import TenantProvider, get_settings

        settings = get_settings()
        assert settings.providers.tenant_provider == TenantProvider.MULTI


# =============================================================================
# Storage Backend Selection Tests
# =============================================================================


class TestStorageBackendSelection:
    """Tests for STORAGE_BACKEND selector."""

    def test_default_is_filesystem(self, clean_env, reset_settings_cache):
        """Test that default storage backend is 'filesystem'."""
        from faultmaven.config.settings import StorageBackend, get_settings

        settings = get_settings()
        assert settings.providers.storage_backend == StorageBackend.FILESYSTEM

    def test_storage_backend_filesystem(self, clean_env, reset_settings_cache):
        """Test STORAGE_BACKEND=filesystem."""
        os.environ["STORAGE_BACKEND"] = "filesystem"

        from faultmaven.config.settings import StorageBackend, get_settings

        settings = get_settings()
        assert settings.providers.storage_backend == StorageBackend.FILESYSTEM

    def test_storage_backend_s3(self, clean_env, reset_settings_cache):
        """Test STORAGE_BACKEND=s3."""
        os.environ["STORAGE_BACKEND"] = "s3"

        from faultmaven.config.settings import StorageBackend, get_settings

        settings = get_settings()
        assert settings.providers.storage_backend == StorageBackend.S3


# =============================================================================
# Factory Integration Tests
# =============================================================================


class TestTenantProviderFactory:
    """Tests for tenant provider factory integration."""

    def test_factory_creates_single_tenant_by_default(
        self, clean_env, reset_settings_cache
    ):
        """Test factory creates SingleTenantProvider by default."""
        from faultmaven.providers.tenancy.factory import create_tenant_provider
        from faultmaven.providers.tenancy.single_tenant import SingleTenantProvider

        mock_repo = MagicMock()
        provider = create_tenant_provider(mock_repo)

        assert isinstance(provider, SingleTenantProvider)

    def test_factory_multi_outside_cloud_fails_closed(self):
        """``multi`` requires DEPLOYMENT_MODE=cloud (ADR-010 P2e) — fail-closed
        on every container path, incl. the gate-less jobs/CLI path."""
        from unittest.mock import MagicMock, patch

        import pytest

        from faultmaven.config.settings import TenantProvider as TenantProviderEnum
        from faultmaven.providers.tenancy.factory import (
            TenancyConfigurationError,
            create_tenant_provider,
        )

        mock_settings = MagicMock()
        mock_settings.providers = MagicMock()
        mock_settings.providers.tenant_provider = TenantProviderEnum.MULTI
        mock_settings.is_cloud = False
        mock_repo = MagicMock()

        with patch(
            "faultmaven.providers.tenancy.factory.get_settings",
            return_value=mock_settings,
        ):
            with pytest.raises(TenancyConfigurationError) as exc:
                create_tenant_provider(mock_repo)
        assert "requires DEPLOYMENT_MODE=cloud" in str(exc.value)

    def test_di_wrapper_reraises_fatal_tenancy_error(self):
        """The container DI wrapper must NOT swallow a fatal tenancy misconfig —
        otherwise gate-less paths (jobs CLI / cron) degrade to tenant_provider=None."""
        from unittest.mock import MagicMock, patch

        import pytest

        from faultmaven.container.providers.services import (
            create_tenant_provider as wrapper,
        )
        from faultmaven.providers.tenancy.factory import TenancyConfigurationError

        with patch(
            "faultmaven.providers.tenancy.factory.create_tenant_provider",
            side_effect=TenancyConfigurationError("no plugin"),
        ):
            with pytest.raises(TenancyConfigurationError):
                wrapper(MagicMock(), MagicMock())  # org_repo (truthy), settings


# =============================================================================
# Settings Purity Tests
# =============================================================================


class TestSettingsPurity:
    """Tests that only settings module reads environment variables."""

    def test_tenancy_factory_uses_settings_not_env(
        self, clean_env, reset_settings_cache
    ):
        """Test that the tenancy factory reads from settings, not os.getenv directly."""
        import faultmaven.providers.tenancy.factory as factory_module

        create_src = inspect.getsource(factory_module.create_tenant_provider)
        resolve_src = inspect.getsource(factory_module.requested_tenant_provider)

        # Neither the factory nor its name resolver reads the environment directly.
        assert "os.getenv" not in create_src
        assert "os.getenv" not in resolve_src
        # The provider name is sourced from settings (via the resolver).
        assert "get_settings" in resolve_src
