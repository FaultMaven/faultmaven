"""Apply LLM configuration overrides from the database to the settings singleton.

Overrides stored in the ``config_overrides`` table take precedence over
environment variables. A row is stored under a ``STORABLE_KEYS`` key: each
role's pair, strict mode, a provider's API key. A stored pair key has three
states: absent (the environment applies), blank (unset, outranking the
environment: a blank provider follows chat, a blank model is the resolver's
choice) and a value. Any other stored key is retired: listed, removable,
never applied (#3436, R9).

One strict applier (``apply_stored_rows``) builds the settings a start, a
save, a reload and ``fm-llm-overrides`` judge (``candidate_settings``,
``refuse_candidate``): an invalid row refuses, never skips (R10). A reload
installs only the LLM settings, after the gates; a refused one keeps the
installed settings and is reported by ``reload_refusal`` (R11, #3054). A
failed read raises: it is never read as "no overrides" (#2987).
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import FrozenSet, Iterable, Mapping, Optional, Tuple

from faultmaven.config.settings import LLM_ROLES
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

# Redis key holding a monotonic counter that is bumped on every config write.
# Each replica records the version it has applied (``_last_applied_version``)
# and reloads when it observes a higher value — this is what makes a UI config
# change propagate to ALL cloud replicas, not just the one that served the
# write. Standalone never writes config (the PUT route 403s), so this is inert
# there. See ``watch_config_version`` and ``save_and_reload``.
CONFIG_VERSION_KEY = "faultmaven:llm_config:version"

# The config version this process has already applied. Process-local on purpose:
# it is the per-replica high-water mark compared against the shared Redis value.
_last_applied_version: Optional[int] = None

# The newest generation a reload has taken, and the newest one settled
# (installed or refused): a reload settles only when it is newer (#2320), so an
# older read returning late neither installs nor reports over a newer verdict,
# and a reload that fails blocks no other (#2987).
_reload_generation = 0
_settled_generation = 0


@dataclass(frozen=True)
class RefusedReload:
    """The stored configuration this replica refused at ``at``, still serving
    the previous one."""

    reason: str
    at: datetime


_reload_refusal: Optional[RefusedReload] = None

_API_KEY_FIELDS = {
    "anthropic_api_key",
    "openai_api_key",
    "fireworks_api_key",
    "groq_api_key",
    "gemini_api_key",
    "huggingface_api_key",
    "cohere_api_key",
    "openrouter_api_key",
    "azure_api_key",
}

#: The keys a row is stored under, each its settings field (#3436, R9).
STORABLE_KEYS = frozenset(
    {f"{role}_{half}" for role in LLM_ROLES for half in ("provider", "model")}
    | {"strict_provider_mode"}
    | _API_KEY_FIELDS
)


def retired_stored_keys(stored: Iterable[str]) -> list[str]:
    """The stored keys nothing applies: listed and removable, never invalid."""
    return sorted(set(stored) - STORABLE_KEYS)


def reset_closure(keys: Iterable[str], stored: Iterable[str]) -> list[str]:
    """*keys* plus the stored model of each role whose provider they reset: a
    model is its provider's."""
    paired = {
        f"{k[: -len('_provider')]}_model" for k in keys if k.endswith("_provider")
    }
    return sorted(set(keys) | (paired & set(stored)))


def reload_refusal() -> Optional[RefusedReload]:
    """The stored configuration this replica's last reload refused, or ``None``
    when that reload installed it. Process-local by design."""
    return _reload_refusal


async def get_config_source_map(is_cloud: bool) -> tuple[dict[str, str], list[str]]:
    """Return provenance per storable key ('admin-override' vs 'env-default')
    and the retired stored keys.

    A key is 'admin-override' when an explicit value is stored in the DB
    (cloud only); otherwise it's 'env-default' (.env / seed). Standalone has no
    DB overrides, so every key is 'env-default'. This lives in the config layer
    (not the API route) so the read of the infrastructure repository does not
    cross the API → infrastructure architecture boundary. Under cloud a failed
    read raises: an unread store is not one with no overrides (#2987).
    """
    db_overrides: dict[str, str] = {}
    if is_cloud:
        from faultmaven.infrastructure.persistence.llm_config_repository import (
            get_all_overrides,
        )

        db_overrides = await get_all_overrides()

    sources = {
        key: ("admin-override" if key in db_overrides else "env-default")
        for key in STORABLE_KEYS
    }
    return sources, retired_stored_keys(db_overrides)


def apply_stored_rows(llm, stored: Mapping[str, str]) -> None:
    """Apply the stored rows to *llm* in place, each through the settings'
    own validation (#3436, R10).

    Raises:
        LLMConfigurationRefused: a storable key whose value the settings
            refuse, naming the key and never the value (an API key's row).
    """
    from pydantic import ValidationError

    from faultmaven.config.llm_gates import LLMConfigurationRefused
    from faultmaven.config.settings import LLMSettings

    retired = retired_stored_keys(stored)
    if retired:
        logger.warning("Ignoring retired stored LLM settings: %s", retired)
    for key in sorted(STORABLE_KEYS & set(stored)):
        value = stored[key]
        if key.endswith("_provider") and (
            value.strip().upper() == "NOT_SET"
            or (key == "chat_provider" and not value.strip())
        ):
            raise LLMConfigurationRefused(f"The stored {key} names no provider.")
        try:
            LLMSettings.__pydantic_validator__.validate_assignment(llm, key, value)
        except ValidationError as e:
            reason = e.errors()[0]["msg"]
            # ``from None``: the error carries the value, an API key's included.
            raise LLMConfigurationRefused(
                f"The stored {key} is invalid: {reason}"
            ) from None


def candidate_settings(stored: Mapping[str, str], base=None):
    """Settings built from the environment with *stored* applied: whole when
    *base* is None, else *base* with only its LLM settings replaced (R11)."""
    from faultmaven.config.llm_gates import LLMConfigurationRefused
    from faultmaven.config.retired_llm_variables import RetiredLLMVariableError
    from faultmaven.config.settings import build_settings
    from faultmaven.models.exceptions import ConfigurationError

    try:
        fresh = build_settings()
    except ConfigurationError as e:
        # Its text can carry a value; a retired variable's names variables only.
        cause = e.__context__
        why = exception_log_name(cause or e)
        if isinstance(cause, RetiredLLMVariableError):
            why = str(cause)
        raise LLMConfigurationRefused(
            f"The environment's settings cannot be built: {why}"
        ) from None
    apply_stored_rows(fresh.llm, stored)
    return fresh if base is None else base.model_copy(update={"llm": fresh.llm})


def refuse_candidate(settings) -> None:
    """Refuse *settings* when startup's LLM gates would, judged on a registry
    of their own; skipped where startup skips them (``SKIP_SERVICE_CHECKS``).

    Raises:
        LLMConfigurationRefused: with the gate's reason.
    """
    from faultmaven.config.llm_gates import (
        LLMConfigurationRefused,
        refuse_unusable_llm_configuration,
    )
    from faultmaven.infrastructure.llm.providers.registry import ProviderRegistry

    if settings.server.skip_service_checks:
        return
    try:
        refuse_unusable_llm_configuration(settings, ProviderRegistry(settings))
    except (ValueError, RuntimeError) as e:
        raise LLMConfigurationRefused(str(e)) from e


async def apply_overrides_at_startup(
    settings,
) -> Tuple[Optional[int], FrozenSet[str]]:
    """Make *settings* final before composition reads them (cloud, #3434).

    Applies the stored overrides in place, nothing being served yet, and drops
    any registry built from the settings without them. Returns the shared
    config version read BEFORE the overrides, for ``watch_config_version``: a
    write landing while the rest of startup runs moves the version past it, so
    the watcher applies that write (``None`` when Redis did not answer); and
    the keys whose stored values were applied, for the routing line (#3450).
    """
    from faultmaven.infrastructure.llm.providers.registry import reset_registry
    from faultmaven.infrastructure.persistence.llm_config_repository import (
        get_all_overrides,
    )

    version: Optional[int] = None
    try:
        redis = await _get_redis()
        try:
            version = await _read_config_version(redis)
        finally:
            await _aclose(redis)
    except Exception as e:
        logger.warning(
            "Could not read the shared LLM config version at startup: %s",
            exception_log_name(e),
        )
    stored = await get_all_overrides()
    apply_stored_rows(settings.llm, stored)
    reset_registry()
    return version, frozenset(STORABLE_KEYS & set(stored))


def startup_refusal(stored: dict[str, str]) -> Optional[str]:
    """Why the next start would refuse *stored*, or ``None`` when it would not."""
    from faultmaven.config.llm_gates import LLMConfigurationRefused

    try:
        refuse_candidate(candidate_settings(stored))
    except LLMConfigurationRefused as refusal:
        return str(refusal)
    return None


async def reset_overrides(keys: list[str]) -> bool:
    """Delete stored overrides and have every running replica reload.

    The operator's way out of a stored configuration startup refuses
    (``fm-llm-overrides``), so this judges nothing: the command refuses to
    break a configuration that works, and lets a refused one be taken apart. Returns
    whether the replicas were told: without Redis the rows are gone and each
    running replica keeps its settings until it restarts.
    """
    from faultmaven.infrastructure.persistence.llm_config_repository import (
        delete_overrides,
    )

    await delete_overrides(keys)
    return await _bump_config_version(False, None)


async def reload_llm_config() -> Optional[str]:
    """Hot-reload the LLM settings from the stored rows. Returns why they were
    refused, ``None`` when installed; superseded, the newer reload's verdict.

    The candidate is the installed settings with only their LLM settings
    rebuilt (environment plus rows), judged by startup's gates (R11, #3054):
    an environment edited since the start reaches nothing else. A refused
    candidate leaves the installed settings and registry in place and is
    reported by ``reload_refusal`` (``llm_config_reload_applied`` on
    ``/admin/config/status``). A failed read raises and settles nothing
    (#2987). From the read on, no await: a reload settles only when newer than
    the last settled one (#2320). The registry re-initializes lazily.
    """
    from faultmaven.config.llm_gates import LLMConfigurationRefused
    from faultmaven.config.settings import get_settings, install_settings
    from faultmaven.infrastructure.llm.providers.registry import reset_registry
    from faultmaven.infrastructure.persistence.llm_config_repository import (
        get_all_overrides,
    )

    global _reload_generation, _settled_generation, _reload_refusal
    _reload_generation += 1
    generation = _reload_generation
    rows = await get_all_overrides()
    reason: Optional[str] = None
    try:
        candidate = candidate_settings(rows, base=get_settings())
        refuse_candidate(candidate)
    except LLMConfigurationRefused as refusal:
        reason = str(refusal)

    if generation <= _settled_generation:
        logger.debug("LLM config reload superseded by a newer reload")
        # The newer one's verdict is what serves: never "applied" over a refusal.
        return _reload_refusal.reason if _reload_refusal else None
    _settled_generation = generation
    if reason is not None:
        _reload_refusal = RefusedReload(reason, datetime.now(timezone.utc))
        logger.warning(
            "Refused to reload the LLM configuration; this replica keeps the "
            "installed one. GET /admin/config/status "
            "(llm_config_reload_applied) names why."
        )
        return reason
    _reload_refusal = None
    install_settings(candidate)
    reset_registry()
    # After the install: the model spec a role default comes from is the
    # installed settings' (#3450).
    from faultmaven.config.role_routing import describe_role_routing

    logger.info(
        "LLM configuration reloaded from overrides. LLM role routing: %s",
        describe_role_routing(candidate.llm, STORABLE_KEYS & set(rows)),
    )
    return None


async def _get_redis():
    """Return the SHARED async Redis client for config-version propagation.

    Uses the same cloud Redis the rest of the app uses (settings.database.redis_url).
    Lazy import keeps this module free of an infrastructure import at load time.

    Raises if no shared Redis is available. A per-process ``FakeRedis`` CANNOT
    propagate across replicas: accepting one would make ``save_and_reload`` bump
    a fake counter (no warning, change never reaches other pods) and
    ``watch_config_version`` poll fake state forever. Under cloud
    ``get_async_redis_client`` now raises rather than substitute one, so this
    sniff is defense in depth — it still fires on standalone, and it still
    catches a factory regression that lets the substitution through under cloud.
    """
    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.redis_client import (
        get_async_redis_client,
        is_fakeredis,
    )

    redis_url = getattr(get_settings().database, "redis_url", None)
    client = await get_async_redis_client(redis_url=redis_url)
    if is_fakeredis(client):
        raise RuntimeError(
            "config propagation requires a shared Redis, but the client resolved "
            "to an in-process FakeRedis (Redis unset or unreachable)"
        )
    return client


async def _read_config_version(redis) -> int:
    """Read the shared config version (0 if never written / key absent)."""
    raw = await redis.get(CONFIG_VERSION_KEY)
    return int(raw) if raw else 0


async def _aclose(redis) -> None:
    """Close a transient Redis client (best-effort; aclose preferred, close fallback)."""
    closer = getattr(redis, "aclose", None) or getattr(redis, "close", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:  # pragma: no cover - close failures are not actionable
        pass


def _refuse_what_an_api_write_would_not(reset: Iterable[str]):
    """The API write's check: each of *reset* is stored, startup would accept
    what the write leaves (stored rows outrank the environment, so a refused
    configuration once stored stops every later start, and the dashboard that
    could undo it, #3434), and the write adds no unlisted (provider, model) on
    a closed catalogue to what the roles run (R8), judged on the settings
    before and after it, so a chat switch that strands a following role's
    model is refused while a running unlisted model blocks nothing."""
    from faultmaven.config.llm_gates import LLMConfigurationRefused
    from faultmaven.config.role_routing import describe_unlisted, unlisted_models

    def check(before: dict[str, str], after: dict[str, str]) -> None:
        missing = sorted(set(reset) - set(before))
        if missing:
            raise LLMConfigurationRefused(f"Not stored: {', '.join(missing)}.")
        candidate = candidate_settings(after)
        refuse_candidate(candidate)
        try:
            was = unlisted_models(candidate_settings(before).llm)
        except LLMConfigurationRefused:
            was = {}
        added = {
            k: r for k, r in unlisted_models(candidate.llm).items() if k not in was
        }
        if added:
            raise LLMConfigurationRefused(
                "Not in the provider's list in the model spec file: "
                + "; ".join(describe_unlisted(p, m, r) for (p, m), r in added.items())
                + ". Choose a listed model, or list it in an operator spec file "
                "(LLM_MODEL_SPEC_FILE)."
            )

    return check


async def save_and_reload(
    overrides: dict[str, str],
    reset: Iterable[str] = (),
    user_id: str | None = None,
) -> tuple[Optional[str], list[str]]:
    """Store *overrides* and remove *reset* (each with its role's stored model,
    ``reset_closure``) in one judged write, then hot-reload. Returns why this
    replica refused the stored configuration (``None`` when applied) and the
    keys removed.

    This is the single entry point for config writes — API routes should
    call this instead of importing the repository directly.

    A write ``_refuse_what_an_api_write_would_not`` refuses raises
    ``LLMConfigurationRefused`` and stores and removes nothing.

    Once the write lands, the shared Redis config version is bumped so every
    OTHER cloud replica's watcher (``watch_config_version``) observes the change
    and reloads too, even when the local reload raises or the save is
    cancelled: the stored value is the configuration, the bump is shielded, and
    the reload's error is re-raised after it (#2987). The bump is best-effort:
    if Redis is unreachable the other replicas lag until their next restart,
    and, when the local reload failed too, so does this one; both are logged
    as a warning.
    """
    from faultmaven.infrastructure.persistence.llm_config_repository import (
        set_overrides,
    )

    mark = _last_applied_version
    remove = reset_closure(reset, STORABLE_KEYS)
    before = await set_overrides(
        overrides,
        user_id=user_id,
        check=_refuse_what_an_api_write_would_not(reset),
        remove=remove,
    )
    removed = sorted(set(remove) & set(before) - set(overrides))
    refusal: Optional[str] = None
    reloaded = False
    try:
        refusal = await reload_llm_config()
        reloaded = refusal is None
    finally:
        await asyncio.shield(_bump_config_version(reloaded, mark))
    return refusal, removed


async def _bump_config_version(reloaded: bool, mark: Optional[int]) -> bool:
    """Bump the shared config version so the other replicas reload. Returns
    whether the bump landed.

    Records the new value locally only when this replica's reload succeeded
    and the new value is exactly one above ``mark``, the version this replica
    held before the save, so THIS replica's watcher does not redundantly
    reload. Otherwise the mark stays, and the watcher reloads: a failed reload
    is retried, and another replica's write that bumped in between is applied.
    The client is transient (config writes are rare) and closed after use so
    it does not leak a connection pool — unlike the watcher's long-lived
    client.
    """
    global _last_applied_version
    try:
        redis = await _get_redis()
        try:
            version = int(await redis.incr(CONFIG_VERSION_KEY))
        finally:
            await _aclose(redis)
        if reloaded and mark is not None and version == mark + 1:
            _last_applied_version = version
        return True
    except Exception as e:
        logger.warning(
            "Saved config but could not bump the shared config version; other "
            "replicas may serve stale config until restart%s: %s",
            (
                ""
                if reloaded
                else ", and this replica kept its previous settings too, until "
                "the next config write or restart"
            ),
            exception_log_name(e),
        )
        return False


async def watch_config_version(
    poll_interval: float = 10.0, applied_version: Optional[int] = None
) -> None:
    """Background task (cloud, per replica): reload when config changes elsewhere.

    A UI config write hot-reloads only the replica that served it. This watcher
    closes that gap: it seeds the per-replica high-water mark with
    ``applied_version``, the version startup read before its overrides
    (``apply_overrides_at_startup``), then polls; without one, what this
    replica applied is unknown, and the first poll reloads; when the shared version exceeds what this replica has
    applied, it reloads from the DB. Cancelled on shutdown.

    Best-effort: if Redis cannot be reached at startup the watcher exits (logged)
    rather than spinning — this replica keeps its startup-applied config.
    """
    global _last_applied_version
    try:
        redis = await _get_redis()
        _last_applied_version = applied_version
    except Exception as e:
        logger.warning(
            "LLM config watcher could not reach Redis; runtime config changes "
            "will not propagate to this replica until restart: %s",
            exception_log_name(e),
        )
        return

    logger.info(
        "LLM config watcher started (version=%s, every %ss)",
        _last_applied_version,
        poll_interval,
    )
    while True:
        await asyncio.sleep(poll_interval)
        try:
            current = await _read_config_version(redis)
            if _last_applied_version is None or current > _last_applied_version:
                logger.info(
                    "Detected LLM config change (v%s → v%s); reloading",
                    _last_applied_version,
                    current,
                )
                # Advance the high-water mark only AFTER the reload returns: a
                # failed read (raises) leaves it unchanged so the next poll
                # retries; a refusal is a verdict on that version, reported, not
                # re-judged every poll. The tradeoff is a benign, self-correcting
                # race — if a local save_and_reload bumps the mark during the
                # await above, we overwrite it with the older `current`; the next
                # poll simply sees the newer version and reloads once more
                # (reload is idempotent).
                # Not worth a lock on a 10s best-effort path.
                await reload_llm_config()
                _last_applied_version = current
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "LLM config watch poll failed (will retry): %s", exception_log_name(e)
            )
