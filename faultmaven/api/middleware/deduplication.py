"""
Request deduplication middleware

FastAPI middleware for detecting and preventing duplicate requests
within configured time windows using content-based hashing.
Uses Redis (real or FakeRedis) for all storage — no dict fallbacks.
"""

import asyncio
import logging
import math
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from faultmaven.api.loggable_path import loggable_path
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

from ...infrastructure.logging.coordinator import current_correlation_id
from ...infrastructure.protection import RequestHasher
from ...models.protection import (
    DuplicateRequestError,
    ProtectionErrorResponse,
    ProtectionSettings,
)
from ...utils.serialization import to_json_compatible
from .route_policy import RoutePolicy, normalize_path, policy_for

#: Shared default so the lookup below needs no branch. Frozen and
#: withholding nothing, which is what an undeclared route gets.
_NO_POLICY = RoutePolicy()

#: Joins a claim's timestamp to its token: a character ISO-8601 cannot contain.
_CLAIM_SEPARATOR = "|"

#: Compare-and-delete, so a late release never deletes a newer request's claim.
_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

#: A release may meet the store that just failed: bound it, not a second retry budget.
_RELEASE_TIMEOUT_SECONDS = 0.5


class _Claim(NamedTuple):
    """A request's claim: the client it is taken on, its key, value and TTL."""

    client: Any
    key: str
    value: str
    ttl: int


def _claimed_at(claim_value: Optional[str]) -> Optional[datetime]:
    """When a claim was made, read from the value it stored; ``None`` if unreadable."""
    try:
        timestamp = claim_value.partition(_CLAIM_SEPARATOR)[0]
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


class DeduplicationMiddleware(BaseHTTPMiddleware):
    """
    Request deduplication middleware

    Features:
    - Exact request hashing (session + method + path + query + body bytes)
    - Configurable TTL per endpoint type
    - Redis-backed (real or FakeRedis via central client factory)

    A duplicate is answered with a labelled 409 and a ``Retry-After``. There is
    no response cache: the writer stored responses under ``{key}:response`` while
    the only read was ``GET {key}``, so nothing was ever served from it, and the
    read path instead fed the stored *timestamp* to ``json.loads`` -- which threw
    on every duplicate and was swallowed by the outer handler. The 409 below was
    unreachable until that was removed.
    """

    def __init__(
        self,
        app,
        settings: ProtectionSettings,
        redis_client=None,
        redis_url: Optional[str] = None,
    ):
        super().__init__(app)
        self.settings = settings
        self.logger = logging.getLogger(__name__)

        # Initialize request hasher
        self.hasher = RequestHasher()

        # Redis connection: prefer injected client, fall back to URL-based init
        self.redis_url = redis_url or settings.redis_url
        self.redis_key_prefix = f"{settings.redis_key_prefix}:dedup"
        self._redis = redis_client
        # What the constructor was handed, restored on ``shutdown``.
        self._injected_redis = redis_client
        # Whether ``_redis`` is a client built for this middleware alone, and so
        # its to close. Recorded where the client is resolved, which is the one
        # place that knows where it came from.
        self._owns_redis = False
        # The event loop that owned client was resolved on: a redis-py asyncio
        # pool is bound to it, and only that loop can close it.
        self._redis_loop: Optional[asyncio.AbstractEventLoop] = None

        # Endpoint configurations
        self.endpoint_configs = {
            "/api/v1/data/upload": {
                "ttl": self.settings.deduplication["default"].ttl,
                "special_handler": None,
            }
        }

        # Metrics
        self.metrics = {
            "requests_checked": 0,
            "duplicates_found": 0,
            "errors": 0,
            "avg_check_duration": 0.0,
        }

        self._initialized = False
        self._disabled = False

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Main middleware dispatch with deduplication.

        Only the deduplication decision is guarded. ``call_next`` sits outside
        the handler deliberately: wrapping it made this middleware the reporter
        of *any* unhandled route exception, so a bug in a handler surfaced as
        ``503 "Deduplication service temporarily unavailable"`` under the
        fail-closed setting production pins -- and under fail-open the handler
        re-entered ``call_next`` on a request whose body stream had already been
        consumed. A middleware may only answer for its own failures.

        **The claim** (#2508) is a fixed window from the request's arrival,
        never renewed, recorded before the arrival script runs. A 2xx keeps it;
        any other answer, an exception through ``call_next`` and a fail-closed
        503 release it, so a request that changed nothing does not block its own
        retry. Every non-2xx releases, not only a 4xx: the claim only ever
        delayed a repeat; only the copilot keys every request, and its keyed
        writes are retry-safe; no client resends a 5xx automatically. A claim
        stands for up to its TTL without a 2xx after a cancellation (the route may
        have committed), an exception raised after the response started
        (Starlette raises it once ``dispatch`` returned), or a failed release.
        ``DUPLICATE_REQUEST`` thus means an identical request arrived within the
        TTL and is still running, was answered 2xx, or left its claim standing
        (a cancellation, an exception after the response started, a failed
        release); its ``Retry-After`` is that claim's remaining life in Redis,
        rounded up (#2514). A 2xx keeps the claim for that whole life, so the
        wait is exact unless the first request ends without a 2xx and releases
        it sooner.
        """
        start_time = time.time()
        duplicate: Optional[Response] = None
        claim: Optional[_Claim] = None

        try:
            # Initialize if needed (resolves the Redis client from app.state,
            # which is populated by the lifespan composition root)
            if not self._initialized:
                await self._initialize(request)

            if (
                self.settings.deduplication_enabled
                and not self._disabled
                and not self._should_skip(request)
            ):
                claim = await self._claim_for(request)
                if claim is not None:
                    duplicate = await self._duplicate_response_for(
                        request, claim, start_time
                    )

        except Exception as e:
            self.logger.error(
                f"Deduplication error: {exception_log_name(e)}",
                exc_info=e,
            )
            self.metrics["errors"] += 1

            if not self.settings.fail_open_on_redis_error:
                await self._release_quietly(claim)
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "service_unavailable",
                        "message": "Deduplication service temporarily unavailable",
                    },
                )

        if duplicate is not None:
            return duplicate

        try:
            response = await call_next(request)
        except Exception:
            await self._release_quietly(claim)
            raise
        if not 200 <= response.status_code < 300:
            await self._release_quietly(claim)

        self._update_metrics(time.time() - start_time, duplicate_found=False)
        return response

    async def _release_quietly(self, claim: Optional[_Claim]) -> None:
        """Release ``claim`` best-effort: an error is logged and counted, never
        the answer, and the claim then stands for up to its TTL."""
        if claim is None:
            return
        try:
            await asyncio.wait_for(
                self._release_claim(claim), timeout=_RELEASE_TIMEOUT_SECONDS
            )
        except Exception as e:
            self.logger.warning(
                f"Releasing a deduplication claim failed: {exception_log_name(e)}"
            )
            self.metrics["errors"] += 1

    async def _release_claim(self, claim: _Claim) -> None:
        """Delete the key only while it holds this claim, on the claim's client."""
        await claim.client.eval(_RELEASE_SCRIPT, 1, claim.key, claim.value)

    async def _duplicate_response_for(
        self, request: Request, claim: _Claim, start_time: float
    ) -> Optional[Response]:
        """Return the 409 for a duplicate, or ``None`` to let the request run.

        A key Redis still holds is live: no app clock is consulted (#2514). The
        ``Retry-After`` is its remaining life in Redis, rounded up, at least 1 s;
        a key without an expiry, which this middleware never writes, gets the
        claim's TTL.
        """
        is_duplicate, original_timestamp, remaining_ms = (
            await self._check_redis_duplicate(claim)
        )
        if not is_duplicate:
            return None

        self._update_metrics(time.time() - start_time, duplicate_found=True)

        if remaining_ms < 0:
            ttl_remaining = claim.ttl
        else:
            ttl_remaining = max(1, math.ceil(remaining_ms / 1000))

        return self._create_duplicate_response(
            request, original_timestamp, ttl_remaining
        )

    async def _initialize(self, request: Request) -> None:
        """Resolve the Redis client lazily on the first request.

        Starlette middleware is constructed at import time, before the lifespan
        startup that creates the Redis client — so the client cannot be captured
        in ``__init__``. ``resolve_redis_client`` performs the shared lazy
        resolution (injected → app.state → central factory) and always returns a
        working client (real Redis or FakeRedis).
        """
        from ...infrastructure.redis_client import is_fakeredis, resolve_redis_client

        shared = getattr(request.app.state, "redis_client", None)
        self._redis = resolve_redis_client(
            request, injected=self._redis, redis_url=self.redis_url
        )
        # Neither injected nor the app's shared client: the factory built it for
        # this middleware, unless it handed back the loop's shared FakeRedis.
        self._owns_redis = (
            self._redis is not None
            and self._redis is not self._injected_redis
            and self._redis is not shared
            and not is_fakeredis(self._redis)
        )
        self._redis_loop = asyncio.get_running_loop() if self._owns_redis else None

        if self._redis is not None:
            self._initialized = True
            self.logger.info("Request deduplication middleware initialized")
            return

        # Genuinely no client available — degrade gracefully (fail-open dispatch).
        self.logger.warning(
            "Deduplication middleware has no Redis client — deduplication disabled"
        )
        self._disabled = True
        self._initialized = True

    async def shutdown(self) -> None:
        """End this middleware's service: close the client only if it built it.

        Called by ``shutdown_protection`` when the app stops serving. The shared
        client belongs to the composition root and an injected one to whoever
        injected it; a client the factory built for this middleware alone (an app
        serving without ``app.state.redis_client``) is closed here. The next
        request resolves afresh. Idempotent.

        A client it built on another event loop is let go of with a warning
        rather than closed: only that loop can close it, and a shutdown must not
        raise.
        """
        client, owned, client_loop = self._redis, self._owns_redis, self._redis_loop
        self._redis = self._injected_redis
        self._owns_redis = False
        self._redis_loop = None
        self._initialized = False
        self._disabled = False
        if client is None or not owned:
            return
        if client_loop is not None and client_loop is not asyncio.get_running_loop():
            self.logger.warning(
                "Deduplication's own Redis client was opened on another event "
                "loop, which is the only one that can close it; letting go of it "
                "unclosed"
            )
            return
        try:
            await client.aclose()
        except Exception as e:
            self.logger.debug(
                f"Closing the deduplication Redis client failed: {exception_log_name(e)}"
            )

    @property
    def owned_client_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """The loop of a Redis client this middleware built itself, or ``None``."""
        return self._redis_loop if self._owns_redis else None

    def _should_skip(self, request: Request) -> bool:
        """Whether this request is exempt from deduplication.

        ⚠ This list also carries an ordering constraint. ``main.py`` installs
        protection *after* the idempotency middleware, and a later
        ``add_middleware`` sits further out — so deduplication sees a request
        first. A client resending with a stable ``Idempotency-Key`` expects the
        cached replay; a 409 from here would pre-empt it. That is safe today
        only because both paths the copilot sends a key on are exempt below:
        ``POST /api/v1/cases`` explicitly, and the turn POST by its route
        declaration (#1888: its replay is the turn receipt's, and the
        declaration's ``never_replayed`` implies ``never_collapsed``; it was
        already skipped as multipart, and the Slack agent's urlencoded turns
        carry no session id, so no hash). ``test_idempotency_bearing_paths_are_skipped``
        pins it. Removing either exemption means reordering the two
        middlewares, not just editing here.

        A composed route reaches the same guarantee by declaring it: fm#1303
        added the ``route_policy`` read below, and ``declare_credential_mint``
        sets ``never_collapsed`` alongside ``never_replayed`` precisely so a
        composed mint cannot be exempted from one door and stopped at the other.
        """
        if request.method == "GET":
            return True
        if request.url.path.startswith("/health"):
            return True
        if request.url.path.startswith("/metrics"):
            return True
        if request.url.path.startswith("/static"):
            return True
        # Normalised, as the policy read below is. This middleware sits outside
        # ``TrailingSlashMiddleware`` and sees the path as the client sent it,
        # so ``POST /api/v1/cases/`` reaches the same handler as
        # ``/api/v1/cases`` while missing an un-normalised comparison — the
        # exemption would then depend on a spelling. Two matching rules in one
        # function is how that goes unnoticed.
        normalized = normalize_path(request.url.path)
        if request.method == "POST" and normalized == "/api/v1/cases":
            return True
        if request.method == "POST" and normalized == "/api/v1/sessions":
            return True

        # Exemptions this repository cannot write down. Every entry above names
        # a route this package serves, and the served route table is larger than
        # this package: faultmaven-cloud mounts its routers onto the same ``app``
        # singleton, and one of them mints a service-account refresh token
        # (ADR-012 D10). The ordering warning in this docstring is exactly what
        # such a route cannot obtain on its own — it is "safe today" only for
        # paths that appear in a list it cannot appear in (fm#1303).
        #
        # Read from the same declaration ``IdempotencyMiddleware`` reads, so the
        # two can never disagree about what the composition root asked for.
        #
        # Scoped to POST because that is the only thing declarable: the
        # validator refuses a path that answers no POST route. Without the
        # method test the exemption is keyed on path alone, so declaring the
        # composed Slack bind (POST) would also strip duplicate protection from
        # a co-located unbind (DELETE on the same path) that nobody declared.
        #
        # Both tiers: the exact path, and every route template the path
        # matches (#1888: the turn route is declared by its template).
        if request.method == "POST":
            policy = policy_for(request)
            if (
                policy.get(normalized, _NO_POLICY).never_collapsed
                or policy.templated(normalized).never_collapsed
            ):
                return True

        content_type = request.headers.get("content-type", "")
        if "multipart/form-data" in content_type:
            return True

        return False

    async def _claim_for(self, request: Request) -> Optional[_Claim]:
        """The claim this request takes on arrival; ``None`` without a session."""
        request_hash = await self._generate_request_hash(request)

        if not request_hash:
            return None

        config = self.endpoint_configs.get(request.url.path, {})
        ttl = config.get("ttl", self.settings.deduplication["default"].ttl)
        key = f"{self.redis_key_prefix}:{request_hash}"
        stamp = to_json_compatible(datetime.now(timezone.utc))
        value = f"{stamp}{_CLAIM_SEPARATOR}{secrets.token_hex(8)}"
        return _Claim(self._redis, key, value, ttl)

    async def _generate_request_hash(self, request: Request) -> Optional[str]:
        """Generate hash for request"""
        try:
            session_id = self._extract_session_id(request)
            if not session_id:
                return None

            body = await self._get_request_body(request)

            endpoint = request.url.path
            config = self.endpoint_configs.get(endpoint)

            if config and config.get("special_handler"):
                return await config["special_handler"](request, session_id, body)

            return self.hasher.hash_request(
                session_id=session_id,
                endpoint=endpoint,
                method=request.method,
                body=body,
                query_params=dict(request.query_params),
            )

        except Exception as e:
            self.logger.error(
                f"Failed to generate request hash: {exception_log_name(e)}"
            )
            return None

    async def _get_request_body(self, request: Request) -> Optional[bytes]:
        """Get the raw request body for hashing.

        Returned undecoded: decoding here used to fold every non-UTF-8 body onto
        ``None`` -- and so onto the same digest as a genuinely empty body, and as
        each other. The hasher wants bytes anyway; nothing downstream reads this
        as text.

        A read failure is *not* caught here either. Swallowing it returned
        ``None``, which the hasher maps to ``b""`` -- so an unreadable body
        deduplicated against a genuinely empty one, and against every other
        unreadable body. It propagates to ``_generate_request_hash``, which
        declines to identify the request rather than misidentifying it: a
        request we could not read is not a request we can call a duplicate.
        """
        if hasattr(request, "_body"):
            return request._body

        body = await request.body()
        request._body = body
        return body

    async def _check_redis_duplicate(
        self, claim: _Claim
    ) -> Tuple[bool, Optional[datetime], int]:
        """Take ``claim``, unless the key holds another request's value.

        Returns whether it does, when that request claimed the key, and the
        key's ``PTTL`` in milliseconds, read in the same atomic call (``-1``
        when the reply carries none).

        Its own value is its claim, not a duplicate: redis-py re-sends an EVAL
        after a connection error, and the first send may have run. Redis
        failures are *not* caught here: they belong to ``dispatch``, which
        honours ``fail_open_on_redis_error``; answering "not a duplicate" on a
        backend error once let a broken Redis admit every duplicate.
        """
        lua_script = """
        local key = KEYS[1]
        local ttl = tonumber(ARGV[1])
        local claim = ARGV[2]

        local existing = redis.call('GET', key)
        if existing == claim then
            return {0, nil}  -- this request's own claim
        end
        if existing then
            return {1, existing, redis.call('PTTL', key)}  -- duplicate found
        end

        -- Store this request's claim
        redis.call('SETEX', key, ttl, claim)
        return {0, nil}  -- not duplicate
        """

        result = await claim.client.eval(
            lua_script, 1, claim.key, claim.ttl, claim.value
        )

        # Redis truncates trailing nils in Lua array replies, so the
        # not-duplicate branch ({0, nil}) comes back as a 1-element array ([0]).
        # Unpack defensively instead of assuming a fixed length.
        # A falsy reply (``None``, ``[]``) means the script told us nothing, so
        # the same guard has to cover *both* reads -- indexing element 1 after
        # only element 0 was guarded raised ``TypeError`` on ``len(None)``,
        # which, now that the surrounding catch is gone, 503s every request
        # under the fail-closed setting.
        is_duplicate = bool(result[0]) if result else False
        # The stored value is the *first* request's claim; its timestamp feeds
        # the refusal's message only. It has never been a cached response.
        stored_claim = result[1] if result and len(result) > 1 else None
        remaining_ms = int(result[2]) if result and len(result) > 2 else -1

        if is_duplicate:
            self.logger.debug(f"Duplicate request detected: {claim.key}")
            original_timestamp = _claimed_at(stored_claim)
            return (
                True,
                original_timestamp or datetime.now(timezone.utc),
                remaining_ms,
            )

        return False, None, remaining_ms

    def _extract_session_id(self, request: Request) -> Optional[str]:
        """Extract session ID from request"""
        session_id = request.headers.get("X-Session-ID")
        if session_id:
            return session_id

        session_id = request.query_params.get("session_id")
        if session_id:
            return session_id

        session_id = request.cookies.get("session_id")
        if session_id:
            return session_id

        return None

    def _create_duplicate_response(
        self,
        request: Request,
        original_timestamp: Optional[datetime],
        ttl_remaining: int,
    ) -> JSONResponse:
        """Create error response for duplicate request"""
        error = DuplicateRequestError(
            original_timestamp=original_timestamp or datetime.now(timezone.utc),
            ttl_remaining=ttl_remaining,
            # The request's own id, the one X-Correlation-ID carries, never an
            # id the caller sent: a client could otherwise have the refusal
            # name any id it liked (#2278).
            correlation_id=current_correlation_id() or "",
        )

        error_response = ProtectionErrorResponse.from_duplicate_error(error)

        # ``claimed_session`` because that is what it is: this middleware
        # authenticates nothing, and the id comes straight off a header, a
        # query parameter or a cookie. Labelling it ``session=`` invited a
        # reader to treat a caller's word as a fact about who was refused
        # (fm#1461).
        claimed_session_id = loggable_id(self._extract_session_id(request))
        self.logger.info(
            f"Duplicate request blocked: {loggable_path(request)}, "
            f"claimed_session={claimed_session_id}, "
            f"ttl_remaining={ttl_remaining}s"
        )

        return JSONResponse(
            status_code=409,
            headers={
                "Retry-After": str(ttl_remaining),
                "x-error-code": error_response.error_code,
            },
            content={
                "error_type": error_response.error_type,
                "error_code": error_response.error_code,
                "message": error_response.message,
                "retry_after": error_response.retry_after,
                "correlation_id": error_response.correlation_id,
                "timestamp": error_response.timestamp,
                "suggestions": error_response.suggestions,
            },
        )

    # ``_create_duplicate_error_response`` used to live here, reached from an
    # ``except DuplicateRequestError`` arm in ``dispatch``. Both are removed:
    # ``DuplicateRequestError`` is never raised anywhere in the codebase — it is
    # only ever *constructed*, by ``_create_duplicate_response`` above, which
    # returns its own labelled JSONResponse. The handler could not run.
    #
    # It is worth saying why the dead path mattered rather than just deleting
    # it quietly. Unlike ``_create_duplicate_response`` it emitted a 409 with
    # **no** ``x-error-code`` header, and the Slack agent reads an unlabelled
    # 409 on the turn POST as "this case is terminal" — so had anything ever
    # raised ``DuplicateRequestError``, a user with a live case would have been
    # told their investigation was closed. The guarantee that no 409 goes out
    # unlabelled unless it is classified (the terminal-case refusals carry
    # ``CASE_TERMINAL`` since #1907) is now pinned by
    # ``tests/unit/api/middleware/test_conflict_labelling.py``.

    def _update_metrics(self, check_duration: float, duplicate_found: bool) -> None:
        """Update middleware metrics"""
        self.metrics["requests_checked"] += 1

        if duplicate_found:
            self.metrics["duplicates_found"] += 1

        total_requests = self.metrics["requests_checked"]
        current_avg = self.metrics["avg_check_duration"]
        self.metrics["avg_check_duration"] = (
            current_avg * (total_requests - 1) + check_duration
        ) / total_requests

    async def get_metrics(self) -> Dict[str, Any]:
        """Get middleware metrics"""
        duplicate_rate = 0.0
        if self.metrics["requests_checked"] > 0:
            duplicate_rate = (
                self.metrics["duplicates_found"] / self.metrics["requests_checked"]
            )

        return {
            "middleware_metrics": {
                **self.metrics,
                "duplicate_rate": duplicate_rate,
            },
            "redis_health": {
                "healthy": True,
                "initialized": self._initialized,
            },
            "configuration": {
                "enabled": self.settings.deduplication_enabled,
                "fail_open": self.settings.fail_open_on_redis_error,
                "endpoint_configs": {
                    path: {
                        "ttl": config["ttl"],
                    }
                    for path, config in self.endpoint_configs.items()
                },
            },
        }
