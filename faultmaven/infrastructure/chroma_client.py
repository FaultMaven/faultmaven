"""ChromaDB client deployment gate.

The vector store has the same deployment split as Redis
(:mod:`faultmaven.infrastructure.redis_client`): standalone runs an in-process
``PersistentClient``; cloud runs a shared ChromaDB server over HTTP. A cloud
process that silently substitutes a ``PersistentClient`` writes vectors into
its own container filesystem — for a web pod that is per-replica search
results, and for a Job (``kb_seed``) it is durable-state corruption: the
Postgres rows land in the shared database while the vectors die with the pod,
leaving a KB that lists fine and searches empty (#901).

This module holds the pieces the container's client acquisition and the
deployment coherence gate share, so they cannot drift apart on what "external
ChromaDB is configured" means — the #881 lesson applied to the vector store.
It is also the one door every ``chromadb.HttpClient`` in ``faultmaven/`` is
built through (:func:`build_http_client`), which is where the credential and
the request timeout are applied (#2056, #1462).
"""

from __future__ import annotations

import logging
import string
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from chromadb.api import ClientAPI

# The shared predicate lives in the config module (beside coherence check 7)
# so the import stays one-directional: infrastructure → config. Re-exported
# here because this module is the client factories' natural import surface.
from faultmaven.config.deployment_coherence import (
    CHROMA_STORAGE_SYNONYMS,
    StoreUnavailableError,
    is_external_chroma_configured,
    named_host,
    named_server_refusal,
    server_text,
    unreadable_url_refusal,
)

__all__ = [
    "CHROMA_EXECUTOR",
    "CHROMA_HTTP_TIMEOUT_SECONDS",
    "CHROMA_STORAGE_SYNONYMS",
    "CHROMA_TOKEN_AUTH_PROVIDER",
    "ChromaClientConfigError",
    "ChromaUnavailableError",
    "blocking_executor_for",
    "build_http_client",
    "chroma_refusal",
    "chroma_server",
    "chroma_server_text",
    "chroma_token_auth_kwargs",
    "is_external_chroma_configured",
    "is_http_client",
    "is_server_backed",
    "local_chroma_or_fail",
]

logger = logging.getLogger(__name__)

#: The client-side bound on each I/O phase of an ``HttpClient`` request, in
#: seconds: connecting, each read, each write, and waiting for a pooled
#: connection. Not on the request as a whole.
#:
#: chromadb builds its session as ``httpx.Client(timeout=None)`` and exposes no
#: setting for it, so without this a stalled server holds the calling thread
#: for as long as it stalls (#2056). A store's READ also keeps its
#: ``call_external(timeout=…)`` budget, which ends the caller's await while the
#: request runs on in its thread to this bound. A store's WRITE passes no
#: budget and is awaited to its end, so its caller never compensates for a
#: write still landing; this is the write's only bound. The value is the
#: longest budget a store ever declared for one call (``add_documents``,
#: 30 s), so no phase is cut shorter than a store asked for.
#:
#: A server that trickles bytes, each read inside the bound, can hold a request
#: longer. A total-deadline transport would close that, and is out of scope:
#: the server is internal, and the failure this exists for is a stall.
CHROMA_HTTP_TIMEOUT_SECONDS = 30.0

#: Where the vector stores run their ChromaDB requests on the ``HttpClient``
#: arm, so that a slow server never holds the event loop (#2056).
#:
#: Dedicated, not the default executor: the default pool also runs BGE-M3
#: ``encode`` and Presidio on the upload path, and a Chroma stall must queue
#: only Chroma calls. A stalled request holds one worker until
#: :data:`CHROMA_HTTP_TIMEOUT_SECONDS` ends its stalled phase; once the pool is
#: full a further call waits its turn. At interpreter exit Python joins its
#: workers, so shutdown waits for any in-flight request, bounded per phase by
#: :data:`CHROMA_HTTP_TIMEOUT_SECONDS`. A local ``PersistentClient``'s calls
#: never run here: the local arm keeps its on-loop behaviour, which #2056 does
#: not change, because its latency is local work rather than a network stall.
CHROMA_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="chroma-http")

#: The attribute :func:`build_http_client` sets on every client it returns.
#: :func:`blocking_executor_for` refuses an HTTP client without it, which is
#: the run-time half of the one-door rule: it holds for every way of building
#: a client that reaches a store, including those no source scan can see.
_DOOR_MARK = "_faultmaven_built_by_door"

# The client-side token auth provider. ``chromadb.auth.token`` was renamed to
# ``chromadb.auth.token_authn`` in ChromaDB 0.5 — far below our version floor,
# so the old path never imports and must not appear anywhere. It once did, in
# the container provider, guarded by ``except Exception: pass`` — which
# silently produced an unauthenticated client for over a year (#1173).
CHROMA_TOKEN_AUTH_PROVIDER = "chromadb.auth.token_authn.TokenAuthClientProvider"

# chromadb's own rule (``token_authn._check_token`` at the 1.5.8 pin) —
# mirrored here so a bad credential fails before a client exists, not inside
# the callers' connection-failure handling. See chroma_token_auth_kwargs.
_VALID_TOKEN_CHARS = frozenset(
    string.digits + string.ascii_letters + string.punctuation
)


class ChromaClientConfigError(RuntimeError):
    """A ChromaDB client that must not be built, for a reason that is not connectivity.

    No caller may answer it with a degraded mode: the container's client
    acquisition and ``DIContainer.initialize`` re-raise it ahead of their
    failure handling. The acquisition's handling is for a server that cannot
    be used, and would blame the server for a configuration fault
    (#1173, #2056).

    A ``RuntimeError``, like ``TenancyConfigurationError``, because that is
    the container's fail-fast channel: the jobs runner and
    ``compose_application`` treat it as terminal in every deployment mode,
    and answer any other exception with a degraded run. Not a ``ValueError``:
    chromadb raises those for an unreachable server.
    """


def chroma_token_auth_kwargs(settings: Any) -> dict[str, str]:
    """Client-side token-auth ``ChromaSettings`` kwargs, or ``{}`` if no token.

    The single place every HTTP client resolves its ChromaDB credential —
    :func:`build_http_client` calls it, and every HTTP client is built
    through that, so no two clients can drift on either axis again. Before
    #1173 two acquisition paths resolved it separately: one read
    ``chromadb_api_key`` with a dead provider path while the other read
    ``chromadb_auth_token`` with the correct one, and neither actually sent a
    token on the deployed configuration. ``CHROMADB_AUTH_TOKEN`` is canonical;
    ``CHROMADB_API_KEY`` is accepted because the deployed secrets carry the
    same value under both names (see faultmaven-enterprise-infra
    ``base/secrets.yaml``).

    No import probe and no ``try`` around this: the provider module exists at
    every supported chromadb version, and if the provider path ever breaks,
    client construction must raise — under cloud that is a boot refusal, which
    is the correct failure direction for "a token is configured but cannot be
    sent" (#1173: both halves failing open is what hid this).

    The token is validated HERE, not left to ``TokenAuthClientProvider``
    inside ``HttpClient(...)``: the provider's ``ValueError`` fires inside the
    callers' connection-failure handling, whose boot refusal blames
    connectivity. It is raised as :class:`ChromaClientConfigError`
    before any client is constructed, and the container's acquisition
    re-raises that class ahead of its connection-failure handling, so a
    malformed credential stays loud and named. Surrounding whitespace
    is stripped first — the deployed secret is minted with shell tooling, and
    a trailing newline should not become a fleet-wide CrashLoop — but any
    interior violation of chromadb's own character rule (ASCII letters,
    digits, punctuation; ``token_authn._check_token``) is refused.
    """
    auth_token = settings.database.chromadb_auth_token
    api_key = settings.database.chromadb_api_key
    if (
        auth_token
        and api_key
        and auth_token.get_secret_value() != api_key.get_secret_value()
    ):
        # Precedence is silent otherwise, and the loser is the spelling most
        # of the docs mention — an operator who rotated CHROMADB_API_KEY
        # would send the stale token with no signal until enforcement exists.
        logger.warning(
            "CHROMADB_AUTH_TOKEN and CHROMADB_API_KEY are both set and "
            "differ; using CHROMADB_AUTH_TOKEN. The deployed secrets are "
            "expected to carry the same value under both names."
        )
    secret = auth_token or api_key
    if not secret:
        return {}
    source = "CHROMADB_AUTH_TOKEN" if auth_token else "CHROMADB_API_KEY"
    token = secret.get_secret_value().strip()
    if not token or not all(c in _VALID_TOKEN_CHARS for c in token):
        raise ChromaClientConfigError(
            f"{source} is set but is not a usable ChromaDB token: it must be "
            "non-empty and contain only ASCII letters, digits, and "
            "punctuation. Fix the credential; an unauthenticated client is "
            "not an acceptable fallback (#1173)."
        )
    return {
        "chroma_client_auth_provider": CHROMA_TOKEN_AUTH_PROVIDER,
        "chroma_client_auth_credentials": token,
    }


class ChromaUnavailableError(StoreUnavailableError):
    """Raised when the ChromaDB server the settings name is unusable, and under
    cloud when they name none."""


def local_chroma_or_fail(reason: str, settings: Any) -> None:
    """Allow a local ``PersistentClient``, or refuse it under cloud.

    A ``PersistentClient`` lives in ONE container filesystem. Under
    ``DEPLOYMENT_MODE=cloud`` the vector store is deployment-wide state, so
    substituting a local client silently forks it per-process: a seeding Job
    reports success while the shared server stays empty, and no signal an
    operator has says otherwise. Cloud refuses to run instead.

    For a process whose settings ask for no ChromaDB server; one they name and
    that is unusable is refused in every mode (:func:`chroma_refusal`).
    """
    if settings.is_cloud:
        raise chroma_refusal(reason, settings)


def chroma_refusal(reason: str, settings: Any) -> ChromaUnavailableError:
    """The refusal to run without a usable ChromaDB server."""
    if settings.is_cloud:
        return ChromaUnavailableError(
            "External ChromaDB is required under DEPLOYMENT_MODE=cloud but is "
            f"unusable: {reason}. Refusing to fall back to a local "
            "PersistentClient — vectors would be written into this container's "
            "filesystem and silently diverge from the shared server (rows "
            "without vectors, per-replica search results). Check CHROMADB_URL / "
            "VECTOR_STORAGE_TYPE and connectivity to the ChromaDB service."
        )
    return ChromaUnavailableError(
        named_server_refusal("CHROMADB_URL", "ChromaDB", settings, reason)
    )


def chroma_server(settings: Any) -> tuple[str, str, int]:
    """Scheme, host and port of the server ``CHROMADB_URL`` names."""
    url = settings.database.chromadb_url.strip()
    try:
        parts = urlsplit(url)
        scheme = "https" if parts.scheme == "https" else "http"
        port = parts.port or (443 if scheme == "https" else 80)
        # RFC 6874 writes an IPv6 zone's "%" as "%25"; a client dials the plain one.
        host = (parts.hostname or "").replace("%25", "%")
        return scheme, named_host(url, host), port
    except ValueError:
        raise ChromaUnavailableError(
            unreadable_url_refusal("CHROMADB_URL", "http://host:port")
        ) from None


def chroma_server_text(settings: Any) -> str:
    """That server as any output states it."""
    return server_text(*chroma_server(settings))


def is_server_backed(client: Any) -> bool:
    """Whether this client talks to a ChromaDB *server* rather than a local tree.

    Asked of the client that was actually created, never of the configuration.

    ``chroma_server_host`` is populated by ``HttpClient``. A ``PersistentClient``
    takes it from ``CHROMA_SERVER_HOST`` or ``.env`` unless its settings pin it,
    so the one door for local clients
    (``chromadb_store.create_persistent_client``) pins it empty. Unknown shapes
    answer ``False``: a caller sweeping stores then keeps BOTH local clients
    instead of collapsing to one.
    """
    try:
        return bool(getattr(client.get_settings(), "chroma_server_host", None))
    except Exception:
        return False


def chroma_client_kind(client: Any) -> Optional[str]:
    """``"server"``, ``"persistent"`` (a local tree), or ``None`` for no client.

    The one classification of a built ChromaDB client: what
    ``GET /admin/config/status`` reports and what the startup refusal of
    several server processes over a local store reads.
    """
    if client is None:
        return None
    return "server" if is_server_backed(client) else "persistent"


def build_http_client(settings: Any, *, host: str, port: int, ssl: bool) -> ClientAPI:
    """Build a ``chromadb.HttpClient``: the one door every one in ``faultmaven/`` uses.

    It applies what no HTTP client may be built without, so a new acquisition
    site cannot skip it (#1462). ``tests/unit/infrastructure/
    test_chroma_http_client_one_door.py`` fails on any other construction site
    in the source, and :func:`blocking_executor_for` refuses, at run time, any
    HTTP client this did not build.

    - **The shared credential**, resolved HERE by
      :func:`chroma_token_auth_kwargs` before any client is constructed, so a
      malformed one is a :class:`ChromaClientConfigError`, never a connection
      failure.
    - **The request timeout**, :data:`CHROMA_HTTP_TIMEOUT_SECONDS`, set on the
      client's own ``httpx`` session. It bounds each connect, read, write and
      pool phase of a request, not the request as a whole. chromadb builds
      that session with ``timeout=None`` and offers no setting for it, and
      each ``HttpClient()`` has its own session, so it is set on every client
      this builds (#2056).
    - **TLS**, when ``ssl`` is true. A caller passes it from the URL's scheme,
      so an ``https://`` server never receives the bearer token in plaintext.
    - **The mark** :func:`blocking_executor_for` checks.

    Construction itself makes three round trips to the server, before the
    timeout is set. Nothing here bounds them. The web boot's startup probe
    bounds the API pod, and a Kubernetes Job only its pod's deadline; a CLI
    has no bound on construction (#2339). ``chromadb.HttpClient`` raises when
    the server is unreachable, which the caller handles as connectivity.

    Raises:
        ChromaClientConfigError: a malformed credential, or a chromadb whose
            client exposes no HTTP session to bound. The second fails a
            chromadb upgrade that moves the session loudly, rather than
            shipping requests with no timeout.
    """
    import chromadb
    import httpx
    from chromadb.config import Settings as ChromaSettings

    auth_kwargs = chroma_token_auth_kwargs(settings)
    client = chromadb.HttpClient(
        # The whole address: of a bare host, chromadb leaves an IPv6 address
        # without its brackets and drops the port when the name starts "http".
        host=server_text("https" if ssl else "http", host, port),
        port=port,
        ssl=ssl,
        # Pinned empty: chromadb reads both from CHROMA_SERVER_* or ``.env``, and
        # refuses a host or port that differs from the one given above.
        settings=ChromaSettings(
            chroma_server_host=None, chroma_server_http_port=None, **auth_kwargs
        ),
    )
    session = getattr(getattr(client, "_server", None), "_session", None)
    if session is None:
        raise ChromaClientConfigError(
            f"chromadb {getattr(chromadb, '__version__', '?')} exposes no HTTP "
            "session to bound (client._server._session): its requests would "
            "run with no timeout and hold their thread for as long as the "
            "server stalls. Update build_http_client for this chromadb "
            "version (#2056)."
        )
    session.timeout = httpx.Timeout(CHROMA_HTTP_TIMEOUT_SECONDS)
    setattr(client, _DOOR_MARK, True)
    return client


def is_http_client(client: Any) -> bool:
    """Whether this client sends its requests over HTTP, to a ChromaDB server.

    Decides where a vector store runs its ChromaDB calls. An HTTP client's run
    in :data:`CHROMA_EXECUTOR`, off the event loop. A ``PersistentClient``'s
    stay where they always ran, on the loop thread: #2056 is the HTTP arm's
    stall, and the local arm's latency is local work. ``False`` for
    ``None`` and for any client that is not chromadb's HTTP one. An
    ``AsyncHttpClient`` counts as HTTP, so a store refuses it: the door never
    builds one, and a store cannot drive an async client from its threads.
    """
    # The modules, not ``from … import``. This type test is one of the sites
    # the one-door scan allows, and it allows only these shapes here.
    import chromadb.api.async_fastapi
    import chromadb.api.fastapi

    return isinstance(
        getattr(client, "_server", None),
        (chromadb.api.fastapi.FastAPI, chromadb.api.async_fastapi.AsyncFastAPI),
    )


def close_chroma_client(client: Any) -> None:
    """Release what a ChromaDB client holds: the container owns each it builds with it.

    ``close()`` stops a local client's System once the last client over its path
    closes, releasing its files and runtime (chromadb 1.5.2+). On a server-backed
    client it releases nothing: chromadb's HTTP component has no ``stop``, so the
    ``httpx`` session :func:`build_http_client` bounded stays open with its
    keep-alive connections. That session is closed here too. A later request
    on it raises instead of reopening a connection nobody would close.
    """
    import httpx

    try:
        client.close()
    finally:
        if is_http_client(client):
            session = getattr(getattr(client, "_server", None), "_session", None)
            # The door builds only the synchronous client. An async session's
            # close is a coroutine that this synchronous teardown cannot await.
            if isinstance(session, httpx.Client):
                session.close()


def blocking_executor_for(client: Any) -> Optional[Executor]:
    """The ``blocking_executor`` a vector store over ``client`` must use.

    :data:`CHROMA_EXECUTOR` for an HTTP client, ``None`` for any other (the
    local arm stays on the loop thread). An HTTP client that
    :func:`build_http_client` did not build is refused. It would carry no
    request timeout and perhaps no credential. The source scan cannot see
    every way to build one: a name built at run time, settings cloned from
    another client, a ``chroma_api_impl`` read from a variable, or chromadb's
    ``Settings`` picking ``CHROMA_API_IMPL`` up from the environment.

    Raises:
        ChromaClientConfigError: an HTTP client built outside the door.
    """
    if not is_http_client(client):
        return None
    if not getattr(client, _DOOR_MARK, False):
        raise ChromaClientConfigError(
            "This ChromaDB HTTP client was not built by "
            "chroma_client.build_http_client, so it carries no request timeout "
            "and may carry no credential. Build every HttpClient through that "
            "door (#1462, #2056)."
        )
    return CHROMA_EXECUTOR
