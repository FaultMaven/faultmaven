"""Tests for the central Redis client factory.

Two guarantees are pinned here:

1. **Credentials reach the client.** Both the sync factory and the async entry
   point resolve host/port/password/db through one config builder, so a
   password-protected Redis is actually authenticated against. The async path
   used to construct ``redis.Redis(host=..., port=...)`` with no password and no
   db, which authenticated anonymously and then fell back to FakeRedis.

2. **A named server that is unusable is refused in every deployment mode**
   (#3582). FakeRedis is for settings that name none, and under cloud, where the
   Redis store is deployment-wide, not even for those.

3. **The FakeRedis stand-in never crosses event loops.** Its connections are
   bound to the loop that first reads on them, so each loop gets its own client
   on one shared server: the data is the process's, the connections the loop's
   (#2241).

Settings are REAL ``FaultMavenSettings``/``DatabaseSettings`` — a stand-in with
a hand-written ``is_cloud`` or plain-string password would let a dead gate pass.
"""

import asyncio
import gc
import logging
import re
import traceback
import weakref

import pytest

import faultmaven.infrastructure.redis_client as rc
from faultmaven.config.deployment_coherence import named_redis_variable
from faultmaven.config.settings import (
    DatabaseSettings,
    DeploymentMode,
    FaultMavenSettings,
)
from faultmaven.infrastructure.redis_client import (
    RedisClientFactory,
    RedisUnavailableError,
    get_async_redis_client,
    is_fakeredis,
)

# The credential tests below are data-leakage tests (a password reaching a log or
# a boot-refusal message), so this module carries the security marker too.
pytestmark = [pytest.mark.unit, pytest.mark.security]


# --------------------------------------------------------------------------- #
# Fixtures / doubles
# --------------------------------------------------------------------------- #


class _FakeClient:
    """Stand-in for redis.asyncio.Redis — answers ping, records being closed."""

    def __init__(self, ping_error=None):
        self._ping_error = ping_error
        self.closed = False

    async def ping(self):
        if self._ping_error is not None:
            raise self._ping_error
        return True

    async def aclose(self):
        self.closed = True


class _FakeRedisModule:
    """Stand-in for the ``redis.asyncio`` module, capturing constructor kwargs."""

    def __init__(self, ping_error=None, construct_error=None):
        self.redis_kwargs = []
        self.from_url_calls = []
        self.clients = []
        self._ping_error = ping_error
        self._construct_error = construct_error

    def _client(self):
        client = _FakeClient(self._ping_error)
        self.clients.append(client)
        return client

    def Redis(self, **kwargs):  # noqa: N802 - mirrors the redis API
        if self._construct_error is not None:
            raise self._construct_error
        self.redis_kwargs.append(kwargs)
        return self._client()

    def from_url(self, url, **kwargs):
        if self._construct_error is not None:
            raise self._construct_error
        self.from_url_calls.append((url, kwargs))
        return self._client()


def _settings(
    *,
    cloud: bool = False,
    redis_url=None,
    redis_host="redis.internal",
    redis_port=6379,
    redis_db=0,
    redis_password=None,
) -> FaultMavenSettings:
    """A real settings object with an explicitly-pinned database section.

    Values are passed as init kwargs so ambient REDIS_* env vars cannot leak in.
    """
    settings = FaultMavenSettings(_env_file=None)
    settings.deployment_mode = (
        DeploymentMode.CLOUD if cloud else DeploymentMode.STANDALONE
    )
    settings.database = DatabaseSettings(
        _env_file=None,
        redis_url=redis_url,
        redis_host=redis_host,
        redis_port=redis_port,
        redis_db=redis_db,
        redis_password=redis_password,
    )
    return settings


@pytest.fixture
def use_settings(monkeypatch):
    """Install a real settings object as what the factory's get_settings returns."""

    def _install(**kwargs):
        settings = _settings(**kwargs)
        monkeypatch.setattr("faultmaven.config.settings.get_settings", lambda: settings)
        return settings

    return _install


@pytest.fixture
def fake_redis_module(monkeypatch):
    """Install a fake ``redis.asyncio`` module and return the installer."""

    def _install(**kwargs):
        module = _FakeRedisModule(**kwargs)
        monkeypatch.setattr(rc, "redis", module)
        monkeypatch.setattr(rc, "REDIS_AVAILABLE", True)
        return module

    return _install


@pytest.fixture(autouse=True)
def _reset_fakeredis_singleton():
    rc.reset_fakeredis_client()
    yield
    rc.reset_fakeredis_client()


# --------------------------------------------------------------------------- #
# Credentials reach the async client
# --------------------------------------------------------------------------- #


async def test_async_client_gets_password_and_db_from_settings(
    use_settings, fake_redis_module
):
    """The regression: the async client must authenticate and select the db."""
    use_settings(
        redis_host="redis.internal",
        redis_port=6380,
        redis_db=3,
        redis_password="s3cr3t",
    )
    module = fake_redis_module()

    client = await get_async_redis_client()

    assert not is_fakeredis(client)
    assert len(module.redis_kwargs) == 1
    kwargs = module.redis_kwargs[0]
    assert kwargs["host"] == "redis.internal"
    assert kwargs["port"] == 6380
    assert kwargs["password"] == "s3cr3t"
    assert kwargs["db"] == 3


async def test_async_client_reports_auth_state_without_leaking_password(
    use_settings, fake_redis_module, caplog
):
    """The success log states auth yes/no, like the sync path — never the secret."""
    use_settings(redis_password="s3cr3t")
    fake_redis_module()

    with caplog.at_level(logging.INFO, logger=rc.logger.name):
        await get_async_redis_client()

    messages = [r.getMessage() for r in caplog.records]
    assert any("auth: yes" in m for m in messages), messages
    assert not any("s3cr3t" in m for m in messages), messages


async def test_async_client_reports_no_auth_when_password_unset(
    use_settings, fake_redis_module, caplog
):
    use_settings(redis_password=None)
    fake_redis_module()

    with caplog.at_level(logging.INFO, logger=rc.logger.name):
        await get_async_redis_client()

    assert any("auth: no" in r.getMessage() for r in caplog.records)


async def test_async_explicit_url_argument_overrides_settings(
    use_settings, fake_redis_module
):
    use_settings(redis_host="from-settings", redis_password="s3cr3t")
    module = fake_redis_module()

    await get_async_redis_client(redis_url="redis://:other@explicit:6379/9")

    assert module.redis_kwargs == []
    assert module.from_url_calls[0][0] == "redis://:other@explicit:6379/9"


async def test_async_settings_url_takes_precedence_over_discrete_fields(
    use_settings, fake_redis_module
):
    """REDIS_URL carries host/port/password/db itself, so it wins wholesale."""
    use_settings(
        redis_url="redis://:urlpw@urlhost:6381/7",
        redis_host="discrete-host",
        redis_password="discrete-pw",
    )
    module = fake_redis_module()

    await get_async_redis_client()

    assert module.redis_kwargs == []
    assert module.from_url_calls[0][0] == "redis://:urlpw@urlhost:6381/7"


# --------------------------------------------------------------------------- #
# Credentials reach the sync client
# --------------------------------------------------------------------------- #


def test_sync_client_gets_password_and_db_from_settings(
    use_settings, fake_redis_module
):
    use_settings(redis_host="redis.internal", redis_db=4, redis_password="s3cr3t")
    module = fake_redis_module()

    RedisClientFactory.create_client()

    kwargs = module.redis_kwargs[0]
    assert kwargs["password"] == "s3cr3t"
    assert kwargs["db"] == 4


def test_sync_explicit_args_override_settings(use_settings, fake_redis_module):
    use_settings(
        redis_host="from-settings",
        redis_port=6379,
        redis_db=4,
        redis_password="settings-pw",
    )
    module = fake_redis_module()

    RedisClientFactory.create_client(
        host="explicit", port=6390, password="explicit-pw", db=11
    )

    kwargs = module.redis_kwargs[0]
    assert kwargs["host"] == "explicit"
    assert kwargs["port"] == 6390
    assert kwargs["password"] == "explicit-pw"
    assert kwargs["db"] == 11


def test_explicit_db_zero_is_not_swallowed(use_settings, fake_redis_module):
    """``db or settings`` would silently reroute an explicit db=0 to db=7."""
    use_settings(redis_db=7)
    module = fake_redis_module()

    RedisClientFactory.create_client(db=0)

    assert module.redis_kwargs[0]["db"] == 0


# --------------------------------------------------------------------------- #
# A named server that is unusable is refused; no server named is FakeRedis,
# which cloud refuses
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize("failing", ["ping_error", "construct_error"])
@pytest.mark.parametrize(
    ("config", "address"),
    [
        ({"redis_url": "rediss://:hunter2@cache/2"}, "rediss://cache:6379/2"),
        ({"redis_host": "cache", "redis_db": 7}, "redis://cache:6379/7"),
        ({"redis_host": "::1", "redis_port": 6380}, "redis://[::1]:6380/0"),
    ],
)
async def test_every_refusal_of_a_named_server_states_its_address(
    use_settings, fake_redis_module, cloud, failing, config, address
):
    use_settings(**{"cloud": cloud, "redis_db": 0, **config})
    fake_redis_module(**{failing: ConnectionError("hunter2")})

    with pytest.raises(RedisUnavailableError) as refused:
        await get_async_redis_client()

    why = "client construction failed: " if failing == "construct_error" else ""
    tried = f"{address}: {why}ConnectionError"
    said = str(refused.value)
    assert (f"unusable: {tried}." if cloud else f"startup ({tried}).") in said
    assert "hunter2" not in said


_OUT_OF_REACH = (
    " Refusing to start on a local stand-in: what that server holds would be out "
    "of reach, and what is written meanwhile would be lost."
)


@pytest.mark.parametrize(
    ("redis_url", "redis_host", "variable", "blank"),
    [
        ("redis://redis.internal:6379/0", "", "REDIS_URL", "REDIS_URL"),
        (None, "redis.internal", "REDIS_HOST", "REDIS_HOST"),
        (
            "redis://redis.internal:6379/0",
            "redis.internal",
            "REDIS_URL",
            "REDIS_URL and REDIS_HOST",
        ),
    ],
)
async def test_a_named_server_that_does_not_answer_is_refused_on_standalone(
    use_settings, fake_redis_module, redis_url, redis_host, variable, blank
):
    use_settings(redis_url=redis_url, redis_host=redis_host)
    fake_redis_module(ping_error=ConnectionError("connection refused"))

    with pytest.raises(RedisUnavailableError) as refused:
        await get_async_redis_client()

    said = (
        f"{variable} names a Redis server that could not be used at startup "
        "({reason})." + _OUT_OF_REACH + " Start the server, or correct its settings or "
        f"this installation, or set {blank} blank to run on the local store."
    )
    # The class, never the exception's text, so a log line may hold it whole.
    assert str(refused.value) == said.format(
        reason="redis://redis.internal:6379/0: ConnectionError"
    )
    assert refused.value.logged == str(refused.value)


@pytest.mark.parametrize("credential", ["", ":hunter2@"])
async def test_a_server_that_rejects_the_password_is_refused_as_unusable(
    use_settings, credential
):
    """It answered: a loopback server that requires a password it is not given."""

    async def _refuse_each_command(reader, writer):
        while sent := await reader.read(4096):
            for command in re.findall(rb"\*\d+\r\n\$\d+\r\n(\w+)", sent):
                auth = command.upper() == b"AUTH"
                writer.write(b"-WRONGPASS bad\r\n" if auth else b"-NOAUTH none\r\n")
        writer.close()

    server = await asyncio.start_server(_refuse_each_command, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    use_settings(redis_url=f"redis://{credential}127.0.0.1:{port}/0")

    async with server:
        with pytest.raises(RedisUnavailableError) as refused:
            await get_async_redis_client()

    said = str(refused.value)
    assert said.startswith(
        "REDIS_URL names a Redis server that could not be used at startup "
        f"(redis://127.0.0.1:{port}/0: AuthenticationError)."
    )
    assert "Start the server, or correct its settings" in said
    assert "did not answer" not in said and "hunter2" not in said


async def test_the_refusal_says_when_the_preset_named_the_server(
    use_settings, fake_redis_module, monkeypatch
):
    """Under ``standard`` an operator may never have written the variable."""
    monkeypatch.setenv("CONFIG_PRESET", "standard")
    use_settings(redis_host="localhost")
    fake_redis_module(ping_error=ConnectionError("connection refused"))

    with pytest.raises(RedisUnavailableError) as refused:
        await get_async_redis_client()

    sets = "CONFIG_PRESET=standard sets REDIS_HOST when nothing else does."
    assert sets in str(refused.value)


def test_sync_construction_failure_under_cloud_fails_the_boot(
    use_settings, fake_redis_module
):
    use_settings(cloud=True)
    fake_redis_module(construct_error=RuntimeError("bad redis config"))

    with pytest.raises(RedisUnavailableError, match="failed: RuntimeError"):
        RedisClientFactory.create_client()


def test_sync_construction_failure_under_standalone_is_refused(
    use_settings, fake_redis_module
):
    use_settings(cloud=False)
    fake_redis_module(construct_error=RuntimeError("bad redis config"))

    with pytest.raises(RedisUnavailableError, match="REDIS_HOST.*: RuntimeError"):
        RedisClientFactory.create_client()


async def test_async_missing_redis_package_under_cloud_fails_the_boot(
    use_settings, monkeypatch
):
    use_settings(cloud=True)
    monkeypatch.setattr(rc, "redis", None)
    monkeypatch.setattr(rc, "REDIS_AVAILABLE", False)

    with pytest.raises(RedisUnavailableError, match="redis package"):
        await get_async_redis_client()


def test_sync_missing_redis_package_under_cloud_fails_the_boot(
    use_settings, monkeypatch
):
    use_settings(cloud=True)
    monkeypatch.setattr(rc, "redis", None)
    monkeypatch.setattr(rc, "REDIS_AVAILABLE", False)

    with pytest.raises(RedisUnavailableError, match="redis package"):
        RedisClientFactory.create_client()


async def test_async_missing_redis_package_under_standalone_is_refused(
    use_settings, monkeypatch
):
    use_settings(cloud=False)
    monkeypatch.setattr(rc, "redis", None)
    monkeypatch.setattr(rc, "REDIS_AVAILABLE", False)

    with pytest.raises(RedisUnavailableError, match="redis package"):
        await get_async_redis_client()


async def test_async_no_redis_config_under_cloud_fails_the_boot(
    use_settings, fake_redis_module
):
    """No URL and no host: still fatal, whatever entry path got us here."""
    use_settings(cloud=True, redis_url=None, redis_host="")
    fake_redis_module()

    with pytest.raises(RedisUnavailableError, match="no Redis URL or host"):
        await get_async_redis_client()


async def test_async_no_redis_config_under_standalone_keeps_fakeredis(
    use_settings, fake_redis_module, caplog
):
    use_settings(cloud=False, redis_url=" ", redis_host=" ")
    module = fake_redis_module()

    with caplog.at_level(logging.WARNING):
        assert is_fakeredis(await get_async_redis_client())

    assert module.clients == [] and caplog.records == []


def test_the_default_settings_name_no_redis_server(monkeypatch):
    for name in ("REDIS_URL", "REDIS_HOST"):
        monkeypatch.delenv(name, raising=False)
    settings = FaultMavenSettings(_env_file=None)

    assert named_redis_variable(settings) is None


def test_sync_no_redis_config_under_cloud_fails_the_boot(
    use_settings, fake_redis_module
):
    """The guard sits on the shared path, so the sync entry point refuses too."""
    use_settings(cloud=True, redis_url=None, redis_host="")
    fake_redis_module()

    with pytest.raises(RedisUnavailableError, match="no Redis URL or host"):
        RedisClientFactory.create_client()


# --------------------------------------------------------------------------- #
# One construction path — the async entry point delegates rather than repeats
# --------------------------------------------------------------------------- #


async def test_async_client_is_pooled_and_timeout_bounded_like_the_sync_one(
    use_settings, fake_redis_module
):
    """A second construction block drifts: this one had dropped max_connections,
    so every cloud client ran an unbounded pool while the sync one was capped."""
    use_settings()
    module = fake_redis_module()

    await get_async_redis_client()

    kwargs = module.redis_kwargs[0]
    assert kwargs["max_connections"] == 20
    assert kwargs["socket_connect_timeout"] == 5
    assert kwargs["socket_timeout"] == 10


async def test_async_client_that_fails_ping_releases_its_pool(
    use_settings, fake_redis_module
):
    """The rejected client owns a connection pool; discarding it must not leak it."""
    use_settings(cloud=False)
    module = fake_redis_module(ping_error=ConnectionError("connection refused"))

    with pytest.raises(RedisUnavailableError):
        await get_async_redis_client()

    assert module.clients[0].closed is True


# --------------------------------------------------------------------------- #
# The password never reaches a log line or the refusal message
# --------------------------------------------------------------------------- #

_URL_WITH_PASSWORD = "redis://:s3cr3t@redis.internal:6379/0"
_URL_ECHOING_ERROR = f"Error connecting to {_URL_WITH_PASSWORD}: auth failed"


async def test_url_password_is_not_logged_when_the_error_echoes_the_url(
    use_settings, fake_redis_module, caplog
):
    """Redis errors quote the URL back with the password inline."""
    use_settings(cloud=False, redis_url=_URL_WITH_PASSWORD)
    fake_redis_module(ping_error=ConnectionError(_URL_ECHOING_ERROR))

    with caplog.at_level(logging.DEBUG, logger=rc.logger.name):
        with pytest.raises(RedisUnavailableError) as refused:
            await get_async_redis_client()

    said = [r.getMessage() for r in caplog.records]
    said += traceback.format_exception(refused.value)
    assert not any("s3cr3t" in m for m in said), said


@pytest.mark.parametrize(
    ("url", "stated", "host"),
    [
        ("redis://cache.internal:6379/2", "redis://cache.internal:6379/2", None),
        ("rediss://hunter2:hunter2%2Fx@cache", "rediss://cache:6379/0", "cache"),
        ("redis://:hun@ter2:hunter2@cache:6380", "redis://cache:6380/0", "cache"),
        ("redis://:12345hunter2@10.0.0.5/1", "redis://10.0.0.5:6379/1", "10.0.0.5"),
        ("redis://[::1]:6380/1", "redis://[::1]:6380/1", "::1"),
        ("redis:///3?host=cache&port=6381", "redis://cache:6381/3", "cache"),
        ("redis://cache/0?password=hunter2@x/y", "redis://cache:6379/0", "cache"),
        ("rediss://cache?ssl_ca_certs=/hunter2@b", "rediss://cache:6379/0", "cache"),
        ("unix://:hunter2@/run/r.sock?db=1", "unix:// socket", None),
    ],
)
def test_a_url_is_stated_by_its_server_alone(use_settings, caplog, url, stated, host):
    """Every form redis-py dials a named server for still builds its client."""
    use_settings(redis_url=url)

    with caplog.at_level(logging.DEBUG):
        client = RedisClientFactory.create_client()

    assert caplog.messages == [f"Redis client created from URL: {stated}"]
    if host:
        assert client.connection_pool.connection_kwargs["host"] == host


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize(
    "url",
    [
        "redis:cache.internal:6379",
        "cache.internal:6379",
        "redis//cache.internal:6379",
        "http://cache.internal:6379",
        "redis://",
        "redis:///0",
        "unix://",
        "redis://cache.internal:hunter2",
        "redis://cache.internal?port=hunter2",
        "redis://:hunter2/more@cache.internal:6379/0",
        "redis://:12/hunter2@cache.internal:6379/0",
        "redis://hunter2:12/34@cache.internal:6379/0",
        "redis://hunter2:12?34@cache.internal:6379/0",
        "redis://hunter2:12#34@cache.internal:6379/0",
        "redis://u:p@12hunter2/34@cache.internal:6379/0",
        "redis://hunter2%40cache.internal:6379/0",
        "redis://:hunter2[@cache.internal:6379/0",
        "redis://cache.internal:99999/0",
        "redis://cache.internal?db=hunter2",
        "redis://cache.internal?socket_timeout=hunter2",
        "redis://cache.internal?health_check_interval=30s",
        "redis://cache.internal?hunter2=1",
        "redis://cache.internal?protocol=9",
        "redis://cache.internal?retry=hunter2",
        "unix:///run/r.sock?hunter2=1",
    ],
)
async def test_a_url_that_cannot_be_read_is_refused_and_dials_none(
    use_settings, monkeypatch, caplog, url, cloud
):
    """redis-py dials ``localhost`` for some, and part of the credential for others."""
    use_settings(cloud=cloud, redis_url=url, redis_host="")
    monkeypatch.setattr(rc.redis.Redis, "ping", None)  # a dial would raise TypeError

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RedisUnavailableError) as refused:
            await get_async_redis_client()

    assert str(refused.value) == (
        "REDIS_URL cannot be read as a server's address and options. Write it as "
        'redis://host:port/db, with any "/", "?", "#", "@" or "%" in a user name '
        "or password percent-encoded."
    )
    assert "hunter2" not in "".join(traceback.format_exception(refused.value))
    assert caplog.messages == []


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize(
    "host",
    [
        "redis://:hunter2@cache:6379/0",
        ":hunter2@cache",
        "cache:6379",
        "hunter2:6379",
        "cache/hunter2",
        "cache hunter2",
        "[::1]",
        "::1%:hunter2@cache",
    ],
)
async def test_a_redis_host_that_is_more_than_a_host_is_refused_and_not_printed(
    use_settings, monkeypatch, caplog, host, cloud
):
    use_settings(cloud=cloud, redis_host=host)
    monkeypatch.setattr(rc.redis.Redis, "ping", None)  # a dial would raise TypeError

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RedisUnavailableError) as refused:
            await get_async_redis_client()

    assert str(refused.value) == (
        "REDIS_HOST is not a host name or an IP address alone. Write only that in "
        "it, with REDIS_PORT, REDIS_DB and REDIS_PASSWORD beside it, or the whole "
        "address in REDIS_URL."
    )
    assert "hunter2" not in "".join(traceback.format_exception(refused.value))
    assert caplog.messages == []


@pytest.mark.parametrize(
    "host",
    ["cache", "fm_redis.my-ns.svc.", "10.0.0.5", "127.1", "::1", "fe80::1%eth0.100"],
)
def test_every_bare_host_builds_a_client_for_it(use_settings, host):
    use_settings(redis_host=host)

    client = RedisClientFactory.create_client()

    assert client.connection_pool.connection_kwargs["host"] == host


async def test_url_password_is_not_in_the_cloud_refusal_message(
    use_settings, fake_redis_module
):
    """Under cloud the same text is raised, and the refusal is surfaced to operators."""
    use_settings(cloud=True, redis_url=_URL_WITH_PASSWORD)
    fake_redis_module(ping_error=ConnectionError(_URL_ECHOING_ERROR))

    with pytest.raises(RedisUnavailableError) as exc:
        await get_async_redis_client()

    assert "s3cr3t" not in str(exc.value)


def test_sync_construction_error_does_not_leak_the_url_password(
    use_settings, fake_redis_module
):
    use_settings(cloud=True, redis_url=_URL_WITH_PASSWORD)
    fake_redis_module(construct_error=ValueError(_URL_ECHOING_ERROR))

    with pytest.raises(RedisUnavailableError) as exc:
        RedisClientFactory.create_client()

    assert "s3cr3t" not in str(exc.value)


def test_sync_construction_error_does_not_leak_the_discrete_password(
    use_settings, fake_redis_module
):
    """Same guarantee on the host/port branch, where the password is its own field."""
    use_settings(cloud=True, redis_password="s3cr3t")
    fake_redis_module(construct_error=ValueError("AUTH failed for password s3cr3t"))

    with pytest.raises(RedisUnavailableError) as exc:
        RedisClientFactory.create_client()

    assert "s3cr3t" not in str(exc.value)


# --------------------------------------------------------------------------- #
# The stand-in is per event loop, over one server (#2241)
# --------------------------------------------------------------------------- #


async def _write(key, value):
    client = rc.get_fakeredis_client()
    await client.set(key, value)
    return client


async def _read(key):
    client = rc.get_fakeredis_client()
    return client, await client.get(key)


def test_one_loop_hands_every_caller_the_same_stand_in():
    async def _twice():
        return rc.get_fakeredis_client(), rc.get_fakeredis_client()

    first, second = asyncio.run(_twice())

    assert first is second


def test_a_later_loop_gets_its_own_client_and_reads_the_same_data():
    """The regression: a second loop was handed the first loop's connections.

    Under hiredis every pool checkout reads the connection's queue, which is
    bound to the loop that first read it, so the second loop's ``get`` raised
    ``RuntimeError: ... bound to a different event loop``. Without hiredis the
    same client was handed over and happened to work.
    """
    first = asyncio.run(_write("fm:2241", "written-in-loop-1"))
    second, value = asyncio.run(_read("fm:2241"))

    assert second is not first
    assert value == "written-in-loop-1"


async def _use_and_return_loop():
    await rc.get_fakeredis_client().set("fm:2241:touched", "1")
    return asyncio.get_running_loop()


def test_a_closed_loop_is_not_kept_alive_by_its_client():
    """Under hiredis a used connection's queue holds its loop; the server holds the socket."""
    loop = asyncio.run(_use_and_return_loop())
    gone = weakref.ref(loop)
    del loop

    asyncio.run(_use_and_return_loop())
    gc.collect()

    assert gone() is None


def test_the_server_lets_go_of_a_closed_loops_sockets():
    """fakeredis keeps every socket it opened until the socket is closed."""
    for _ in range(5):
        asyncio.run(_use_and_return_loop())

    async def _sockets_held():
        rc.get_fakeredis_client()
        return len(rc._fakeredis_server.sockets)

    assert asyncio.run(_sockets_held()) <= 1


def test_reset_starts_an_empty_server():
    asyncio.run(_write("fm:2241", "before-reset"))

    rc.reset_fakeredis_client()
    _, value = asyncio.run(_read("fm:2241"))

    assert value is None
