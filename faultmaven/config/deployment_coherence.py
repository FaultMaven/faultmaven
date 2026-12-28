"""Deployment coherence gate (ADR-004).

Asserts that the running configuration is coherent with the canonical
``DEPLOYMENT_MODE``. A ``cloud`` deployment MUST present cloud-native identity
(OAuth auth + RS256 keys, WorkOS AuthKit SSO, PostgreSQL, real Redis); otherwise
the app refuses to boot rather than silently running as ``standalone`` on cloud
infrastructure.

Tenancy (``TENANT_PROVIDER`` single/multi) is config-selected in the core
(ADR-010) — both providers are in-core. ``multi`` requires
``DEPLOYMENT_MODE=cloud`` and fails closed outside it
(see ``_check_tenant_provider_coherent``).

This closes the failure mode where a cloud k8s deployment whose Secret carried
``AUTH_MODE=local`` was silently treated as standalone (auth bypassed, DB
overrides skipped, dashboard read-only) — see
``docs/architecture/specifications/llm-configuration-design.md`` (Deployment
Coherence Gate) and ADR-004 in ``faultmaven-doc-internal``.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, List, Optional
from urllib.parse import urlsplit

from faultmaven.config.local_auth_refusal import (
    _auth_mode_name,
    _cloud_without_oauth,
    _multi_tenant_outside_cloud,
)

logger = logging.getLogger(__name__)


class DeploymentCoherenceError(RuntimeError):
    """Raised at startup when configuration contradicts ``DEPLOYMENT_MODE``."""


class StoreUnavailableError(DeploymentCoherenceError):
    """The Redis or ChromaDB this deployment needs is unusable: it does not start.

    ``text`` is built from literals, variable names, the server's address and
    exceptions' class names, never an exception's text, which can echo a URL's
    credentials. So a log line may hold it (principles §7, rule 1): ``logged``
    is the same text.
    """

    def __init__(self, text: str):
        super().__init__(text)
        self.logged = text


# The canonical VECTOR_STORAGE_TYPE value is "chromadb" (the default); the
# legacy spellings are accepted as synonyms. Anything else deselects the
# external server even when CHROMADB_URL is set.
CHROMA_STORAGE_SYNONYMS = frozenset({"chromadb", "chroma", "chroma_db", "chroma-db"})


def is_external_chroma_configured(settings: Any) -> bool:
    """Whether the configuration selects the external ChromaDB server.

    True iff ``CHROMADB_URL`` is set and ``VECTOR_STORAGE_TYPE`` is a chromadb
    synonym. The one predicate for that question, shared by the client
    factories (``faultmaven.infrastructure.chroma_client``) and check 7 below —
    an inline copy in a caller is a copy that can drift from this one. It lives
    HERE, not in the infrastructure module, so the dependency stays
    one-directional (infrastructure → config); the reverse import was a
    circular-import architecture violation.
    """
    db = settings.database
    vector_storage_type = (db.vector_storage_type or "").strip().lower()
    chromadb_url = (db.chromadb_url or "").strip()
    return bool(chromadb_url) and vector_storage_type in CHROMA_STORAGE_SYNONYMS


def named_redis_variable(settings: Any) -> Optional[str]:
    """The variable that names the Redis server, or ``None`` when none does.

    ``REDIS_URL`` unless it is blank, else ``REDIS_HOST`` unless it is blank.
    ``REDIS_PORT``, ``REDIS_DB`` and ``REDIS_PASSWORD`` name nothing.
    """
    for variable in ("REDIS_URL", "REDIS_HOST"):
        if (getattr(settings.database, variable.lower(), None) or "").strip():
            return variable
    return None


#: The query parameters redis-py reads whose value may hold an "@", with "ssl_*".
_FREE_TEXT_PARAMETERS = {"username", "password", "client_name"}


def bare_host(host: str) -> str:
    """``host``, or ``ValueError`` unless it is shaped like a name or an IP address."""
    if not re.fullmatch(r"[\w.:%-]+", host):
        raise ValueError("no host")
    if ":" in host or "%" in host:  # an IPv6 address, or one with a zone
        ipaddress.ip_address(host)
    return host


def named_host(url: str, host: Optional[str]) -> str:
    """``host``, which a client read from ``url``, if it is the host ``url`` names.

    Raises ``ValueError`` when there is none, and when an unescaped "/", "?" or
    "#" in a password ended the server part early: the client then read the user
    name as the host, and the "@" is in what follows.
    """
    parts = urlsplit(url)
    rest = parts.path + parts.fragment
    for parameter in parts.query.split("&"):
        name = parameter.partition("=")[0]
        free = name in _FREE_TEXT_PARAMETERS or name.startswith("ssl_")
        rest += name if free else parameter
    if not host or "@" in rest:
        raise ValueError("no host")
    return bare_host(host)


def server_text(scheme: str, host: str, port: int) -> str:
    """How any output states a server: from its parts alone."""
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def unreadable_url_refusal(variable: str, form: str) -> str:
    """:class:`StoreUnavailableError`'s ``text`` for a URL no client can use."""
    return (
        f"{variable} cannot be read as a server's address and options. Write it as "
        f'{form}, with any "/", "?", "#", "@" or "%" in a user name or password '
        "percent-encoded."
    )


def named_server_refusal(variable: str, server: str, settings: Any, reason: str) -> str:
    """:class:`StoreUnavailableError`'s ``text`` outside cloud, for a server
    ``variable`` names."""
    from faultmaven.config.presets import get_current_preset_name, get_preset

    name = get_current_preset_name()
    preset = get_preset(name) if name else None
    value = getattr(settings.database, variable.lower(), None)
    origin = ""
    if preset and value and preset.defaults.get(variable) == value:
        origin = f"CONFIG_PRESET={preset.name} sets {variable} when nothing else does. "
    # With the URL blank, a host still names a server.
    both = variable == "REDIS_URL" and (settings.database.redis_host or "").strip()
    blank = "REDIS_URL and REDIS_HOST" if both else variable
    return (
        f"{variable} names a {server} server that could not be used at startup "
        f"({reason}). Refusing to start on a local stand-in: what that server "
        "holds would be out of reach, and what is written meanwhile would be "
        f"lost. {origin}Start the server, or correct its settings or this "
        f"installation, or set {blank} blank to run on the local store."
    )


def _plain(obj: Any, name: str) -> str:
    """Return a str/SecretStr field's plain value, or '' if unset."""
    val = getattr(obj, name, None)
    if val is None:
        return ""
    getter = getattr(val, "get_secret_value", None)
    return getter() if callable(getter) else str(val)


def _storage_backend_name(settings: Any) -> str:
    """Return the configured storage backend as a plain lowercase name.

    ``StorageBackend`` is a ``(str, Enum)``, so ``str(member)`` yields
    ``'StorageBackend.S3'`` — matching on that is how both storage gates below
    were silently never firing. Read ``.value`` when present, and normalize so
    a plain-string override matches too.
    """
    backend = getattr(getattr(settings, "providers", None), "storage_backend", None)
    if backend is None:
        return ""
    return str(getattr(backend, "value", backend)).strip().lower()


def local_auth_refusal_text(settings: Any) -> Optional[str]:
    """This gate's text for its rule refusing local auth here, or None (#2705)."""
    if _cloud_without_oauth(settings):
        return (
            f"AUTH_MODE must be 'oauth' for cloud (got "
            f"'{_auth_mode_name(settings.auth)}'). Local auth bypasses "
            "authentication — invalid on a multi-tenant cloud deployment."
        )
    if _multi_tenant_outside_cloud(settings):
        from faultmaven.providers.tenancy.factory import MULTI_REQUIRES_CLOUD_MSG

        return MULTI_REQUIRES_CLOUD_MSG
    return None


def _check_cloud(settings: Any) -> List[str]:
    """Return the list of reasons the config is NOT a valid cloud deployment."""
    problems: List[str] = []
    auth = settings.auth
    db = settings.database
    security = settings.security

    # 1. Auth must be OAuth (RS256), not the local bypass.
    if _cloud_without_oauth(settings):
        problems.append(local_auth_refusal_text(settings))
    else:
        has_private = bool(_plain(security, "jwt_private_key")) or bool(
            getattr(security, "jwt_private_key_path", None)
        )
        has_public = bool(_plain(security, "jwt_public_key")) or bool(
            getattr(security, "jwt_public_key_path", None)
        )
        if not (has_private and has_public):
            problems.append(
                "OAuth (cloud) requires RS256 keys: set JWT_PRIVATE_KEY(_PATH) and "
                "JWT_PUBLIC_KEY(_PATH)."
            )

    # 2. Database must be PostgreSQL.
    if "postgresql" not in _plain(db, "database_url"):
        problems.append(
            "DATABASE_URL must be PostgreSQL for cloud (got a non-postgresql URL — "
            "likely the SQLite default). SQLite is single-writer and standalone-only."
        )

    # 3. A Redis server must be named. The session store is always
    # RedisSessionStore over the container's Redis client, real or FakeRedis;
    # no setting selects it. This refuses a cloud deployment that names no
    # server before composition; the client factory refuses one whose server
    # cannot be used.
    if named_redis_variable(settings) is None:
        problems.append(
            "Cloud requires a real Redis server: set REDIS_URL or REDIS_HOST. "
            "FakeRedis is ephemeral and standalone-only."
        )

    # 4. The hosted identity provider must be configured (ADR-015 D7). Cloud
    # sign-in is WorkOS AuthKit only — without it no user can log in, and the
    # deployment would sit dark while looking healthy. Hard requirement since
    # the WorkOS cutover (it shipped as a warning during rollout).
    missing = [
        env_name
        for env_name, field in (
            ("WORKOS_API_KEY", "workos_api_key"),
            ("WORKOS_CLIENT_ID", "workos_client_id"),
            ("WORKOS_REDIRECT_URI", "workos_redirect_uri"),
        )
        if not _plain(auth, field)
    ]
    if missing:
        problems.append(
            "Cloud requires the WorkOS AuthKit identity provider (ADR-015): set "
            f"{', '.join(missing)}. Without a hosted IdP no user can sign in to "
            "a cloud deployment (see faultmaven-enterprise-infra "
            "docs/operations/workos-sso-setup.md)."
        )

    # 5. Object storage, if selected, must be usable. The container builds the
    # storage backend fail-soft (evidence tools degrade rather than crash the
    # process), so a bucket-less STORAGE_BACKEND=s3 would otherwise boot and
    # only surface when a user tries to upload evidence.
    if _storage_backend_name(settings) == "s3" and not _plain(
        getattr(settings, "evidence_storage", None), "s3_bucket_name"
    ):
        problems.append(
            "STORAGE_BACKEND=s3 requires S3_BUCKET_NAME. Without it the "
            "storage backend cannot be built and evidence upload fails at "
            "request time instead of at boot."
        )

    # 6. No filesystem evidence storage in cloud. Filesystem storage is
    # single-node: replicas must share one RWX volume, making that volume a
    # single point of failure for all evidence I/O. This shipped as a warning
    # while the RWX deployment was still running; promoted to fatal once the
    # object-storage migration completed (infra#127), so the SPOF cannot be
    # reintroduced silently.
    if _storage_backend_name(settings) == "filesystem":
        problems.append(
            "STORAGE_BACKEND=filesystem on a cloud deployment. Filesystem "
            "storage is single-node: replicas must share one RWX volume, "
            "making that volume a single point of failure for all evidence "
            "I/O. Set STORAGE_BACKEND=s3 with S3_BUCKET_NAME."
        )

    # 7. Vectors must be the external ChromaDB server. A local PersistentClient
    # lives in one container filesystem: on a web replica that is per-replica
    # search state, and in a seeding Job it is durable-state corruption — the
    # Postgres rows land in the shared database while the vectors die with the
    # pod (#901). The client factories enforce the same refusal at build time
    # (ChromaUnavailableError) for the reachability case; this check catches
    # the pure-config case at the gate, with a config-level message. The
    # predicate is shared with the client factories (defined above) so the two
    # cannot drift on what "external ChromaDB" means (the #881 lesson).
    if not is_external_chroma_configured(settings):
        problems.append(
            "Cloud requires the external ChromaDB server: set CHROMADB_URL and "
            "VECTOR_STORAGE_TYPE=chromadb. A local PersistentClient writes "
            "vectors into a single container's filesystem — per-replica search "
            "results on web pods, silent vector loss in seeding jobs."
        )

    # Tenancy (TENANT_PROVIDER single/multi) is an INDEPENDENT axis — a cloud
    # deployment may serve a single organization (many users) or many isolated
    # tenants (SaaS). The gate validates cloud-native infra + real auth, not tenancy.
    return problems


def _check_standalone(settings: Any) -> List[str]:
    """Return non-fatal coherence warnings for a standalone deployment."""
    warnings: List[str] = []
    if _auth_mode_name(settings.auth) == "oauth":
        warnings.append(
            "AUTH_MODE=oauth with DEPLOYMENT_MODE=standalone is unusual. OAuth / "
            "multi-user is a cloud capability — set DEPLOYMENT_MODE=cloud, or AUTH_MODE=local."
        )
    return warnings


def _check_tenant_provider_coherent(settings: Any) -> None:
    """Fail closed unless a supported tenant provider is configured.

    Tenancy is config-selected in the core (ADR-010): ``single`` (the Standalone
    default) and ``multi`` are both in-core. ``multi`` requires
    ``DEPLOYMENT_MODE=cloud``: its isolation is PostgreSQL row-level security
    scoped by the per-request organization binding, and the cloud coherence
    checks (PostgreSQL, OAuth/RS256, Redis) are what guarantee that stack —
    ``multi`` outside cloud would run without those guarantees, so it is fatal.
    ``single`` is always valid; an unrecognized provider name is fatal.
    """
    # Lazy import: keep this module importable as early as possible at startup,
    # and reuse the factory's name coercion + constants so the gate and the
    # factory cannot diverge on the provider names or the cloud precondition.
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        BUILTIN_SINGLE,
        MULTI_REQUIRES_CLOUD_MSG,
        coerce_provider_name,
    )

    providers = getattr(settings, "providers", None)
    requested = coerce_provider_name(getattr(providers, "tenant_provider", None))
    if requested == BUILTIN_SINGLE:
        return

    if requested != BUILTIN_MULTI:
        raise DeploymentCoherenceError(
            f"TENANT_PROVIDER='{requested}' is not a recognized provider "
            f"(expected '{BUILTIN_SINGLE}' or '{BUILTIN_MULTI}')."
        )

    if _multi_tenant_outside_cloud(settings):
        raise DeploymentCoherenceError(MULTI_REQUIRES_CLOUD_MSG)


def require_deletion_record_store(settings: Any) -> None:
    """Refuse a multi-tenant API with no usable store for a delete's record (ADR-022).

    Not part of :func:`validate_deployment_coherence`, which the job runner
    shares: a job or an ``fm-*`` command writes no record.
    """
    from faultmaven.providers.tenancy.factory import BUILTIN_MULTI, coerce_provider_name

    tenancy = coerce_provider_name(settings.providers.tenant_provider)
    if tenancy == BUILTIN_MULTI and (wrong := settings.deletion_records.refusals()):
        raise DeploymentCoherenceError(
            "TENANT_PROVIDER=multi needs an object store outside the deployment for "
            f"the record of a delete: {'; '.join(wrong)}."
        )


def validate_deployment_coherence(settings: Any) -> None:
    """Raise :class:`DeploymentCoherenceError` if config contradicts ``DEPLOYMENT_MODE``.

    Cloud incoherence is fatal (fail fast at boot). Standalone incoherence is a
    warning only — the dangerous, asymmetric failure is a cloud deployment
    silently running as standalone, not the reverse. Call once at startup, as
    early as settings are available.
    """
    # Tenancy coherence is always fatal: 'multi' requires DEPLOYMENT_MODE=cloud,
    # and an unrecognized provider name fails closed.
    _check_tenant_provider_coherent(settings)

    if settings.is_cloud:
        problems = _check_cloud(settings)
        if problems:
            joined = "\n  - ".join(problems)
            raise DeploymentCoherenceError(
                "DEPLOYMENT_MODE=cloud is incoherent with the running configuration:\n  - "
                f"{joined}\n"
                "Fix the configuration (see docs/architecture/specifications/"
                "llm-configuration-design.md → Deployment Coherence Gate) or correct "
                "DEPLOYMENT_MODE."
            )
    else:
        for warning in _check_standalone(settings):
            logger.warning("Deployment coherence (standalone): %s", warning)
