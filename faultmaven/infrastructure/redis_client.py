"""
Redis client configuration for FaultMaven.

Provides a single factory function that returns a client of the Redis server
the settings name, or FakeRedis when they name none. All subsystems receive
the same async Redis interface — no dual code paths needed.

Configuration is read from the unified settings system (faultmaven.config.settings).
"""

import asyncio
import contextlib
import logging
import threading
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from faultmaven.config.deployment_coherence import (
    StoreUnavailableError,
    bare_host,
    named_host,
    named_server_refusal,
    server_text,
    unreadable_url_refusal,
)
from faultmaven.utils.exception_name import exception_log_name

# Conditional Redis import — the redis package is installed for cloud; standalone uses FakeRedis
try:
    import redis.asyncio as redis

    REDIS_AVAILABLE = True
except ImportError:
    redis = None
    REDIS_AVAILABLE = False

logger = logging.getLogger(__name__)

# The in-process FakeRedis: one server holds the data for the whole process, and
# each running event loop gets its own client on it (see get_fakeredis_client).
_fakeredis_server = None
_fakeredis_clients: dict = {}
_fakeredis_lock = threading.Lock()


class RedisUnavailableError(StoreUnavailableError):
    """Raised when the Redis server the settings name is unusable, and under
    cloud when they name none."""


def fakeredis_or_fail(reason: str):
    """Return the in-process FakeRedis, or refuse to run under cloud.

    For a process whose settings ask for no Redis server; one they name and
    that is unusable is refused in every mode (:func:`_refusal`).

    The client returned is the running event loop's (see
    :func:`get_fakeredis_client`).

    FakeRedis lives in ONE process. Under ``DEPLOYMENT_MODE=cloud`` the Redis
    store holds deployment-wide state — sessions, token revocation, rate limits,
    request deduplication and idempotency — so substituting an in-process
    stand-in degrades every one of them to per-replica: a revoked token stays
    valid on the other pods, a rate limit is multiplied by the replica count.
    Nothing surfaces the substitution at request time, so cloud fails the boot
    instead of serving a silently weakened deployment.
    """
    from faultmaven.config.settings import get_settings

    if get_settings().is_cloud:
        raise _refusal({}, reason)
    return get_fakeredis_client()


def _refusal(config: dict, reason: str) -> RedisUnavailableError:
    """The refusal to run without a usable Redis server; ``config`` is the one tried."""
    from faultmaven.config.settings import get_settings

    settings = get_settings()
    if config and REDIS_AVAILABLE:
        reason = f"{_server_text(config)}: {reason}"
    if settings.is_cloud:
        return RedisUnavailableError(
            f"Redis is required under DEPLOYMENT_MODE=cloud but is unusable: {reason}. "
            "Refusing to fall back to in-process FakeRedis — sessions, token "
            "revocation and rate limits would silently degrade to per-replica state. "
            "Check REDIS_URL / REDIS_HOST / REDIS_PORT / REDIS_DB / REDIS_PASSWORD."
        )
    variable = "REDIS_URL" if config["url"] else "REDIS_HOST"
    return RedisUnavailableError(
        named_server_refusal(variable, "Redis", settings, reason)
    )


def _server_text(config: dict) -> str:
    """The server redis-py dials for ``config``: scheme, host, port and database number.

    Raises :class:`RedisUnavailableError` for a URL that names no host, where
    redis-py would dial its own default, and for one whose port or options it
    refuses, some of them only when it builds a connection.
    """
    url = config["url"]
    if not url:
        return server_text("redis", config["host"], config["port"]) + f"/{config['db']}"
    from redis.asyncio.connection import ConnectionPool

    try:
        pool = ConnectionPool.from_url(url)
        pool.make_connection()
        read = pool.connection_kwargs
        scheme = urlsplit(url).scheme
        if scheme == "unix" and read.get("path"):
            return "unix:// socket"
        host = named_host(url, read.get("host"))
        return (
            server_text(scheme, host, int(read.get("port", 6379)))
            + f"/{read.get('db', 0)}"
        )
    except Exception:  # redis-py has no one class for an option it refuses
        raise RedisUnavailableError(
            unreadable_url_refusal("REDIS_URL", "redis://host:port/db")
        ) from None


def is_fakeredis(client) -> bool:
    """Whether a client is the in-process FakeRedis stand-in, not a real Redis.

    The one predicate for that question — an inline copy in a caller is a copy
    that can drift from this one.
    """
    return type(client).__module__.startswith("fakeredis")


def get_fakeredis_client():
    """Return the running event loop's client on the process's in-process Redis.

    One ``FakeServer`` holds the data for the whole process, so sessions, tokens
    and rate limits are visible across the application, exactly like a real
    Redis server. Within one event loop every subsystem gets the same client.

    The client is per loop because its connections are not shareable across
    loops. Each pooled connection owns an ``asyncio.Queue``, bound to the first
    loop that awaits a read on it; under hiredis, every pool checkout does such a
    read. One client shared by the process therefore handed every later loop
    connections that raise "bound to a different event loop" (#2241). A
    process runs several loops whenever more than one ``TestClient`` or
    ``asyncio.run`` drives it.

    A closed loop's client is dropped on the next call, and its connections'
    sockets are closed, so the server lets go of them and of the loop they are
    bound to. A loop that is never closed keeps its client until a reset.

    A call with no running loop gets a client of its own on the same server,
    uncached, since there is no loop to cache it under: it is shared with no
    other caller, and binds to whichever loop first reads on it. No production
    caller makes one.
    """
    import fakeredis
    import fakeredis.aioredis as fakeredis_aio

    global _fakeredis_server
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    with _fakeredis_lock:
        if _fakeredis_server is None:
            _fakeredis_server = fakeredis.FakeServer()
            # The server creates a database on first access, unlocked; every
            # client here uses database 0, so it exists before any of them.
            _fakeredis_server.dbs[0]
            logger.info("✅ Redis client: FakeRedis (in-process, local deployment)")
        for closed in [held for held in _fakeredis_clients if held.is_closed()]:
            _release_sockets(_fakeredis_clients.pop(closed))

        client = _fakeredis_clients.get(loop) if loop is not None else None
        if client is None:
            client = fakeredis_aio.FakeRedis(
                server=_fakeredis_server, decode_responses=True
            )
            if loop is not None:
                _fakeredis_clients[loop] = client
        return client


def _release_sockets(client) -> None:
    """Close the fake sockets of a client whose event loop has closed.

    fakeredis registers each connection's socket on its server, and only the
    socket's ``close()`` takes it off; the async ``disconnect()`` does not.
    Each socket's response queue is bound to the loop that read on it, so a
    socket left registered keeps that loop alive. A closed loop can no longer
    run the client's ``aclose()``, so its sockets are closed directly.
    """
    pool = client.connection_pool
    for connection in [*pool._available_connections, *pool._in_use_connections]:
        sock = getattr(connection, "_sock", None)
        if sock is not None:
            connection._sock = None
            # A socket fakeredis already closed is off the server; cleaning up
            # after a loop must never fail the caller asking for a client.
            with contextlib.suppress(AttributeError, ValueError):
                sock.close()


def reset_fakeredis_client():
    """Discard the in-process Redis and its clients. For testing only.

    The next :func:`get_fakeredis_client` starts an empty server.
    """
    global _fakeredis_server
    with _fakeredis_lock:
        _fakeredis_server = None
        _fakeredis_clients.clear()


class RedisClientFactory:
    """Factory for creating configured Redis clients.

    Returns real Redis when a server is named, else FakeRedis.
    """

    @staticmethod
    def create_client(
        redis_url: Optional[str] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        password: Optional[str] = None,
        db: Optional[int] = None,
        **kwargs,
    ):
        """Create a Redis client with proper configuration.

        When a server is named: a real ``redis.asyncio.Redis`` client, or
        :class:`RedisUnavailableError` when it cannot be built.
        When none is named: a FakeRedis client (full Redis API, in-process),
        which cloud refuses (see :func:`fakeredis_or_fail`).

        This is the single construction path: pool sizing, socket timeouts and
        both refusals live here only, and :func:`get_async_redis_client`
        delegates to it rather than repeating them.

        Args:
            redis_url: Complete Redis URL (takes precedence)
            host: Redis host
            port: Redis port
            password: Redis password
            db: Redis logical database number
            **kwargs: Additional Redis client parameters

        Returns:
            Configured async Redis-compatible client
        """
        config = RedisClientFactory._build_config(redis_url, host, port, password, db)

        # Nothing to connect to. Checked here, on the shared construction path,
        # so both entry points answer identically.
        if not config["url"] and not config["host"]:
            return fakeredis_or_fail("no Redis URL or host is configured")
        if not REDIS_AVAILABLE or redis is None:
            raise _refusal(config, "the redis package is not installed")
        server = _server_text(config)

        # Add connection pool settings for better performance
        pool_kwargs = {
            "max_connections": kwargs.pop("max_connections", 20),
            "socket_connect_timeout": kwargs.pop("socket_connect_timeout", 5),
            "socket_timeout": kwargs.pop("socket_timeout", 10),
        }

        try:
            if config["url"]:
                client = redis.from_url(
                    config["url"], decode_responses=True, **pool_kwargs, **kwargs
                )
                logger.info(f"Redis client created from URL: {server}")
            else:
                client = redis.Redis(
                    host=config["host"],
                    port=config["port"],
                    password=config["password"],
                    db=config["db"],
                    decode_responses=True,
                    **pool_kwargs,
                    **kwargs,
                )
                logger.info(
                    f"Redis client created: {server} "
                    f"(auth: {'yes' if config['password'] else 'no'})"
                )

            return client

        except Exception as e:
            reason = f"client construction failed: {exception_log_name(e)}"
            raise _refusal(config, reason) from None

    @staticmethod
    def _build_config(
        redis_url: Optional[str],
        host: Optional[str],
        port: Optional[int],
        password: Optional[str],
        db: Optional[int] = None,
    ) -> dict:
        """Build Redis configuration from various sources.

        The single source of truth for connection parameters — both the sync
        factory and the async entry point resolve through it, so they cannot
        drift into authenticating differently.

        Resolution order:
        1. The explicit ``redis_url`` argument
        2. ``settings.database.redis_url``
        3. The explicit discrete arguments (host/port/password/db)
        4. The ``settings.database`` discrete fields

        A URL wins wholesale: it already carries host, port, password and
        database, so the discrete fields are left unset — and an explicit
        ``db`` or ``password`` argument is ignored whenever a URL wins,
        including when the URL came from settings and the discrete arguments
        were the explicit ones.

        Raises :class:`RedisUnavailableError` for a host that is more than a
        host name or an IP address: a URL typed there may hold a password.
        """
        empty = {"host": None, "port": None, "password": None, "db": None}

        if url := (redis_url or "").strip():
            return {"url": url, **empty}

        from faultmaven.config.settings import get_settings

        settings = get_settings()
        db_config = settings.database

        if url := (db_config.redis_url or "").strip():
            return {"url": url, **empty}

        config = {
            "url": None,
            "host": (host or db_config.redis_host or "").strip(),
            "port": port or db_config.redis_port,
            "password": password
            or (
                db_config.redis_password.get_secret_value()
                if db_config.redis_password is not None
                else None
            ),
            # `db or ...` would swallow an explicit 0 — the default database.
            "db": db_config.redis_db if db is None else db,
        }
        try:
            if config["host"]:
                bare_host(config["host"])
        except ValueError:
            raise RedisUnavailableError(
                "REDIS_HOST is not a host name or an IP address alone. Write only "
                "that in it, with REDIS_PORT, REDIS_DB and REDIS_PASSWORD beside it, "
                "or the whole address in REDIS_URL."
            ) from None
        logger.debug(
            f"Built Redis config from settings: {config['host']}:{config['port']}"
            f"/{config['db']} (auth: {'yes' if config['password'] else 'no'})"
        )

        return config

    @staticmethod
    async def test_connection(client) -> bool:
        """Test Redis connection health."""
        try:
            response = await client.ping()
            if response:
                logger.info("✅ Redis connection test successful")
                return True
            else:
                logger.error("❌ Redis ping returned False")
                return False
        except Exception as e:
            logger.error(f"❌ Redis connection test failed: {exception_log_name(e)}")
            return False


def create_redis_client(**kwargs):
    """Convenience function to create a Redis client.

    See :meth:`RedisClientFactory.create_client`.
    """
    return RedisClientFactory.create_client(**kwargs)


def resolve_redis_client(request, injected=None, redis_url: Optional[str] = None):
    """Resolve a working Redis client for request-path middleware.

    Starlette middleware is constructed at import time, before the lifespan
    startup creates Redis — so the client cannot be captured in ``__init__``.
    This resolves it lazily on the first request, in priority order:

    1. ``injected`` — an explicitly provided client (used by tests).
    2. ``app.state.redis_client`` — the single source of truth wired by the
       lifespan composition root (real Redis in cloud, FakeRedis in standalone).
    3. The central factory as a last resort (:func:`create_redis_client`).

    Returns a usable client (never None), so callers do not need to
    re-implement the fallback ladder.
    """
    if injected is not None:
        return injected
    client = getattr(request.app.state, "redis_client", None)
    if client is None:
        client = create_redis_client(redis_url=redis_url)
    return client


async def get_async_redis_client(
    redis_url: Optional[str] = None, *, on_built: Optional[Callable[[Any], Any]] = None
) -> object:
    """Create an async Redis client and prove it answers before handing it out.

    This is the primary entry point for the DI container. Construction is
    delegated to :meth:`RedisClientFactory.create_client` — one path resolves
    URL/host/port/password/db, sizes the pool and bounds the socket timeouts,
    so the two entry points cannot drift into connecting differently. What this
    adds is the liveness check: a client that cannot ping is not a working
    client, and its pool is released rather than leaked.

    A named server that cannot be used raises :class:`RedisUnavailableError`
    in every deployment mode (#3582).

    ``on_built`` is handed a real client as soon as it is built, before the
    ping awaits anything: its owner records it there, so a cancellation during
    the ping strands nothing. That owner then closes a client that did not
    answer; without one, it is closed here.
    """
    client = RedisClientFactory.create_client(redis_url=redis_url)
    if is_fakeredis(client):
        # No server is named, and the deployment is not cloud.
        return client
    if on_built is not None:
        on_built(client)

    try:
        await client.ping()
    except Exception as e:
        if on_built is None:
            try:
                await client.aclose()
            except Exception:  # pragma: no cover - close failures are not actionable
                pass
        config = RedisClientFactory._build_config(redis_url, None, None, None)
        raise _refusal(config, exception_log_name(e)) from None

    logger.info("✅ Redis connection verified (ping OK)")
    return client


async def validate_redis_connection(client) -> None:
    """Validate Redis connection and log results.

    Raises:
        ConnectionError: If Redis is not accessible
    """
    is_healthy = await RedisClientFactory.test_connection(client)
    if not is_healthy:
        raise ConnectionError("Redis connection validation failed")


# K8s-specific helper (kept for backward compatibility)
def create_k8s_redis_client():
    """Create Redis client configured for K8s cluster."""
    return create_redis_client()
