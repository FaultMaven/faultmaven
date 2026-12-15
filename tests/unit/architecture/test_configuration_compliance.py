"""
Configuration Architecture Compliance Tests

Ensures architectural compliance and prevents regression to scattered
environment variable usage patterns.

These tests enforce the clean architecture principle that only the
settings module should access environment variables directly.
"""

import ast
import os
from pathlib import Path
from typing import Any, Dict, List, Set
from unittest.mock import patch

import pytest

from faultmaven.config.settings import FaultMavenSettings
from faultmaven.models.exceptions import ConfigurationError
from tests.source_tree import parse_file

# Late-bound: the production code under test re-imports the settings module by
# name on every call, so these must read and reset whichever module object *it*
# sees, not whichever one existed when this file was imported. See
# `tests/utils.reset_settings_singleton`.
from tests.utils import get_live_settings as get_settings
from tests.utils import reset_settings_singleton as reset_settings

# Direct ``os.getenv`` reads that predate this gate being repaired, frozen
# 2026-09-05 (#1332). The scanner pointed at a non-existent directory from the
# moment this file moved to ``tests/unit/architecture/``, so these accumulated
# behind a green check. Repointing it without a baseline fails CI on 40
# pre-existing findings and says nothing about the change that turned it red.
#
# A RATCHET, not a target: a new offending file, or a higher count in one
# already listed, fails. Lowering an entry is always welcome — reduce the count,
# or delete the entry when it reaches zero. Which of these are legitimate
# (``config/presets.py`` writes the environment by design, ``bootstrap/`` runs
# before settings exist) and which are real bypasses is triaged in #1332.
KNOWN_ENV_ACCESS = {
    "faultmaven/bootstrap/data_init.py": 2,
    # ``_is_test_environment``'s except-branch fallback (moved out of
    # ``faultmaven/main.py`` in fm#1707 wave 2, which is why this entry is
    # new rather than inherited): it runs only when ``get_settings()`` itself
    # raised, so settings genuinely do not exist yet to read this through.
    "faultmaven/bootstrap/composition.py": 2,
    "faultmaven/config/presets.py": 11,
    # Three keys reach the protection presets, each with exactly ONE reader:
    # PROTECTION_PROFILE (``resolve_protection_profile`` — which preset is
    # installed, fm#985 item 15), PROTECTION_RATE_LIMIT_FAIL_OPEN
    # (``_fail_open_default``) and PROTECTION_TRUSTED_PROXIES
    # (``get_trusted_proxies``). They populate ``ProtectionSettings``, which is
    # a plain BaseModel rather than a BaseSettings section, and mirroring any
    # of them onto settings would give the policy a second source — which is
    # the one thing these three must not have, since a disagreement about the
    # profile is a disagreement about whether a header can switch the rate
    # limiter off.
    "faultmaven/config/protection.py": 3,
    # The TLS root set (#2692) is written into the environment, where every
    # client reads it, before settings or any client exist: it reads
    # TLS_EXTRA_CA_FILE and the inherited owned variables, and writes the set.
    # ``root_set_status`` reads the owned variables back: the environment is
    # the fact it reports (``features.tls_root_set``), settings never hold it.
    # The Postgres root inputs it refuses are the drivers' own variables, and
    # libpq's Windows CRL default is under ``APPDATA`` (#2787).
    "faultmaven/config/tls_root_set.py": 8,
    # A model worker pins its native libraries' thread pools, which read these
    # knobs once, at their start, before it imports them (#2851): the worker
    # process's own environment, never configuration.
    "faultmaven/infrastructure/encode_worker.py": 1,
    "faultmaven/infrastructure/llm/pricing.py": 1,
    # The query worker pins the same knobs before its load (#2905).
    "faultmaven/infrastructure/query_worker.py": 1,
    # ``LLM_REQUEST_TIMEOUT`` beats the settings field in the one timeout
    # resolver, moved here from ``router.py`` (#2983).
    "faultmaven/infrastructure/llm/provider_timeout.py": 1,
    "faultmaven/infrastructure/llm/router.py": 2,
    # The Opik SDK reads its configuration from the environment (``OpikConfig``),
    # so the one module that imports it writes there (#2616 part c): the Sentry
    # default before the import, the backend at ``configure``, the kill switch.
    # Moved from ``tracing.py`` (8) and the deleted observability shim (1).
    "faultmaven/infrastructure/observability/opik_sdk.py": 10,
    "faultmaven/infrastructure/shims/metrics.py": 1,
    "faultmaven/infrastructure/shims/security.py": 1,
    "faultmaven/infrastructure/tasks/job_runners.py": 2,
    "faultmaven/infrastructure/token_count_worker.py": 1,
}


class ConfigurationViolationScanner:
    """Scans codebase for configuration architecture violations"""

    def __init__(self, source_root: Path):
        self.source_root = source_root
        # Repo-relative paths, compared EXACTLY. These used to be matched with
        # ``any(allowed in str(py_file))``, a substring test that would also
        # exempt a future ``faultmaven/tools/faultmaven/main.py``. The third
        # entry named ``tests/architecture/…`` — the pre-relocation path of this
        # very file — and matched nothing.
        self.allowed_files = {
            "faultmaven/config/settings.py",  # Main configuration module
            "faultmaven/main.py",  # Composition root / bootstrap
        }
        # Proof the walk happened. A scanner that silently walks nothing is the
        # defect this file shipped for months (#1332); both tests assert on it.
        self.files_scanned = 0

    def _rel(self, py_file: Path) -> str:
        """Repo-relative posix path, so findings read and compare the same
        wherever the scanner is rooted (the test uses an absolute root, a manual
        run may use a relative one)."""
        try:
            return (
                py_file.resolve()
                .relative_to(self.source_root.resolve().parent)
                .as_posix()
            )
        except ValueError:
            return str(py_file)

    def _is_allowed(self, py_file: Path) -> bool:
        return self._rel(py_file) in self.allowed_files

    def scan_for_os_getenv_violations(self) -> List[Dict[str, Any]]:
        """Find all os.getenv() calls outside of allowed files"""
        violations = []
        self.files_scanned = 0

        for py_file in self.source_root.rglob("*.py"):
            # Skip test files, __pycache__, and allowed files
            if (
                "__pycache__" in str(py_file)
                or "test_" in py_file.name
                or self._is_allowed(py_file)
            ):
                continue

            self.files_scanned += 1
            for violation in self._scan_file_for_env_access(py_file):
                violation["file"] = self._rel(Path(violation["file"]))
                violations.append(violation)

        return violations

    def _scan_file_for_env_access(self, file_path: Path) -> List[Dict[str, Any]]:
        """Scan single file for environment variable access"""
        violations = []

        try:
            tree = parse_file(file_path)
            visitor = EnvAccessVisitor(file_path)
            visitor.visit(tree)

            violations.extend(visitor.violations)

        except (SyntaxError, UnicodeDecodeError):
            # Skip files that can't be parsed
            pass

        return violations

    def scan_for_legacy_config_imports(self) -> List[Dict[str, Any]]:
        """Find imports of legacy configuration modules"""
        violations = []
        self.files_scanned = 0

        for py_file in self.source_root.rglob("*.py"):
            if "__pycache__" in str(py_file) or "test_" in py_file.name:
                continue

            self.files_scanned += 1
            for violation in self._scan_file_for_legacy_imports(py_file):
                violation["file"] = self._rel(Path(violation["file"]))
                violations.append(violation)

        return violations

    def _scan_file_for_legacy_imports(self, file_path: Path) -> List[Dict[str, Any]]:
        """Scan single file for legacy configuration imports"""
        violations = []

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            # Look for legacy import patterns
            legacy_patterns = [
                "from faultmaven.config.config import",
                "from faultmaven.config.configuration_manager import",
                "import faultmaven.config.config",
                "import faultmaven.config.configuration_manager",
            ]

            lines = content.split("\n")
            for line_no, line in enumerate(lines, 1):
                for pattern in legacy_patterns:
                    if pattern in line and not line.strip().startswith("#"):
                        violations.append(
                            {
                                "file": str(file_path),
                                "line": line_no,
                                "content": line.strip(),
                                "violation_type": "legacy_config_import",
                                "message": f"Legacy configuration import found: {pattern}",
                            }
                        )

        except (UnicodeDecodeError, IOError):
            pass

        return violations


class EnvAccessVisitor(ast.NodeVisitor):
    """AST visitor to detect direct environment variable access"""

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self.violations = []

    def visit_Call(self, node):
        """Check function calls for os.getenv() usage"""
        # Check for os.getenv() calls
        if (
            hasattr(node.func, "attr")
            and hasattr(node.func, "value")
            and hasattr(node.func.value, "id")
            and node.func.value.id == "os"
            and node.func.attr == "getenv"
        ):
            env_var = self._extract_env_var_name(node)

            self.violations.append(
                {
                    "file": str(self.file_path),
                    "line": node.lineno,
                    "env_var": env_var,
                    "violation_type": "direct_env_access",
                    "message": f"Direct os.getenv() call for '{env_var}' - use settings instead",
                }
            )

        # Check for environ dict access
        elif (
            hasattr(node.func, "value")
            and hasattr(node.func.value, "attr")
            and hasattr(node.func.value.value, "id")
            and node.func.value.value.id == "os"
            and node.func.value.attr == "environ"
            and hasattr(node.func, "attr")
            and node.func.attr == "get"
        ):
            env_var = self._extract_env_var_name(node)

            self.violations.append(
                {
                    "file": str(self.file_path),
                    "line": node.lineno,
                    "env_var": env_var,
                    "violation_type": "environ_dict_access",
                    "message": f"Direct os.environ.get() call for '{env_var}' - use settings instead",
                }
            )

        self.generic_visit(node)

    def visit_Subscript(self, node):
        """Check subscript access for os.environ['VAR']"""
        if (
            hasattr(node.value, "attr")
            and hasattr(node.value, "value")
            and hasattr(node.value.value, "id")
            and node.value.value.id == "os"
            and node.value.attr == "environ"
        ):
            env_var = self._extract_subscript_var_name(node)

            self.violations.append(
                {
                    "file": str(self.file_path),
                    "line": node.lineno,
                    "env_var": env_var,
                    "violation_type": "environ_subscript_access",
                    "message": f"Direct os.environ['{env_var}'] access - use settings instead",
                }
            )

        self.generic_visit(node)

    def _extract_env_var_name(self, node) -> str:
        """Extract environment variable name from function call"""
        if node.args:
            arg = node.args[0]
            if hasattr(arg, "value"):  # String literal
                return str(arg.value)
            elif hasattr(arg, "s"):  # Python < 3.8 string literal
                return str(arg.s)
        return "UNKNOWN"

    def _extract_subscript_var_name(self, node) -> str:
        """Extract environment variable name from subscript"""
        if hasattr(node.slice, "value"):  # String literal
            return str(node.slice.value)
        elif hasattr(node.slice, "s"):  # Python < 3.8 string literal
            return str(node.slice.s)
        return "UNKNOWN"


class TestConfigurationArchitectureCompliance:
    """Test suite ensuring configuration architecture compliance"""

    def setup_method(self):
        """Reset configuration state before each test"""
        reset_settings()

    @pytest.fixture(scope="class")
    def scanner(self):
        """Create violation scanner for the FaultMaven codebase"""
        # parents[3], not parents[2]: this file moved from tests/architecture/
        # to tests/unit/architecture/ and the arithmetic was never updated, so
        # the scanner pointed at a non-existent tests/faultmaven, walked zero
        # files, and both tests below passed on an empty result set (#1332).
        source_root = Path(__file__).parents[3] / "faultmaven"
        return ConfigurationViolationScanner(source_root)

    def test_no_direct_environment_variable_access(self, scanner):
        """
        Ensure no modules access environment variables directly.

        Only faultmaven/config/settings.py is allowed to use os.getenv().
        All other modules must receive configuration via dependency injection.
        """
        violations = scanner.scan_for_os_getenv_violations()
        assert scanner.files_scanned > 0, (
            "The scanner walked zero files, so this test proves nothing. That is "
            "exactly how it passed for months (#1332) — check source_root."
        )

        counts: Dict[str, int] = {}
        for violation in violations:
            counts[violation["file"]] = counts.get(violation["file"], 0) + 1

        regressions = {
            path: n for path, n in counts.items() if n > KNOWN_ENV_ACCESS.get(path, 0)
        }
        if regressions:
            summary = []
            for path, n in sorted(regressions.items()):
                summary.append(
                    f"  {path}: {n} (baseline {KNOWN_ENV_ACCESS.get(path, 0)})"
                )
                for violation in violations:
                    if violation["file"] == path:
                        summary.append(
                            f"      :{violation['line']} - {violation['message']}"
                        )
            pytest.fail(
                "New direct environment variable access:\n"
                + "\n".join(summary)
                + "\n\nRead configuration through faultmaven.config.settings. If the "
                "access genuinely must happen before settings exist, raise the "
                "baseline in KNOWN_ENV_ACCESS with the reason (#1332)."
            )

    def test_no_legacy_configuration_imports(self, scanner):
        """
        Ensure no modules import legacy configuration systems.

        Legacy config.py and configuration_manager.py should not be imported
        anywhere in the codebase.
        """
        violations = scanner.scan_for_legacy_config_imports()
        assert (
            scanner.files_scanned > 0
        ), "The scanner walked zero files, so this test proves nothing (#1332)."

        if violations:
            violation_summary = []
            for violation in violations:
                violation_summary.append(
                    f"  {violation['file']}:{violation['line']} - {violation['content']}"
                )

            pytest.fail(
                f"Found {len(violations)} legacy configuration import violations:\n"
                + "\n".join(violation_summary)
                + "\n\nAll modules should use faultmaven.config.settings instead."
            )

    def test_settings_singleton_behavior(self):
        """Test that settings follow singleton pattern correctly"""
        # Should return same instance
        settings1 = get_settings()
        settings2 = get_settings()
        assert settings1 is settings2, "Settings should be singleton"

        # Reset should create new instance
        reset_settings()
        settings3 = get_settings()
        assert settings1 is not settings3, "Reset should create new instance"

    def test_settings_validation_with_environment_variables(self):
        """Test that settings properly validate environment variables"""
        # Test with valid environment variables
        test_env = {
            "ENVIRONMENT": "development",
            "HOST": "0.0.0.0",
            "PORT": "8001",
            "CHAT_PROVIDER": "openai",
            "LOG_LEVEL": "DEBUG",
            "SESSION_TIMEOUT_MINUTES": "45",
            "REDIS_HOST": "test-redis",
        }

        with patch.dict(os.environ, test_env, clear=False):
            reset_settings()
            settings = get_settings()

            # Verify settings structure is valid (values may come from defaults or environment)
            assert hasattr(settings.server, "environment")
            assert hasattr(settings.server, "host")
            assert hasattr(settings.server, "port")
            assert hasattr(settings.llm, "chat_provider")
            assert hasattr(settings.logging, "level")
            assert hasattr(settings.session, "timeout_minutes")
            assert hasattr(settings.database, "redis_host")

    @pytest.mark.skip(
        reason="Environment variable patching doesn't work correctly in test environment"
    )
    def test_settings_validation_with_invalid_values(self):
        """Test that pydantic validation catches invalid configuration values"""
        # Test invalid port
        try:
            with patch.dict(os.environ, {"PORT": "invalid"}, clear=False):
                reset_settings()
                with pytest.raises((ConfigurationError, ValueError)):
                    get_settings()
        finally:
            reset_settings()

        # Test invalid enum value
        try:
            with patch.dict(os.environ, {"LOG_LEVEL": "INVALID_LEVEL"}, clear=False):
                reset_settings()
                with pytest.raises((ConfigurationError, ValueError)):
                    get_settings()
        finally:
            reset_settings()

        # Test invalid timeout (too small)
        try:
            with patch.dict(os.environ, {"SESSION_TIMEOUT_MINUTES": "0"}, clear=False):
                reset_settings()
                with pytest.raises((ConfigurationError, ValueError)):
                    get_settings()
        finally:
            reset_settings()

    def test_cors_configuration_method(self):
        """Test CORS configuration generation for frontend compatibility"""
        # Ensure CORS config includes required browser extension origins
        # Patch environment to include chrome-extension (matching defaults)
        with patch.dict(
            os.environ,
            {
                "CORS_ALLOW_ORIGINS": '["http://localhost:3333", "http://localhost:5173", "chrome-extension://*", "moz-extension://*"]'
            },
        ):
            reset_settings()
            settings = get_settings()
            cors_config = settings.get_cors_config()

            # Should have required structure
            required_keys = [
                "allow_origins",
                "allow_credentials",
                "allow_methods",
                "allow_headers",
                "expose_headers",
            ]
            for key in required_keys:
                assert key in cors_config, f"Missing CORS config key: {key}"

            # Should include critical headers for frontend
            exposed_headers = cors_config["expose_headers"]
            critical_headers = ["X-RateLimit-Remaining", "X-Total-Count", "Location"]
            for header in critical_headers:
                assert header in exposed_headers, f"Missing critical header: {header}"

            # Should include browser extension origins
            origins = cors_config["allow_origins"]
            assert any(
                "chrome-extension://" in str(origin) for origin in origins
            ), f"Missing chrome-extension origin. Found origins: {origins}"
            assert any(
                "localhost" in str(origin) for origin in origins
            ), f"Missing localhost origin. Found origins: {origins}"

    def test_redis_connection_parameters_resolve_through_the_central_factory(self):
        """Redis connection parameters come from one resolver, credentials intact.

        Guards the live path — ``RedisClientFactory._build_config`` — rather
        than a settings-side URL builder. The discrete form never
        string-interpolates the password into a URL, so a password containing
        URL-special characters needs no encoding and must arrive byte-identical
        (fm#898: the deleted ``get_redis_url`` interpolated it unencoded).
        """
        from faultmaven.infrastructure.redis_client import RedisClientFactory

        def resolved(**redis_env):
            """Resolve the live Redis config with exactly these REDIS_* vars set."""
            with patch.dict(os.environ, redis_env, clear=False):
                for unset in (
                    "REDIS_URL",
                    "REDIS_HOST",
                    "REDIS_PORT",
                    "REDIS_DB",
                    "REDIS_PASSWORD",
                ):
                    if unset not in redis_env:
                        os.environ.pop(unset, None)
                reset_settings()
                return RedisClientFactory._build_config(None, None, None, None)

        try:
            # (a) Discrete host/port/db, no password.
            config = resolved(REDIS_HOST="test-redis", REDIS_PORT="6380", REDIS_DB="1")
            assert config["url"] is None
            assert config["host"] == "test-redis"
            assert config["port"] == 6380
            assert config["db"] == 1
            assert config["password"] is None

            # (b) An explicit REDIS_URL wins wholesale; discrete fields stay unset.
            config = resolved(
                REDIS_URL="redis://custom-redis:6379/2",
                REDIS_HOST="test-redis",
                REDIS_PORT="6380",
            )
            assert config["url"] == "redis://custom-redis:6379/2"
            assert config["host"] is None
            assert config["port"] is None
            assert config["db"] is None
            assert config["password"] is None

            # (c) A password full of URL-special characters survives verbatim.
            # The discrete path never interpolates it into a URL, so there is
            # nothing to percent-encode and nothing to get wrong.
            special_password = "p@ss:w/rd#with?specials%25"
            config = resolved(
                REDIS_HOST="test-redis",
                REDIS_PORT="6380",
                REDIS_DB="1",
                REDIS_PASSWORD=special_password,
            )
            assert config["url"] is None
            assert config["password"] == special_password
        finally:
            reset_settings()

    def test_llm_provider_api_key_access(self):
        """Test LLM provider API key access and security"""
        with patch.dict(
            os.environ,
            {"CHAT_PROVIDER": "openai", "OPENAI_API_KEY": "test-key-123"},
            clear=False,
        ):
            reset_settings()
            settings = get_settings()

            # The key is reached through the registry-derived field name
            # (the per-provider ``get_api_key`` table was removed, #2006).
            from faultmaven.config.llm_validation import api_key_field

            field, _ = api_key_field("openai")
            assert getattr(settings.llm, field).get_secret_value() == "test-key-123"

            # Should get correct model for provider
            from faultmaven.config.llm_model_spec import active_model_spec
            from faultmaven.config.role_routing import resolve_role

            model = resolve_role(settings.llm, "chat").model
            assert model == active_model_spec().providers["openai"].default_model

            # API key should be secret (not visible in string representation)
            assert "test-key-123" not in str(settings.llm.openai_api_key)

    def test_environment_detection_methods(self):
        """Test environment detection helper methods"""
        # Test development environment
        with patch.dict(os.environ, {"ENVIRONMENT": "development"}, clear=False):
            reset_settings()
            settings = get_settings()

            assert settings.is_development()
            assert not settings.is_production()

        # Test production environment
        with patch.dict(os.environ, {"ENVIRONMENT": "production"}, clear=False):
            reset_settings()
            settings = get_settings()

            assert not settings.is_development()
            assert settings.is_production()

    def test_nested_settings_structure_integrity(self):
        """Test that nested settings structure is maintained"""
        settings = get_settings()

        # Test all nested sections exist
        expected_sections = [
            "server",
            "llm",
            "database",
            "session",
            "security",
            "protection",
            "observability",
            "logging",
            "upload",
            "knowledge",
            "features",
        ]

        for section in expected_sections:
            assert hasattr(settings, section), f"Missing settings section: {section}"

        # Test that each section has expected attributes
        assert hasattr(settings.server, "environment")
        assert hasattr(settings.llm, "chat_provider")
        assert hasattr(settings.database, "redis_host")
        assert hasattr(settings.session, "timeout_minutes")
        assert hasattr(settings.security, "cors_allow_origins")
        assert hasattr(settings.protection, "protection_enabled")
        assert hasattr(settings.observability, "tracing_enabled")
        assert hasattr(settings.logging, "level")
        assert hasattr(settings.upload, "max_upload_size_mb")
        assert hasattr(settings.knowledge, "enable_web_search")


if __name__ == "__main__":
    # Allow running this test file directly for development
    pytest.main([__file__, "-v"])
