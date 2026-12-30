"""
Rate limiting middleware

FastAPI middleware for multi-level rate limiting with Redis backend and
graceful degradation.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from faultmaven.config.idempotency_key import is_valid_idempotency_key
from faultmaven.utils.exception_name import exception_log_name

from ...infrastructure.protection import RedisRateLimiter
from ...infrastructure.protection.deferred_charge import DeferredCharge
from ...models.protection import (
    LimitType,
    ProtectionErrorResponse,
    ProtectionSettings,
    RateLimitError,
    RateLimitResult,
    RateLimitSpec,
)
from ...modules.auth.domain.services.auth_service import AuthenticationError
from ...modules.auth.domain.services.service_account_provisioning import (
    SLACK_SERVICE_CHANNEL,
)
from .client_ip import parse_trusted_proxies, resolve_client_ip_once

# How long to wait before re-attempting rate-limiter initialization.
# Initialization deliberately does not latch — neither on failure nor on a
# degraded rung — so one blip cannot disable (or permanently demote) rate
# limiting for the pod's whole lifetime. This bounds the retry so a persistent
# Redis outage does not attempt a connection on every request, and it doubles as
# the rate at which the "no client" condition is logged.
INIT_RETRY_COOLDOWN_SECONDS = 30.0

# Paths this middleware must never rate limit, 503, or even attempt Redis
# initialization for: the kubelet's liveness/readiness probes and the container
# healthcheck. A probe answered with 503 gets the pod killed, which turns a
# transient Redis blip into a restart loop — so the probes are resolved before
# anything Redis-dependent runs.
#
# Matched exactly, plus the ``/health/`` sub-tree, rather than by a loose
# ``/health`` prefix: real API routes must not escape limiting by starting with
# the same letters.
LIVENESS_PATHS = frozenset({"/health", "/readiness"})
LIVENESS_PATH_PREFIXES = ("/health/",)

# Read-only HTTP methods. Their traffic — ordinary SPA navigation — is metered in
# the account's read buckets, so a burst of case-detail GETs cannot refuse the
# next POST turn (fm#994).
READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class RequestCost(str, Enum):
    """What a request costs to serve, which decides the buckets it is charged to."""

    READ = "read"
    WRITE = "write"
    COSTLY = "costly"


# The requests that spend the compute the tight buckets exist to protect: an LLM
# call, an embedding (BGE-M3, behind a process-wide lock) or the runbook check (a
# worker process). The verb is only a proxy for cost, so a GET can be here.
#
# Anchored full-path patterns rather than prefixes, so no route changes bucket by
# sharing the start of its path with one of these.
#
# A route missing from this list is metered as an ordinary write or read. Two
# tests keep that from happening by omission: every write route must carry a
# recorded cost (``test_rate_limit_write_cost_classification.py``), and so must
# every read route that can reach an embedder or vector store
# (``test_rate_limit_read_cost_classification.py``).
COSTLY_ROUTES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = tuple(
    (method, re.compile(rf"^/api/v1{path}$"))
    for method, path in (
        # LLM calls.
        ("POST", r"/cases/[^/]+/turns"),
        ("POST", r"/cases/[^/]+/title"),
        ("POST", r"/knowledge/convert"),
        ("POST", r"/admin/llm/config/test"),
        # The runbook check, an embedding, or both.
        ("POST", r"/knowledge/runbooks/create"),
        ("POST", r"/knowledge/scan"),
        ("PUT", r"/knowledge/conversions/[^/]+/drafts/[^/]+"),
        ("POST", r"/knowledge/conversions/[^/]+/drafts/[^/]+/verify"),
        ("POST", r"/knowledge/drafts/verify-batch"),
        ("POST", r"/knowledge/documents"),
        ("PUT", r"/knowledge/documents/[^/]+"),
        # A query embedding and a vector similarity search.
        ("POST", r"/knowledge/search"),
        ("GET", r"/cases/[^/]+/report-recommendations"),
    )
)


def request_cost(method: str, path: str) -> RequestCost:
    """The cost of a request, from its method and decoded path.

    Exposed at module level so the classification the middleware enforces is the
    one the route tests assert over. Trailing slashes are dropped because
    ``TrailingSlashMiddleware``, inside this one, drops them before routing.
    """
    method = method.upper()
    path = path.rstrip("/")
    if any(method == verb and pattern.match(path) for verb, pattern in COSTLY_ROUTES):
        return RequestCost.COSTLY
    return RequestCost.READ if method in READ_ONLY_METHODS else RequestCost.WRITE


# The costly routes that serve a caller with no valid token: such a request has no
# account to charge, so its cost is charged to the client address. The others
# answer it 401 and spend nothing, and charging those would turn the 401 that
# tells a client to renew its token into a 429 for everyone behind one address.
# ``test_no_unauthenticated_operations.py`` holds this to the recorded list of
# open routes.
ANONYMOUS_COSTLY_ROUTES = frozenset({("POST", "/api/v1/knowledge/search")})


# The per-minute and hourly bucket for each cost, and the pairs that replace them
# for a Slack workspace's service account.
_COST_BUCKETS: Dict[RequestCost, Tuple[LimitType, LimitType]] = {
    RequestCost.READ: (
        LimitType.PER_ACCOUNT_READ,
        LimitType.PER_ACCOUNT_READ_HOURLY,
    ),
    RequestCost.WRITE: (
        LimitType.PER_ACCOUNT_WRITE,
        LimitType.PER_ACCOUNT_WRITE_HOURLY,
    ),
    RequestCost.COSTLY: (
        LimitType.PER_ACCOUNT_COSTLY,
        LimitType.PER_ACCOUNT_COSTLY_HOURLY,
    ),
}
_SLACK_BUCKETS: Dict[RequestCost, Tuple[LimitType, LimitType]] = {
    RequestCost.WRITE: (
        LimitType.PER_ACCOUNT_WRITE_SLACK,
        LimitType.PER_ACCOUNT_WRITE_SLACK_HOURLY,
    ),
    RequestCost.COSTLY: (
        LimitType.PER_ACCOUNT_COSTLY_SLACK,
        LimitType.PER_ACCOUNT_COSTLY_SLACK_HOURLY,
    ),
}
_ADDRESS_COSTLY_BUCKETS = (
    LimitType.PER_ADDRESS_COSTLY,
    LimitType.PER_ADDRESS_COSTLY_HOURLY,
)

# Which pair stands in for one the configuration does not carry: never a roomier
# one, see ``RateLimitMiddleware._configured_buckets``.
_TIGHTER_BUCKETS = {
    _COST_BUCKETS[RequestCost.READ]: _COST_BUCKETS[RequestCost.WRITE],
    _COST_BUCKETS[RequestCost.WRITE]: _COST_BUCKETS[RequestCost.COSTLY],
    _SLACK_BUCKETS[RequestCost.WRITE]: _COST_BUCKETS[RequestCost.WRITE],
    _SLACK_BUCKETS[RequestCost.COSTLY]: _COST_BUCKETS[RequestCost.COSTLY],
    _ADDRESS_COSTLY_BUCKETS: _COST_BUCKETS[RequestCost.COSTLY],
}


@dataclass(frozen=True)
class RateLimitAccount:
    """The account a request is metered as, read from its verified token."""

    account_id: str
    is_slack_service: bool = False

    def buckets_for(self, cost: RequestCost) -> Tuple[LimitType, LimitType]:
        if self.is_slack_service and cost in _SLACK_BUCKETS:
            return _SLACK_BUCKETS[cost]
        return _COST_BUCKETS[cost]


# The one costly route that can answer without running: a turn whose
# ``Idempotency-Key`` names a turn already running or already committed. Which it
# is, only the route can tell, so it settles the charge (``DeferredCharge``).
_TURN_PATH = re.compile(r"^/api/v1/cases/[^/]+/turns$")


def _bearer_token(authorization: Optional[str]) -> Optional[str]:
    """The bearer token in an ``Authorization`` header, or ``None``.

    The scheme is matched case-insensitively, as FastAPI's ``HTTPBearer`` does:
    a token any route would accept has to be read here too.
    """
    scheme, _, token = (authorization or "").partition(" ")
    return (token.strip() or None) if scheme.lower() == "bearer" else None


def _result_policy(result: RateLimitResult) -> str:
    """The policy token for a result, preferring one the enforcer named itself.

    Most limit types are one bucket, so the type *is* the identity. The OAuth
    limiter is not: six endpoints share ``LimitType.OAUTH`` with limits from 5
    to 20, so publishing the bare type would tell a client pacing ``/token``
    (5/min) and ``/authorize`` (10/min) that both are "oauth" while the
    advertised limit changed underneath it. An enforcer that owns several
    buckets under one type therefore names its own.
    """
    return result.policy or _policy_name(result.limit_type)


def _policy_name(limit_type) -> str:
    """The bucket's configuration key, as advertised in ``X-RateLimit-Policy``.

    Deliberately the same string an operator writes in ``rate_limits``, so the
    bucket a client is told about and the bucket an operator configures are
    named identically rather than in two spellings.

    On a refusal this header is the *only* place the identity reaches the
    client: ``ProtectionErrorResponse`` carries counts, a wait and suggestions,
    but no limit type. Without it a refused caller knows how long to wait and
    not what it hit, which is the difference between "slow this endpoint down"
    and "back off everywhere".

    ``ProtectionSettings`` is built with ``use_enum_values=True``, so a limit
    type can reach a result already coerced to its string form; both shapes
    render the same way here rather than one of them rendering as
    ``LimitType.GLOBAL``.
    """
    return limit_type.value if isinstance(limit_type, LimitType) else str(limit_type)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Multi-level rate limiting middleware

    Features:
    - Global and per-account rate limits, decided together so a refusal by one
      consumes quota in none (there are no per-endpoint limits; the hook that
      reserved them was an awaited no-op and was removed)
    - Redis-backed with in-memory fallback
    - Detailed metrics and logging
    - Security headers in responses
    """

    def __init__(
        self, app, settings: ProtectionSettings, redis_url: Optional[str] = None
    ):
        super().__init__(app)
        self.settings = settings
        self.logger = logging.getLogger(__name__)

        # Parsed once here rather than per request: the list is operator
        # configuration, and an unparseable entry should be reported at
        # startup rather than on every request that arrives.
        self.trusted_proxies = parse_trusted_proxies(settings.trusted_proxies)

        # Initialize rate limiter
        effective_redis_url = redis_url or settings.redis_url
        self.rate_limiter = RedisRateLimiter(
            redis_url=effective_redis_url,
            key_prefix=f"{settings.redis_key_prefix}:rl",
            fallback_enabled=settings.fail_open_on_redis_error,
        )

        # Configure rate limits
        self.rate_limiter.configure_limits(settings.rate_limits)

        self._buckets = self._configured_buckets(set(settings.rate_limits))

        # Metrics tracking
        self.metrics = {
            "requests_checked": 0,
            "requests_blocked": 0,
            "errors": 0,
            "avg_check_duration": 0.0,
        }

        # Whether the limiter holds a usable Redis client.
        self._initialized = False
        # Whether that client is the per-replica stand-in. Initialized *and*
        # degraded still enforces limits, but stays re-attemptable so the pod
        # can be promoted back to the shared Redis.
        self._degraded = False
        # Monotonic timestamp of the last initialization attempt that did not
        # reach the terminal rung (failed, or landed degraded). None once the
        # limiter is on the configured client and there is nothing to retry.
        self._last_attempt_at: Optional[float] = None
        # Monotonic timestamp of the last "no Redis client" log line, so the
        # degrade is reported once per cooldown window rather than per request.
        self._unavailable_logged_at: Optional[float] = None
        # The limiter's demotion counter as last acted on. A change means the
        # client in use stopped answering and the ladder must be re-entered.
        self._handled_demotion_generation = 0
        # Whether initialization has ever succeeded. Gates the ping-before-adopt
        # on re-entry: the first adoption trusts the composition root's own
        # validation, every later one proves the client for itself.
        self._ever_initialized = False
        # Serialises attempts, so requests arriving during one wait for its
        # verdict instead of each concluding "no limiter" independently. See
        # ``_initialize`` for why that matters more than it looks.
        self._init_lock = asyncio.Lock()

    async def shutdown(self) -> None:
        """End this middleware's service: release the limiter's client.

        Called by ``shutdown_protection`` when the app stops serving. The
        limiter closes a client only if it opened it, and lets go of it either
        way; the latches below go back to their initial state, or ``dispatch``
        would short-circuit on ``_initialized`` against the released client and
        never re-run the ladder. The lock is renewed too: one that was ever
        contended belongs to the event loop it was contended on.
        """
        await self.rate_limiter.close()
        self._initialized = False
        self._ever_initialized = False
        self._degraded = False
        self._last_attempt_at = None
        self._handled_demotion_generation = self.rate_limiter.demotion_generation
        self._init_lock = asyncio.Lock()

    @property
    def owned_client_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """The loop of a Redis client the limiter opened itself, or ``None``."""
        return self.rate_limiter.owned_client_loop

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Decide the request's limit verdict, then serve it — exactly once.

        **``call_next`` is invoked outside the guarded region, and that is a
        correctness property rather than tidiness.** It used to sit inside the
        ``try`` whose ``except Exception`` handler *also* calls ``call_next``, so
        any exception raised at or after the route — an unhandled 500 in a
        handler, or anything this middleware did on the way back out — re-ran the
        entire downstream application. A POST that raised had its side effects
        applied twice and then propagated the exception anyway, so nothing in the
        response said it had happened. Deciding first and serving afterwards
        makes the double-serve unrepresentable instead of merely unlikely.

        The verdict is one of three things:

        - a list of results — the request is limited and every window admitted
          it, so the results are advertised on the way back;
        - ``None`` — the request is not limited at all (limiting disabled, a
          bypass header, a probe path), or the limiter failed and the deployment
          fails open, so there is nothing to advertise;
        - a response — refused, either by a limit (429) or by the fail-closed
          policy (503). The 503 has two origins: no usable client at all, and a
          check that raised against a client that looked fine. Both are returned
          without the route running.
        """

        start_time = time.time()
        results: Optional[List[RateLimitResult]] = None
        account: Optional[RateLimitAccount] = None

        try:
            # Resolve "does this request get rate limited at all" BEFORE
            # touching initialization. Initialization talks to Redis, and a
            # Redis blip must not reach requests this middleware has no verdict
            # to give on — least of all the liveness probes, whose 503 gets the
            # pod killed.
            if not self.settings.rate_limiting_enabled:
                pass
            elif self._should_bypass(request):
                self.logger.debug("Rate limiting bypassed")
            elif not await self._initialize(request):
                # No usable client. Whether that means pass or refuse is a
                # policy decision, taken here because it is about serving
                # unlimited traffic rather than about being inside a cooldown.
                if not self._may_serve_without_a_limiter():
                    self.metrics["errors"] += 1
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "service_unavailable",
                            "message": "Rate limiting service temporarily unavailable",
                        },
                    )
            else:
                # This middleware's own verdict comes back as a value rather
                # than via ``request.state``. The old stash was written before
                # the checks ran and appended to as they went, so a refusal left
                # it holding whichever windows happened to be measured first —
                # state that outlived the decision it belonged to and described
                # it only partially. A return value cannot be partial: it exists
                # only once every window has been decided.
                account = self._account_of(request)
                results = await self._check_rate_limits(request, account)

                # ``rate_limit_results`` survives, but with one job instead of
                # two: it is the inbox through which *inner* enforcers offer
                # their state to this header path. The OAuth/SSO limiter runs as
                # a route dependency, long after this point and with no way to
                # return anything here, and its 5–10/min quota is the tightest an
                # OAuth caller is under — the one it most needs advertised. It
                # appends only when the attribute exists, so creating it here is
                # what says "the middleware is in the stack and will publish what
                # you put in".
                #
                # Created after the checks, so a refused request never leaves an
                # inbox behind for a response that is never served.
                request.state.rate_limit_results = []

        except RateLimitError as e:
            check_duration = time.time() - start_time
            self._update_metrics(check_duration, blocked=True)
            # Safe in place, and allowlisted as such in
            # ``tests/unit/api/test_api_surface_error_text_not_echoed.py``:
            # ``RateLimitError`` is a TYPED domain exception this codebase
            # raises itself, and the 429 body is built from its declared
            # fields (``message``/``retry_after``/``error_code``) rather than
            # from ``str(e)``. A caller told to back off has to be told what it
            # exceeded, which is the #866/#966 carve-out exactly.
            return self._create_rate_limit_response(e, request, account)

        except Exception as e:
            self.logger.error(
                f"Rate limiting error: {exception_log_name(e)}",
                exc_info=e,
            )
            self.metrics["errors"] += 1

            if not self.settings.fail_open_on_redis_error:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "service_unavailable",
                        "message": "Rate limiting service temporarily unavailable",
                    },
                )

            # Fail open: serve the request below, with nothing to advertise.
            self.logger.warning("Rate limiting failed, allowing request")
            results = None

        # Sampled BEFORE the route runs, because ``avg_check_duration`` is the
        # cost of checking and nothing else. Measuring after ``call_next`` folded
        # the whole route into it — a five-second LLM turn recorded a
        # five-second "check" — while the refusal path, which never reaches the
        # route, recorded the check alone. One counter cannot mean two things.
        check_duration = time.time() - start_time

        # The verdict is settled and the route has not run. Everything from here
        # is outside the handlers above, so a failure in the route — or in the
        # header path on the way back — can never re-enter ``call_next``.
        response = await call_next(request)

        deferred = getattr(request.state, "deferred_charge", None)
        if isinstance(deferred, DeferredCharge) and deferred.refusal is not None:
            if deferred.refusal.status_code == 429:
                self._update_metrics(check_duration, blocked=True)
            return deferred.refusal

        # ``results is None`` means no check was performed at all: limiting is
        # off, the request was bypassed (headers, probe paths, static), there was
        # no Redis client and policy allowed serving anyway, or something in the
        # verdict block raised on a fail-open deployment. Such requests neither
        # advertise a limit nor move the check counters — folding them into
        # ``requests_checked`` would dilute ``requests_blocked/requests_checked``
        # toward zero on any pod whose liveness probes dominate its traffic.
        #
        # A *Redis outage* is deliberately not in that list. ``fallback_enabled``
        # is this deployment's ``fail_open_on_redis_error``, so on a fail-open
        # deployment a failed check does not raise — it returns results carrying
        # ``limit == 0``. Those count as checked, because a check was performed
        # and answered; they simply advertise nothing (the header path skips
        # ``limit == 0``). Only a fail-CLOSED deployment re-raises, and there the
        # request is refused rather than served.
        if results is not None:
            self._add_rate_limit_headers(results, request, response)
            self._update_metrics(check_duration, blocked=False)

        return response

    def _may_serve_without_a_limiter(self) -> bool:
        """Whether a request that would be limited may be served with no client.

        Called only for requests that *would* be rate limited, so this is where
        the fail-open/fail-closed policy belongs: it is a decision about serving
        unlimited traffic, not about being inside a retry cooldown.

        The check itself is skipped outright rather than run against a ``None``
        client — doing that emitted one to four ERROR lines per request for the
        whole cooldown window. The condition is logged once per window instead.

        Returns the verdict rather than a response, so the caller keeps
        ``call_next`` on its single un-guarded path.
        """
        now = time.monotonic()
        if (
            self._unavailable_logged_at is None
            or now - self._unavailable_logged_at >= INIT_RETRY_COOLDOWN_SECONDS
        ):
            self._unavailable_logged_at = now
            self.logger.error(
                "Rate limiter has no Redis client; %s until it initializes",
                (
                    "requests pass unlimited"
                    if self.settings.fail_open_on_redis_error
                    else "requests are refused"
                ),
            )

        return self.settings.fail_open_on_redis_error

    async def _initialize(self, request: Request) -> bool:
        """Ensure the limiter holds a usable Redis client; report whether it does.

        The client is resolved lazily from ``app.state`` for the same reason
        ``DeduplicationMiddleware`` does it: Starlette middleware is constructed
        at import time, before the lifespan startup that creates Redis, so it
        cannot be captured in ``__init__``.

        Nothing latches, in either direction:

        - **Failure** leaves ``_initialized`` false, so a later request retries.
          Latching on failure meant one blip on a pod's first request disabled
          rate limiting for that pod's entire lifetime, with no path back.
        - **A degraded rung** (the per-replica stand-in) counts as initialized —
          once adopted it keeps enforcing limits rather than opening a window of
          unlimited traffic — but stays re-attemptable, so the pod is promoted
          back to the shared Redis instead of running per-replica forever.

        Both are bounded by ``INIT_RETRY_COOLDOWN_SECONDS`` so a persistent
        outage does not open a connection on every request.

        The ladder is also re-entered when the client in use *stops answering*,
        not only when it never answered. The ordinary production Redis outage is
        a restart or failover mid-life, long after a successful adoption; the
        short-circuit above used to make that state permanent, so the limiter
        held a dead client and every check fell through to fail-open forever,
        with no rung below it ever reached. The limiter now declares its client
        dead after a run of failed checks and bumps a generation counter, which
        is handled here — once per death, not once per request.

        Being inside the cooldown is *not* itself a verdict: this method never
        raises and never synthesizes a response. Whether "no limiter" means pass
        or refuse is a request-path decision, taken in ``dispatch`` where a
        limit verdict is actually needed — see ``_may_serve_without_a_limiter``.

        **Attempts are serialised, and that is what bounds the re-entry window.**
        The window is not "one request wide": it is as wide as the attempt, which
        against a dead pool means the ping running to ``socket_connect_timeout``
        (5s) or ``socket_timeout`` (10s). Every request arriving in that time used
        to see ``_initialized`` false, fall to ``_serve_without_a_limiter`` and
        pass unlimited — measured at 30 of 30 in a concurrent burst. They now wait
        on the in-flight attempt and are checked against whatever it adopts, so
        the cost is that latency once rather than a hole in the limiter. The wait
        is bounded because the factory sets both socket timeouts; the fast path
        above returns before the lock, so a healthy limiter never touches it.
        """
        generation = self.rate_limiter.demotion_generation
        if generation != self._handled_demotion_generation:
            self._handled_demotion_generation = generation
            # Nothing usable until proven otherwise: this stops dispatch running
            # checks against the dead client while the ladder is re-entered.
            self._initialized = False
            self.logger.error(
                "Rate limiter's Redis client stopped answering; re-entering the "
                "degrade ladder"
            )

        if self._initialized and not self._degraded:
            return True

        async with self._init_lock:
            # Re-check under the lock: while this request waited, the attempt it
            # was waiting for may have produced a usable client.
            if self._initialized and not self._degraded:
                return True

            now = time.monotonic()
            if (
                self._last_attempt_at is not None
                and now - self._last_attempt_at < INIT_RETRY_COOLDOWN_SECONDS
            ):
                # Inside the back-off window. A degraded limiter keeps enforcing
                # against its stand-in; an uninitialized one has nothing to check.
                return self._initialized

            self._last_attempt_at = now
            client = getattr(request.app.state, "redis_client", None)
            try:
                # Re-entry proves the offered client before adopting it: on a
                # mid-life outage app.state holds the client that just died, and
                # re-adopting it unchecked would never reach the stand-in.
                await self.rate_limiter.initialize(
                    client=client, verify_client=self._ever_initialized
                )
            except Exception as e:
                # The underlying rate_limiter already logged the cause.
                self.logger.warning(
                    "Rate limiter initialization failed (%s); retrying in %.0fs",
                    exception_log_name(e),
                    INIT_RETRY_COOLDOWN_SECONDS,
                )
                # A failed *promotion* keeps the degraded client it already had.
                return self._initialized

            was_degraded = self._degraded
            self._initialized = True
            self._ever_initialized = True
            # Read straight off the limiter rather than via getattr-with-default:
            # a stand-in that does not report degradation must break the test, not
            # silently look terminal.
            self._degraded = bool(self.rate_limiter.is_degraded)

            if self._degraded:
                # Serving now, but not done: leave ``_last_attempt_at`` set so the
                # next request past the cooldown re-attempts the shared client.
                self.logger.warning(
                    "Rate limiter running on the per-replica stand-in; "
                    "re-attempting the shared Redis client in %.0fs",
                    INIT_RETRY_COOLDOWN_SECONDS,
                )
            else:
                self._last_attempt_at = None
                self._unavailable_logged_at = None
                self.logger.info(
                    "Rate limiter promoted back to the shared Redis client"
                    if was_degraded
                    else "Rate limiting middleware initialized"
                )
            return True

    def _should_bypass(self, request: Request) -> bool:
        """Check if request should bypass rate limiting"""

        # Check bypass headers
        for header in self.settings.protection_bypass_headers:
            if header in request.headers:
                return True

        path = request.url.path

        # Liveness/readiness probes: never limited, never 503'd from here.
        if path in LIVENESS_PATHS or path.startswith(LIVENESS_PATH_PREFIXES):
            return True

        # Static assets
        if path.startswith("/static"):
            return True

        return False

    def _configured_buckets(
        self, configured: "set[str]"
    ) -> Dict[Tuple[LimitType, LimitType], Tuple[LimitType, LimitType]]:
        """Map each pair of buckets to the pair that enforces it here.

        Decided here rather than left to the limiter, because the limiter answers
        "allowed, limit 0" for a limit type it holds no config for: routing a
        request to an unconfigured bucket would not meter it at all. So a missing
        pair narrows instead, to a tighter pair that is configured.

        Presence, not ``enabled``, is the test. An operator who ships a bucket
        with ``enabled=False`` has said not to meter it, which is not the same as
        never having been told about it.

        Half a pair counts as missing: a per-minute bucket without its hourly
        partner bounds a sustained flood by nothing but ``global``.
        """
        resolved = {}
        for pair in (
            *_COST_BUCKETS.values(),
            *_SLACK_BUCKETS.values(),
            _ADDRESS_COSTLY_BUCKETS,
        ):
            names = {limit_type.value for limit_type in pair}
            missing = sorted(names - configured)
            target = pair
            while (
                target in _TIGHTER_BUCKETS
                and not {limit_type.value for limit_type in target} <= configured
            ):
                target = _TIGHTER_BUCKETS[target]
            resolved[pair] = target
            if missing:
                self.logger.log(
                    logging.ERROR if len(missing) < len(names) else logging.WARNING,
                    "Rate limiting has %s configuration for %s (%s missing); "
                    "requests it covers are metered as %s",
                    "a partial" if len(missing) < len(names) else "no",
                    pair[0].value,
                    ", ".join(missing),
                    target[0].value,
                )
        return resolved

    def _account_of(self, request: Request) -> Optional[RateLimitAccount]:
        """The account the request's token names, or ``None``.

        The token is verified — signature, expiry, issuer, audience, type — so
        the account is the one the route will see. Revocation is not checked: it
        needs a Redis read, and the route refuses a revoked token itself. Until
        it expires, such a token still counts against its own account.

        ``None`` means no valid token, or an app with no ``AuthService`` wired,
        whose authenticated routes refuse. Those requests are held to the limits
        on the client address.

        Runs before the request's body is read, so a refused upload costs nothing
        to parse.
        """
        token = _bearer_token(request.headers.get("authorization"))
        auth_service = getattr(request.app.state, "auth_service", None)
        if token is None or auth_service is None:
            return None
        try:
            claims = auth_service.verify_token(token, token_type="access")
        except AuthenticationError:
            return None
        return RateLimitAccount(
            account_id=claims["sub"],
            is_slack_service=claims.get("service_channel") == SLACK_SERVICE_CHANNEL,
        )

    async def _check_rate_limits(
        self, request: Request, account: Optional[RateLimitAccount]
    ) -> List[RateLimitResult]:
        """Decide every window this request is subject to, as one atomic check.

        Returns the results so the caller can advertise them on the way out. The
        check has already read the counts, so advertising them costs nothing;
        asking Redis again on the way out would be a second round trip per
        request to learn what is already in hand. They are returned rather than
        stashed on ``request.state`` so that no half-decided view of this
        request can ever be observed — see ``dispatch``, which keeps that
        attribute for inner enforcers only.

        **The windows are decided together, and that is a correctness property.**
        Checked one at a time, each admitted window inserted before the next had
        a chance to refuse — so a request the hourly bucket turned away had
        already consumed a unit of ``global`` and of the per-minute bucket, for a
        response nobody received. Behind a NAT that is how one throttled client
        fills the shared ``global`` window with entries for requests that were
        never served, and it is the general shape of a refusal costing quota
        somewhere else. Passing the specs together means a refusal by any window
        consumes quota in none of them.

        An account has independent pairs of buckets, and ``request_cost`` picks
        the one a request is charged to: costly work, another write, or a read.
        The pairs are independent in both windows, so a flood of one kind can
        only refuse its own kind (fm#994): browsing cannot use up the next turn.

        A keyed turn is counted as a write here, and as costly work by the route
        if it runs (``DeferredCharge``).

        A request that names no account is charged to the client address if the
        route would serve it and is costly (``ANONYMOUS_COSTLY_ROUTES``). A
        signed-in caller never draws on that pair.

        Spec order is precedence order — global, then per-minute, then hourly —
        so the limit a refused client is told about is the same one it was told
        about when these were three sequential checks.

        Whichever window refuses, its result always carries the wait and the
        instant the limiter measured, so neither is defaulted here. The old
        ``or 60`` / ``or 3600`` fallbacks were unreachable, and unreachable is
        the point: had a limiter regression ever made them reachable they would
        have quietly resurrected the flat-window answer the honest formula
        replaced, on the one response where the client acts on it. Passing the
        measured value through unguarded means such a regression fails loudly at
        render instead.
        """

        # ``global`` is keyed on the client address, whoever is asking.
        address = self._get_client_ip(request)
        path = request.scope["path"]
        specs = [RateLimitSpec(key=address, limit_type=LimitType.GLOBAL)]

        if account is not None:
            cost = request_cost(request.method, path)
            charged = self._pair_specs(account.account_id, account.buckets_for(cost))
            if self._is_keyed_turn(request):
                as_write = self._pair_specs(
                    account.account_id, account.buckets_for(RequestCost.WRITE)
                )
                # Equal when no write pair is configured: charged once, here.
                if as_write != charged:
                    request.state.deferred_charge = DeferredCharge(
                        partial(self._settle_deferred, request, account, charged)
                    )
                    charged = as_write
            specs.extend(charged)
        elif (request.method, path.rstrip("/")) in ANONYMOUS_COSTLY_ROUTES:
            specs.extend(self._pair_specs(address, _ADDRESS_COSTLY_BUCKETS))

        return await self._enforce(specs)

    def _pair_specs(
        self, key: str, pair: Tuple[LimitType, LimitType]
    ) -> List[RateLimitSpec]:
        return [
            RateLimitSpec(key=key, limit_type=limit_type)
            for limit_type in self._buckets[pair]
        ]

    @staticmethod
    def _is_keyed_turn(request: Request) -> bool:
        """A turn carrying a key the route will accept."""
        return (
            request.method == "POST"
            and _TURN_PATH.match(request.scope["path"].rstrip("/")) is not None
            and is_valid_idempotency_key(request.headers.get("idempotency-key", ""))
        )

    async def _settle_deferred(
        self,
        request: Request,
        account: RateLimitAccount,
        specs: List[RateLimitSpec],
    ) -> Optional[JSONResponse]:
        """Charge ``specs``; the refusal to answer with, or ``None`` to go on.

        The same outcomes as ``dispatch``'s own check, a failed check included.
        """
        try:
            results = await self._enforce(specs)
        except RateLimitError as e:
            return self._create_rate_limit_response(e, request, account)
        except Exception as e:
            self.logger.error(
                f"Rate limiting error: {exception_log_name(e)}", exc_info=e
            )
            self.metrics["errors"] += 1
            if self.settings.fail_open_on_redis_error:
                return None
            return JSONResponse(
                status_code=503,
                content={
                    "error": "service_unavailable",
                    "message": "Rate limiting service temporarily unavailable",
                },
            )
        request.state.rate_limit_results.extend(results)
        return None

    async def _enforce(self, specs: List[RateLimitSpec]) -> List[RateLimitResult]:
        """Check ``specs`` as one, raising ``RateLimitError`` if any refuses."""
        results = await self.rate_limiter.check_rate_limits(specs)

        for result in results:
            if not result.allowed:
                raise RateLimitError(
                    retry_after=result.retry_after,
                    limit_type=(
                        result.limit_type.value
                        if isinstance(result.limit_type, LimitType)
                        else str(result.limit_type)
                    ),
                    current_count=result.current_count,
                    limit=result.limit,
                    reset_time=result.reset_time,
                )

        return results

    def _get_client_ip(self, request: Request) -> str:
        """Get the client address the ``global`` limit is keyed on.

        Delegates to the shared resolver so that forwarding headers are
        honoured only from configured trusted proxies. This used to read
        ``X-Forwarded-For`` unconditionally, which meant the key was chosen by
        the party being limited: rotating the header drew a fresh quota on
        every request, and ``global`` is the only limit that covers
        unauthenticated traffic, so it was not a limit at all.
        """
        return resolve_client_ip_once(request, self.trusted_proxies)

    def _add_rate_limit_headers(
        self, results: List[RateLimitResult], request: Request, response: Response
    ) -> None:
        """Advertise, on a served response, the limit closest to being exhausted.

        Emitted from the results ``_check_rate_limits`` already collected — no
        extra Redis round trip on the request path, and no ``request.state``
        round trip either: the results are passed in, so what is advertised is
        necessarily the decision that admitted *this* request.

        Synchronous, because nothing here awaits. It was ``async`` only because
        it once re-queried the limiter; keeping the coroutine after that went
        away cost a scheduling round trip per served response to run straight-line
        code.

        Every request the limiter checked is told, authenticated or not, and about
        whichever limit it will hit first, ``global`` included.

        "Closest to exhausted" (least remaining quota) is the right one to
        report, and it is deliberately an *absolute* remaining count rather than
        a rate. Window size governs when quota refills, not how much of it is
        left: a client with 50 requests left in an hourly bucket may send 50 more
        right now whatever its per-minute bucket says, so the smallest remaining
        count is genuinely the binding constraint on the next request. A client
        that respects it respects all of them.

        What the numbers alone cannot say is *which* limit they describe. Several
        buckets can produce ``Limit: 1000, Remaining: 50``, and a client that
        cannot tell an hourly account bucket from a per-minute global one cannot
        pace itself against either — it sees a quota shrink and has no way to
        know which window will refill it, even though ``X-RateLimit-Reset``
        names the instant. ``X-RateLimit-Policy`` names the bucket, so the three
        numbers become interpretable rather than merely present.

        Results with ``limit == 0`` carry no quota to advertise — that is a
        disabled limit, and also what a check reports after failing open — so
        they are skipped rather than published as a limit of zero.

        Two responses are left alone entirely, and both are the single-writer
        invariant expressed on the way out rather than on the way in:

        - **A refusal.** Advertising remaining quota beside a 429 is a
          contradiction the client resolves wrongly — ``Remaining: 994`` next to
          "you are being rate limited" reads as "the limit you hit is not this
          one, carry on". Whatever refused the request has already said what it
          measured; this middleware's own refusals never reach here (they
          short-circuit in ``dispatch``), so a 429 arriving through
          ``call_next`` came from an inner enforcer.
        - **A response that already carries ``X-RateLimit-Limit``.** An inner
          enforcer — the OAuth/SSO limiter dependencies — writes the header of
          the limit *it* enforced. This middleware holds results for the general
          limits only, and stamping them over an inner writer's would replace a
          measured tighter quota with a roomier one nobody hit. The middleware
          yields; it does not attempt to reconcile two enforcers' numbers,
          because "tightest wins" is only computable over results, and an
          already-written header is not a result it holds.
        """

        try:
            if response.status_code == 429:
                return
            if "X-RateLimit-Limit" in response.headers:
                return

            # The inner-enforcer inbox is a shared namespace anything in the
            # stack can write, so it is validated rather than trusted: an
            # unexpected shape means "nothing contributed", never an exception.
            contributed = getattr(request.state, "rate_limit_results", None)
            if not isinstance(contributed, list):
                contributed = []

            advertisable = [
                result for result in (*results, *contributed) if result.limit > 0
            ]
            if not advertisable:
                return

            tightest = min(advertisable, key=lambda r: r.limit - r.current_count)

            response.headers["X-RateLimit-Limit"] = str(tightest.limit)
            response.headers["X-RateLimit-Remaining"] = str(
                max(0, tightest.limit - tightest.current_count)
            )
            response.headers["X-RateLimit-Policy"] = _result_policy(tightest)
            if tightest.reset_time is not None:
                response.headers["X-RateLimit-Reset"] = str(
                    int(tightest.reset_time.timestamp())
                )

        except Exception as e:
            self.logger.debug(
                f"Failed to add rate limit headers: {exception_log_name(e)}"
            )

    def _create_rate_limit_response(
        self,
        error: RateLimitError,
        request: Request,
        account: Optional[RateLimitAccount],
    ) -> JSONResponse:
        """Create rate limit exceeded response"""

        # Create standardized error response
        error_response = ProtectionErrorResponse.from_rate_limit_error(error)

        # Log the rate limit violation. An operator reads this line to attribute
        # abuse, so it holds only what the limiter keyed on: the RESOLVED client
        # address and the account of the verified token (fm#1461).
        self.logger.warning(
            f"Rate limit exceeded: {error.limit_type}, "
            f"count={error.current_count}/{error.limit}, "
            f"retry_after={error.retry_after}s, "
            f"ip={self._get_client_ip(request)}, "
            f"account={account.account_id if account else None}"
        )

        # Create response with appropriate headers
        response = JSONResponse(status_code=429, content=error_response.__dict__)

        # Add rate limit headers. ``Retry-After`` is a duration and
        # ``X-RateLimit-Reset`` the same instant as a timestamp — a 429 used to
        # omit the second, so a client tracking reset instants across responses
        # lost the value on precisely the response that mattered.
        #
        # The instant is the one the limiter measured, carried on the error. It
        # is never re-derived from ``time.time() + retry_after``: that reads the
        # clock again, after the check, the raise and this construction, so the
        # timestamp a client received disagreed with the wait beside it by
        # however long that took. Absent means the limiter measured nothing, and
        # an unmeasured value is omitted rather than invented — a client reading
        # no reset falls back to its own policy, which beats planning against a
        # fabricated instant.
        # ``Retry-After`` obeys the same "unmeasured is absent" contract as the
        # reset instant below. A blocked result always carries
        # ``max(1, ceil(...))``, so ``None`` here means a limiter regression
        # produced a refusal it could not put a wait on — and the honest
        # response to that is silence, not ``str(None)`` rendering the literal
        # header value "None" for a client to parse as a duration.
        if error.retry_after is not None:
            response.headers["Retry-After"] = str(error.retry_after)
        response.headers["X-RateLimit-Limit"] = str(error.limit)
        response.headers["X-RateLimit-Remaining"] = "0"
        # Which bucket refused, in the same token the served responses advertise
        # and the body's ``limit_type`` carries. Without it a client that has
        # been pacing itself against one policy cannot tell whether the refusal
        # came from that one or from a different window entirely, which is the
        # difference between "slow down" and "wait an hour".
        response.headers["X-RateLimit-Policy"] = _policy_name(error.limit_type)
        if error.reset_time is not None:
            response.headers["X-RateLimit-Reset"] = str(
                int(error.reset_time.timestamp())
            )

        return response

    def _update_metrics(self, check_duration: float, blocked: bool) -> None:
        """Update middleware metrics"""

        self.metrics["requests_checked"] += 1

        if blocked:
            self.metrics["requests_blocked"] += 1

        # Update average check duration
        total_requests = self.metrics["requests_checked"]
        current_avg = self.metrics["avg_check_duration"]
        self.metrics["avg_check_duration"] = (
            current_avg * (total_requests - 1) + check_duration
        ) / total_requests

    async def get_metrics(self) -> Dict[str, Any]:
        """Get middleware metrics"""

        # Get rate limiter health
        rate_limiter_health = await self.rate_limiter.health_check()

        return {
            "middleware_metrics": self.metrics.copy(),
            "rate_limiter_health": rate_limiter_health,
            "rate_limiter_stats": (
                self.rate_limiter.get_timeout_statistics()
                if hasattr(self.rate_limiter, "get_timeout_statistics")
                else {}
            ),
            "configuration": {
                "enabled": self.settings.rate_limiting_enabled,
                "fail_open": self.settings.fail_open_on_redis_error,
                "configured_limits": len(self.settings.rate_limits),
            },
        }
